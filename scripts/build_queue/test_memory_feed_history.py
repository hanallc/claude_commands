"""Test memory feed history."""
from __future__ import annotations
from scripts.production import list_destination
from scripts.production import list_records
from scripts.build_queue import (
    admission_records, admission_service, limits_view, placement, queue_evidence, queue_wait,
)
from scripts.build_queue import snapshot_codec as codec
from scripts.build_queue.test_queue_view import with_converted_executions
import ctypes
import functools
import gc
from hashlib import sha256
import json
import io
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import closing, redirect_stderr
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import shutil
import subprocess
import sys
import textwrap
import tempfile
import threading
import time
import weakref
from types import SimpleNamespace
from typing import Literal, cast, override
from unittest import mock
from zoneinfo import ZoneInfo
from scripts.aws_target import config as aws_config, ledger
from scripts.aws_target.daily_limit import OUTSIDE_DAILY_LIMIT_FLAG
from scripts.aws_target.ledger_test_support import (
    account_fixture_path, install_cost_settings, numeric_settings, text_setting,
)
from scripts.build_hold import build_hold
from scripts.build_hold.build_hold_test_support import fixture_hold_words
from scripts.buildlog import aws_costs, charts, cost_actions, index, machine_facts, memory, parse, store
from scripts.buildlog.mac_idle_test_support import (
    UNRECORDED_WORDS, write_idle_alert, write_idle_config, write_live_mac_state,
)
from scripts.build_queue import (
    admission_client, admission_protocol as wire, approved_moves, cloud_progress, memory_feed, person_actions, step_estimator,
    progress_profile, queue_lines, queue_view, queue_snapshot, target_availability,
)
from scripts.build_queue.admission_wire import ReservedCloudSlot
from scripts.build_queue import kill_action, memory_files, scheduled_runs
from scripts.build_queue.test_scheduled_runs import READ_AT, SYNC, TimerFixture
from scripts.build_queue.test_queue_view import cloud_reading
from scripts.build_queue.queue_wait import NoNamedStep, recorded_step
from scripts.build_queue.test_target_availability import MAC, NATEDEV, snapshot
from scripts.build_targets import build_targets, target_config, targets
from scripts.build_queue.admission_test_support import (
    AdmissionFixture, FixedSystemReader, NOW as ADMISSION_NOW, only_admitted, publish_fixture_view, wait_reply,
)
from scripts.build_queue.queue_fixture import ci_step, fixture_reservation, write_process, write_scope
from scripts.build_queue.scope_activity import (
    RunningServiceJob, IdleService, LiveBuildRun, NoLiveBuildRun, NotServiceSlice, ScopeProcess, ScopeProcesses,
)
from scripts.lint import test_memory_admit as memory_tests
from scripts.lint.memory_test_support import write_pressure_reading
from scripts.lib import atomic_file, conf, process_start, test_hang_guard
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, GateJobNotRecorded, StepJob
from scripts.lib.build_steps import RECORDED_STEP_NAMES, RECORDED_VERBS, StepNames, command_job, read_step_names
from scripts.message import unit_labels
from scripts.production import (
    hold_words, land_queue, land_runs, merge_bisect, merge_checkpoint, merge_group_record, record_store, staff,
    the_list,
)
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, isolated_staff_file
from scripts.production.gate import SuiteMode
from scripts.review_links import staff_names
from scripts.lint import memory_admit as gate
from scripts.lint.memory_test_support import admission_policy_fixture, write_config_fixture
from scripts.build_queue.memory_feed_test_support import (
    AWS_COST_TIME, FIXTURE_MACHINE, FeedStopped, MemoryFeedFixture, UNIT_LABELS_FOR, captured_reading,
    fixture_published_view, gate_candidates, icons_as_names, leftover_step, queued_reading, report_fixture, reservation_reading,
    setUpModule as setUpModule, with_queue_priority, with_wait_reason,
)


SCHEDULE_REFRESH = scheduled_runs.ScheduledRuns.refresh


AWS_COST_JOB = StepJob("integrate", "research", "sdlc")


PRIVATE_AWS_FIELDS = {
    "account_id": "111122223333", "instance_id": "i-0123abcdef", "subnet": "subnet-0123abcdef",
    "volume": "vol-0123abcdef", "snapshot": "snap-0123abcdef",
    "arn": "arn:aws:ec2:us-east-1:111122223333:snapshot/snap-0123abcdef",
    "recipient": "recipient@example.invalid", "email": "notification@example.invalid",
}


def write_aws_cost_fixture(root: Path, *, unknown_unit: str = "", instant: int = AWS_COST_TIME,
                           first_job: StepJob | GateJobNotRecorded | None = AWS_COST_JOB) -> ledger.CostLedger:
    """Save a bill, three finished runs, and the latest fixed costs."""
    settings = account_fixture_path(root)
    install_cost_settings(settings)
    text_setting(settings, "notification_recipient", "aws-notices")
    # One read settles the fixture bill, so the feed shows it as the bill.
    numeric_settings(settings, {"cost_explorer_unchanged_reads": "1"})
    _ = (root / "build_steps.conf").write_text(
        "[names]\nnames.test-affected=test affected\nnames.integrate=integrate\nnames.gate=gate\n")
    book = ledger.CostLedger(root / "target-state" / "aws")
    midnight, _ = ledger.period_bounds(datetime.fromtimestamp(instant, UTC).date(), ZoneInfo("UTC"))
    start = midnight - 86400
    book.record_inventory(ledger.ResourceInventory(start,
        (ledger.PricedResource("gate-shared", Decimal("1.00")),
         ledger.PricedResource(PRIVATE_AWS_FIELDS["volume"], Decimal("24.80"))),
         PRIVATE_AWS_FIELDS["snapshot"], builder_removed=True))
    with book.transaction() as state:
        state.hana_storage.append(ledger.HanaStorageExposure(start, Decimal("27.20")))
        state.charge_refresh_at = midnight
    charges = book.directory / "charges"
    charges.mkdir(exist_ok=True)
    bill_day = datetime.fromtimestamp(start, UTC).date().isoformat()
    bill = ledger.ChargeRead(bill_day, midnight, start, midnight, Decimal(12), Decimal("13.57"), Decimal(0),
        (ledger.UsageTypeCost("USE1-SpotUsage:m7a.8xlarge", Decimal(8), Decimal(1), "Hrs"),
         ledger.UsageTypeCost("USE1-EBS:SnapshotUsage", Decimal(4))), provisional=False)
    _ = (charges / (bill.day + ".json")).write_text(json.dumps(ledger.charge_record(bill)))
    rows: list[dict[str, object]] = []
    for index, (unit, mode, job, seconds) in enumerate((("", "gate", first_job, 120),
            (unknown_unit, "gate", GATE_JOB_NOT_RECORDED, 60),
            ("report", "test-affected", StepJob("test-affected", unit="other"), 60))):
        launch: dict[str, object] = {**PRIVATE_AWS_FIELDS, "attempt": f"fixture-{index}", "instance_type": "m7a.8xlarge",
            "region": "us-east-1", "time": start + 60, "mode": mode, "result": "launched"}
        if not index:
            launch["availability_zone"] = "us-east-1a"
        if job is not None:
            launch["gate_job"] = codec.snapshot_value(job)
        if unit:
            launch["unit"] = unit
        rows.extend((launch, {**launch, "time": start + 60 + seconds, "result": "finished", "gate_s": 20}))
    _ = book.launch_history_path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return book


class MemoryFeedTests(MemoryFeedFixture):
    def test_the_first_failed_reading_publishes_an_error(self) -> None:
        with mock.patch.object(queue_snapshot, "read_view_snapshot",
                               side_effect=wire.AdmissionUnavailable("private socket unavailable")):
            self.assertEqual(memory_feed.main(["--once"]), 0)
        page = cast(dict[str, object], json.loads((self.output / "memory.json").read_text()))
        self.assertIs(page["ok"], False)
        self.assertEqual(page["error"], "private socket unavailable")

    def test_a_failed_cycle_retains_the_last_successful_reading(self) -> None:
        with (mock.patch.object(queue_snapshot, "read_view_snapshot",
                                side_effect=[fixture_published_view(captured_reading()), RuntimeError("queue unavailable")]),
              mock.patch.object(time, "sleep", side_effect=[None, FeedStopped]) as sleep):
            with self.assertRaises(FeedStopped):
                _ = memory_feed.main([])
        self.assertEqual(sleep.call_args_list, [mock.call(0.125), mock.call(0.125)])
        page = cast(dict[str, object], json.loads((self.output / "memory.json").read_text()))
        self.assertIs(page["ok"], True)
        self.assertEqual(page["read_at"], 200_000)
        self.assertEqual(page["read_error"], "queue unavailable")

    def test_cost_read_failures_keep_the_feed_alive_and_preserve_the_last_costs(self) -> None:
        saved = aws_costs.empty_costs(AWS_COST_TIME)
        saved["read_at"] = AWS_COST_TIME
        reports: list[dict[str, object]] = []
        errors = io.StringIO()

        def advance(_seconds: float) -> None:
            report = (self.output / memory_feed.REPORT_NAME).read_text()
            reports.append(cast(dict[str, object], json.loads(report)))
            if len(reports) == 3:
                raise FeedStopped
            self.assertEqual(memory_feed.main(["refresh-report"]), 0)

        with (mock.patch.object(queue_snapshot, "read_view_snapshot",
                                return_value=fixture_published_view(captured_reading())),
              mock.patch.object(aws_costs, "read_saved_costs", side_effect=[
                  ledger.LedgerUnavailable("first read"), saved, ledger.LedgerUnavailable("later read")]) as costs,
              mock.patch.object(time, "sleep", side_effect=advance), redirect_stderr(errors),
              self.assertRaises(FeedStopped)):
            _ = memory_feed.main([])
        first = cast(int, costs.call_args_list[0].args[0])
        self.assertEqual([report["aws_costs"] for report in reports], [aws_costs.empty_costs(first), saved, saved])
        self.assertEqual(errors.getvalue().count("cannot read AWS costs"), 2)

    def test_missing_pressure_has_a_named_state(self) -> None:
        pressure = memory_feed.read_stalls()
        self.assertIsInstance(pressure["some"], memory_feed.PressureNotRecorded)
        self.assertIsInstance(pressure["full"], memory_feed.PressureNotRecorded)

    def test_report_configuration_uses_private_values(self) -> None:
        text = self.configuration.read_text().replace("history_days=7", "history_days=11").replace("swap_rows=6", "swap_rows=4").replace(
            "report_refresh_seconds=300", "report_refresh_seconds=600")
        _ = self.configuration.write_text(text)
        configuration = memory_feed.read_configuration()
        self.assertEqual(configuration.history_days, 11)
        self.assertEqual(configuration.swap_rows, 4)
        self.assertEqual(configuration.report_refresh_seconds, 600)

    def test_refresh_releases_chart_rows_and_keeps_the_published_report(self) -> None:
        sections: list[weakref.ReferenceType[memory_feed.ReportSections]] = []

        def report(days: int) -> memory_feed.ReportSections:
            result = memory_feed.ReportSections(days, (), "start", "end", 1, "UTC")
            sections.append(weakref.ref(result))
            return result

        def first_sleep(_seconds: float) -> None:
            self.assertIsNone(sections[0]())
            raise FeedStopped

        with (mock.patch.object(queue_snapshot, "read_view_snapshot",
                                return_value=fixture_published_view(captured_reading())),
              mock.patch.object(memory_feed, "report_reading", new=report),
              mock.patch.object(memory_feed, "release_refresh_memory", wraps=memory_feed.release_refresh_memory) as trim,
              mock.patch.object(time, "sleep", side_effect=first_sleep),
              self.assertRaises(FeedStopped)):
            _ = memory_feed.main([])
        trim.assert_called_once()
        self.assertIsNone(sections[0]())
        text = (self.output / memory_feed.REPORT_NAME).read_bytes()
        page = cast(dict[str, object], json.loads((self.output / "memory.json").read_bytes()))
        self.assertEqual(page["report_version"], sha256(text).hexdigest()[:memory_feed.REPORT_VERSION_LENGTH])

    def test_refresh_without_malloc_trim_still_collects_cycles(self) -> None:
        with (mock.patch.object(ctypes, "CDLL", return_value=object()),
              mock.patch.object(gc, "collect") as collect):
            memory_feed.release_refresh_memory()
        collect.assert_called_once()

    def test_report_reads_follow_the_configured_refresh_window(self) -> None:
        for request_refresh, expected in ((False, [1, 1, 2]), (True, [1, 2, 2])):
            with self.subTest(request_refresh=request_refresh):
                self.check_report_refresh(request_refresh, expected)

    def test_the_live_feed_publishes_while_the_scheduled_history_read_is_pending(self) -> None:
        timeline: scheduled_runs.Timeline = {"read_at": READ_AT.timestamp(), "zone": "UTC", "jobs": []}
        pending: Future[scheduled_runs.Timeline] = Future()
        report_path = self.output / memory_feed.REPORT_NAME

        def advance(_seconds: float) -> None:
            if pending.done():
                raise FeedStopped
            page = cast(dict[str, object], json.loads((self.output / "memory.json").read_text()))
            report = cast(dict[str, object], json.loads(report_path.read_text()))
            self.assertIs(page["ok"], True)
            self.assertNotIn("scheduled_runs", report)
            pending.set_result(timeline)

        with (mock.patch.object(queue_snapshot, "read_view_snapshot",
                                return_value=fixture_published_view(captured_reading())),
              mock.patch.object(scheduled_runs, "start_refresh", return_value=pending) as refresh,
              mock.patch.object(time, "sleep", side_effect=advance),
              self.assertRaises(FeedStopped)):
            _ = memory_feed.main([])

        refresh.assert_called_once()
        report = cast(dict[str, object], json.loads(report_path.read_text()))
        self.assertEqual(report["scheduled_runs"], timeline)

    def test_a_failed_scheduled_refresh_publishes_the_card_error_and_keeps_the_feed_live(self) -> None:
        pending: Future[scheduled_runs.Timeline] = Future()

        def advance(_seconds: float) -> None:
            if pending.done():
                raise FeedStopped
            pending.set_exception(TypeError("malformed scheduled history"))

        with (mock.patch.object(queue_snapshot, "read_view_snapshot",
                                return_value=fixture_published_view(captured_reading())) as queue,
              mock.patch.object(scheduled_runs, "start_refresh", return_value=pending),
              mock.patch.object(time, "sleep", side_effect=advance),
              self.assertRaises(FeedStopped)):
            _ = memory_feed.main([])

        self.assertEqual(queue.call_count, 2)
        page = cast(dict[str, object], json.loads((self.output / "memory.json").read_text()))
        self.assertIs(page["ok"], True)
        report = cast(dict[str, object], json.loads((self.output / memory_feed.REPORT_NAME).read_text()))
        self.assertEqual(report["scheduled_runs"], {"error": "Scheduled runs are unavailable."})

    def test_the_next_scheduled_refresh_starts_on_time_after_a_timeout(self) -> None:
        for timeout_after_due in (False, True):
            with self.subTest(timeout_after_due=timeout_after_due):
                self.check_scheduled_timeout_recovery(timeout_after_due)

    def test_scheduled_runs_excludes_the_director_group_scan_and_recovery_timers(self) -> None:
        _ = write_config_fixture(self.root / "machines.conf")
        scan = "director-group-scan-linux"
        recovery = (
            "director-group-recovery-linux-bf892bd02fbddc3b19ec1c94",
            "director-group-recovery-linux-32ab9393aefa17b666bb98bc",
            "director-group-recovery-linux-a32c5015001b5525cd8f1790",
            "director-group-recovery-linux-0b383fef32c01eb9e0de9c6f",
            "director-group-recovery-linux-e2f66caaee5c7f68cbaf7e28",
            "director-group-recovery-linux-582ff163bb6e67d144a7373b",
        )
        fixture = TimerFixture((SYNC, scan, *recovery))
        with mock.patch.object(subprocess, "run", side_effect=fixture.run):
            timers = scheduled_runs.read_timers()

        self.assertEqual(timers.missing, [])
        timer, = timers.known
        self.assertEqual((timer.name, timer.service), (f"{SYNC}.timer", f"{SYNC}.service"))
        self.assertFalse(any(scan in argument for command in fixture.commands for argument in command))

    def test_a_scheduled_systemctl_timeout_publishes_the_card_error(self) -> None:
        settings = memory_feed.read_configuration()
        command = ("systemctl", "--user", "list-timers", "--all", "--output=json", "--no-pager")

        def hung_timer_list(args: tuple[str, ...], *, timeout: int, **_options: object) -> None:
            self.assertEqual(args, command)
            self.assertEqual(timeout, settings.report_refresh_seconds)
            raise subprocess.TimeoutExpired(args, timeout)

        run = mock.Mock(side_effect=hung_timer_list)
        with (mock.patch.object(queue_snapshot, "read_view_snapshot",
                                return_value=fixture_published_view(captured_reading())),
              mock.patch.object(scheduled_runs.ScheduledRuns, "refresh", new=SCHEDULE_REFRESH),
              mock.patch.object(scheduled_runs, "subprocess", mock.Mock(wraps=subprocess, run=run))):
            self.assertEqual(memory_feed.main(["--once"]), 0)

        run.assert_called_once()
        report = cast(dict[str, object], json.loads((self.output / memory_feed.REPORT_NAME).read_text()))
        self.assertEqual(report["scheduled_runs"], {"error": "Scheduled runs are unavailable."})

    def test_mac_readings_follow_the_configured_refresh_window(self) -> None:
        for interval, expected in ((30, [710001, 710001, 710002]), (60, [710001, 710001, 710001])):
            with self.subTest(interval=interval):
                self.configure()
                _ = write_config_fixture(self.configuration, f"mac_activity_refresh_seconds={interval}\n")
                builds = iter((710001, 710002))
                published: list[int] = []

                def refresh() -> None:
                    pid = next(builds)
                    _ = (self.root / "mac-builds.json").write_text(json.dumps({"read_at": 200_000,
                        "builds": [queue_view.mac_build_record(queue_view.MacBuild(pid, f"/private/mac-{pid}", 199_900))], "error": ""}))

                def after_cycle(seconds: float) -> None:
                    del seconds
                    page = cast(dict[str, object], json.loads((self.output / "memory.json").read_text()))
                    rows = cast(list[dict[str, object]], page["walk"])
                    row, = [row for row in rows if row.get("machine") == "mac"]
                    published.append(cast(int, row["pid"]))
                    if len(published) == 3:
                        raise FeedStopped

                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(captured_reading())),
                      mock.patch.object(queue_view, "refresh_mac_builds", side_effect=refresh),
                      mock.patch.object(time, "monotonic", side_effect=(
                          0.0, 0.0, 0.0, 0.0,
                          29.0, 29.0, 29.0, 29.0,
                          # The third cycle has no token dump request.
                          30.0, 30.0, 30.0,
                      )) as clock,
                      mock.patch.object(time, "sleep", side_effect=after_cycle)):
                    with self.assertRaises(FeedStopped):
                        _ = memory_feed.main([])
                self.assertEqual(published, expected)
                self.assertEqual(clock.call_count, 11)

    def test_with_no_open_page_the_feed_makes_no_reading_and_the_mac_alerts_continue(self) -> None:
        _ = self.enterContext(mock.patch.object(memory_feed, "viewer_present", new=memory_files.viewer_present))
        _ = write_config_fixture(self.configuration, "mac_activity_refresh_seconds=30\n")
        clock = [0.0]
        checks: list[float] = []

        def advance(seconds: float) -> None:
            clock[0] += seconds
            if clock[0] > 65:
                raise FeedStopped

        def check(_reading: queue_view.MacBuildReading) -> None:
            checks.append(clock[0])

        def wait(configuration: memory_feed.FeedConfiguration) -> None:
            advance(configuration.interval_seconds)

        with (mock.patch.object(queue_snapshot, "read_view_snapshot") as queue,
              mock.patch.object(memory_feed, "wait_for_viewer", new=wait),
              mock.patch.object(charts, "page_data") as report,
              mock.patch.object(aws_costs, "read_saved_costs") as costs,
              mock.patch.object(memory_feed, "notify_unplaced_mac_runs") as unplaced,
              mock.patch.object(memory_feed, "notify_mac_script_sources", side_effect=check),
              mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
              self.assertRaises(FeedStopped)):
            _ = memory_feed.main([])
        self.assertEqual(checks, [0.0, 30.0, 60.0])
        self.assertEqual(unplaced.call_count, 3)
        for read in (queue, report, costs):
            read.assert_not_called()
        self.assertFalse((self.output / memory_files.DATA_NAME).exists())

    def test_the_first_view_after_a_pause_shows_fresh_numbers_within_five_seconds(self) -> None:
        _ = self.enterContext(mock.patch.object(memory_feed, "viewer_present", new=memory_files.viewer_present))
        self.output.mkdir()
        data = self.output / memory_files.DATA_NAME
        _ = data.write_text(json.dumps({"ok": True, "read_at": 1.0}))
        os.utime(data, (1.0, 1.0))
        stop = threading.Event()
        paused = threading.Event()
        wait = memory_feed.wait_for_viewer

        def pause(configuration: memory_feed.FeedConfiguration) -> None:
            paused.set()
            wait(configuration)

        def view(_folder: Path) -> queue_snapshot.PublishedView:
            return fixture_published_view(captured_reading())

        def version(_root: Path) -> str:
            return "stopped" if stop.is_set() else memory_feed.LOADED_FEED_CODE_VERSION

        with (mock.patch.object(queue_snapshot, "read_view_snapshot",
                                side_effect=view),
              mock.patch.object(memory_feed, "wait_for_viewer", new=pause),
              mock.patch.object(memory_feed, "installed_feed_code_version", new=version),
              redirect_stderr(io.StringIO())):
            feed = threading.Thread(target=memory_feed.main, args=([],), daemon=True)
            feed.start()
            try:
                self.assertTrue(paused.wait(test_hang_guard.TEST_HANG_GUARD_SECS))
                self.assertEqual(json.loads(data.read_text()), {"ok": True, "read_at": 1.0})
                opened, started = time.time(), time.monotonic()
                memory_files.mark_view(self.output, 0.125)
                waited = time.monotonic() - started
                page = cast(dict[str, object], json.loads(data.read_text()))
            finally:
                stop.set()
                feed.join(test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertFalse(feed.is_alive())
        self.assertLess(waited, 5)
        self.assertIs(page["ok"], True)
        self.assertGreaterEqual(data.stat().st_mtime, opened - 0.1)

    def test_token_dump_requests_keep_the_interval_after_slow_reads(self) -> None:
        clock = [0.0]
        requests: list[float] = []

        def slow_journal(dump_seconds: int) -> memory_feed.TokenHoldersUnknown:
            del dump_seconds
            clock[0] += 4
            return memory_feed.NO_TOKEN_DUMP_YET

        def request() -> str:
            requests.append(clock[0])
            return ""

        def sleep(seconds: float) -> None:
            del seconds
            clock[0] += 9
            if clock[0] > 30:
                raise FeedStopped

        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(captured_reading())),
              mock.patch.object(memory_feed, "newest_token_holders", side_effect=slow_journal),
              mock.patch.object(memory_feed, "request_token_dump", side_effect=request),
              mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
              mock.patch.object(time, "sleep", side_effect=sleep)):
            with self.assertRaises(FeedStopped):
                _ = memory_feed.main([])
        # Each journal read takes 4 s and each cycle sleeps 9 s; requests stay at least 10 s apart.
        self.assertEqual(requests, [4.0, 26.0])

    def test_report_dates_use_the_configured_user_zone(self) -> None:
        with mock.patch.dict(os.environ, {"USER_ZONE": "America/New_York"}):
            report = memory_feed.report_reading(7)
        assert isinstance(report, memory_feed.ReportSections)
        self.assertEqual(report.zone, "America/New_York")
        self.assertEqual(report.start, "2026-11-04T19:00:00-05:00")
        self.assertEqual(report.end, "2026-11-07T19:00:00-05:00")

    def test_swap_accounts_for_the_host_and_names_the_agent_owner_once(self) -> None:
        self.host_swap(32 * admission_records.GIB, 20 * admission_records.GIB)
        _ = self.cgroup("user.slice", 16 * admission_records.GIB)
        user = "user.slice/user@1000.service"
        _ = self.cgroup(user, 15 * admission_records.GIB)
        _ = self.cgroup(user + "/app.slice", 12 * admission_records.GIB)
        _ = self.cgroup(user + "/app.slice/app-agents.slice", 10 * admission_records.GIB)
        agent = self.cgroup(user + "/app.slice/app-agents.slice/first.scope", 4 * admission_records.GIB)
        _ = self.cgroup(user + "/app.slice/app-agents.slice/second.scope", 6 * admission_records.GIB)
        _ = self.cgroup(user + "/app.slice/app-browser.scope", 2 * admission_records.GIB)
        _ = self.cgroup(user + "/session.slice", 2 * admission_records.GIB)
        _ = self.cgroup(user + "/builds.slice", admission_records.GIB)
        scope = self.cgroup(user + "/builds.slice/run.scope", admission_records.GIB)
        _ = self.cgroup("system.slice", 2 * admission_records.GIB)
        _ = self.cgroup("hana.slice", admission_records.GIB)
        queued = reservation_reading().view.running[0]
        memory = queued.measured
        assert isinstance(memory, admission_records.MeasuredMemory)
        queued = replace(queued, measured=replace(memory, anonymous_source=admission_records.ScopeSource(scope, frozenset())))
        reads: Counter[Path] = Counter()
        original = Path.read_text
        original_bytes = Path.read_bytes

        def read(path: Path) -> str:
            reads[path] += 1
            return original(path)

        def read_bytes(path: Path) -> bytes:
            if path == self.root / "proc/meminfo":
                reads[path] += 1
            return original_bytes(path)

        names = read_step_names()
        with (mock.patch.object(Path, "read_text", new=read),
              mock.patch.object(Path, "read_bytes", new=read_bytes)):
            swap = memory_feed.read_swap((queued, queued), {}, 6, names)
        assert isinstance(swap, memory_feed.SwapReading)
        rows = {row["name"]: row for row in swap.rows}
        self.assertEqual(rows["agent sessions (2)"]["bytes"], 10 * admission_records.GIB)
        self.assertEqual(rows["other apps: browser"]["bytes"], 2 * admission_records.GIB)
        self.assertEqual(rows["desktop session"]["bytes"], 2 * admission_records.GIB)
        self.assertEqual(rows["system services"]["bytes"], 2 * admission_records.GIB)
        self.assertEqual(rows["hana CI"]["bytes"], admission_records.GIB)
        self.assertEqual(rows[queue_lines.step_text(queued, read_step_names())]["bytes"], admission_records.GIB)
        self.assertEqual(rows["Unclassified groups"]["bytes"], admission_records.GIB)
        self.assertEqual(rows["Not attributed"]["bytes"], admission_records.GIB)
        self.assertEqual(rows["All swap used"]["bytes"], swap.used)
        self.assertEqual(rows["agent sessions (2)"]["owner_count"], 2)
        self.assertEqual({name: rows[name]["pool"] for name in ("hana CI", "system services", "Not attributed")},
                         {"hana CI": "builds_ci", "system services": "outside", "Not attributed": "outside"})
        self.assertEqual(rows[queue_lines.step_text(queued, read_step_names())]["pool"], "builds_ci")
        self.assertEqual(swap.builds_ci, 2 * admission_records.GIB)
        self.assertEqual(sum(row["bytes"] for row in swap.rows if row["kind"] != "total"), swap.used)
        self.assertEqual(swap.files_read, sum(reads.values()))
        self.assertTrue(all(count == 1 for count in reads.values()))
        self.assertNotIn(agent / "memory.swap.current", reads)

    def test_swap_app_titles_check_the_program_name(self) -> None:
        self.host_swap(2 * admission_records.GIB, admission_records.GIB)
        _ = self.cgroup("app.slice", admission_records.GIB)
        _ = self.cgroup("app.slice/app-test.scope", admission_records.GIB)
        for program, expected in (("browser", "other apps: browser"), ("—", "unregistered session"),
                                  (" ", "unregistered session")):
            with self.subTest(program=program), mock.patch.object(memory_feed, "program_name", return_value=program):
                reading = memory_feed.read_swap((), {}, 6, read_step_names())
                assert isinstance(reading, memory_feed.SwapReading)
                self.assertEqual([row["name"] for row in reading.rows if row["kind"] == "owner"], [expected])

    def test_swap_step_titles_check_the_configured_step_and_owner(self) -> None:
        self.host_swap(2 * admission_records.GIB, admission_records.GIB)
        _ = self.cgroup("builds.slice", admission_records.GIB)
        scope = self.cgroup("builds.slice/test.scope", admission_records.GIB)
        step = reservation_reading().view.running[0]
        memory = step.measured
        assert isinstance(memory, admission_records.MeasuredMemory)
        step = replace(step, measured=replace(memory, anonymous_source=admission_records.ScopeSource(scope, frozenset())))
        for unit, shown, expected in (("widget", "tests", "widget: tests"),
                                      ("widget", "—", "widget"),
                                      ("—", "tests", "unregistered session: tests"),
                                      ("—", "—", "unregistered session")):
            with self.subTest(unit=unit, shown=shown):
                row = replace(step, unit="", project=unit, session_name="")
                reading = memory_feed.read_swap((row,), {}, 6, StepNames({f"names.{row.step}": shown}))
                assert isinstance(reading, memory_feed.SwapReading)
                self.assertEqual([item["name"] for item in reading.rows if item["kind"] == "owner"], [expected])

    def test_swap_rows_keep_the_showrunner_and_unit_for_tooltips(self) -> None:
        owner = unit_labels.make_labels("impl", unit_labels.UnderShowrunner("hana", "hana", ""),
                                       unit_labels.UnderDirector("research", "research", ""))
        reading = self.owner_swap_reading(owner)
        row, = [row for row in reading.rows if row.get("unit") == "research"]
        self.assertEqual(row.get("showrunner"), "hana")
        self.assertEqual(row.get("title_kind"), "program")
        self.assertEqual(row["bytes"], admission_records.GIB)
        self.assertEqual(sum(row["bytes"] for row in reading.rows if row["kind"] != "total"), reading.used)

    def test_swap_details_keep_staff_references_separate_from_paths(self) -> None:
        owner = unit_labels.make_labels("builder", unit_labels.UnderShowrunner("hana", "hana", ""),
                                       unit_labels.UnderDirector("research", "research", ""))
        reading = self.owner_swap_reading(owner)
        row, = [row for row in reading.rows if row.get("unit") == "research"]
        self.assertEqual(row["detail"], "builder · builds.slice/owner.scope")
        self.assertEqual(row.get("detail_parts"), [{"kind": "staff", "text": "builder"},
            {"kind": "text", "text": " · builds.slice/owner.scope"}])
        self.assertEqual(staff_names.parts_text(row.get("detail_parts", [])), row["detail"])

    def test_grouped_process_labels_keep_staff_references_separate_from_programs(self) -> None:
        reading = captured_reading(running=(leftover_step(45, small=True),))
        proc = self.root / "proc"
        write_process(proc, 45)
        _ = (proc / "45" / "cmdline").write_bytes(b"python3\0-u\0/fixture/check_rows.py\0")
        owner = unit_labels.UnitLabels("helper", "hana", "builder")
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(unit_labels, "unit_labels_for", return_value={"fixture": owner})):
            page = memory_feed.reading()
        grouped, = [cast(memory_feed.RunRow, row) for row in page["walk"] if row.get("group")]
        self.assertNotIn("machine_name", grouped)
        self.assertEqual((grouped["group"], grouped["used"]), ("unowned processes", 0.25))
        self.assertNotIn("merge_group", grouped)
        part, = grouped["parts"]
        self.assertEqual(part.get("who_parts"), [{"kind": "staff", "text": "builder"},
            {"kind": "text", "text": " · check_rows.py"}])
        self.assertEqual(staff_names.parts_text(part.get("who_parts", [])), part["who"])

    def test_mac_hold_reasons_keep_staff_parts(self) -> None:
        from scripts.build_queue.test_target_availability import MAC_BLOCK

        routes = target_availability.MacRoutes((snapshot(MAC, MAC_BLOCK),),
            {"mac-session": unit_labels.UnitLabels("helper", "hana", "builder")}, UTC)
        hold = memory_feed.target_notes(target_config.MAC_ONLY, routes, "nextest", "/fixture", "")
        parts = hold.get("because_parts")
        self.assertIsNotNone(parts)
        self.assertEqual([part["text"] for part in parts or [] if part["kind"] == "staff"], ["builder", "hana"])
        self.assertEqual("".join(part["text"] for part in parts or []), hold.get("because"))

    def test_swap_keeps_the_unattributed_bytes_without_rounding_them_away(self) -> None:
        self.host_swap(2 ** 20, 2 ** 20)
        _ = self.cgroup("system.slice", 2 ** 20 - 7)
        swap = memory_feed.read_swap((), {}, 6, read_step_names())
        assert isinstance(swap, memory_feed.SwapReading)
        residual = next(row for row in swap.rows if row["kind"] == "unattributed")
        self.assertEqual(residual["bytes"], 7)
        self.assertEqual(sum(row["bytes"] for row in swap.rows[:-1]), swap.used)
        self.assertIn("Not attributed: 7 B", memory_feed.swap_text(swap.rows))

    def test_swap_exposes_a_signed_counter_difference_without_changing_owner_values(self) -> None:
        self.host_swap(2 ** 20, 2 ** 20)
        _ = self.cgroup("system.slice", 2 ** 20 + 7)
        swap = memory_feed.read_swap((), {}, 6, read_step_names())
        assert isinstance(swap, memory_feed.SwapReading)
        self.assertEqual(swap.rows[0]["bytes"], 2 ** 20 + 7)
        residual = next(row for row in swap.rows if row["kind"] == "difference")
        self.assertEqual((residual["bytes"], residual["name"]), (-7, "Reading difference"))
        self.assertEqual(sum(row["bytes"] for row in swap.rows[:-1]), swap.used)

    def test_swap_names_ci_instead_of_the_raw_service_step(self) -> None:
        self.host_swap(2 * admission_records.GIB, admission_records.GIB)
        _ = self.cgroup("hana.slice", admission_records.GIB)
        path = self.cgroup("hana.slice/hana-ci.slice", admission_records.GIB)
        step = admission_records.RunningStep("", "hana-ci.slice", "service", str(path), 0,
            admission_records.UnownedSliceMemory(admission_records.GIB, cgroup=str(path), owner="hana-ci.slice",
                                    pid=admission_records.PidNotRecorded(), job_state=IdleService()), pid=admission_records.PidNotRecorded())
        swap = memory_feed.read_swap((step,), {}, 6, read_step_names())
        assert isinstance(swap, memory_feed.SwapReading)
        self.assertEqual(swap.rows[0]["name"], "hana CI")
        self.assertEqual(swap.rows[0]["bytes"], admission_records.GIB)

    def test_swap_names_between_steps_owners_in_the_shared_rows(self) -> None:
        self.host_swap(4 * admission_records.GIB, 2 * admission_records.GIB)
        _ = self.cgroup("builds.slice", 2 * admission_records.GIB)
        steps: list[admission_records.RunningStep] = []
        labels = {name: unit_labels.UnitLabels(name) for name in ("owner-a", "owner-b")}
        for owner in labels:
            path = self.cgroup("builds.slice/" + owner + ".scope", admission_records.GIB)
            steps.append(admission_records.RunningStep(owner, owner, "between steps", str(path), 0,
                admission_records.UnownedSliceMemory(admission_records.GIB, cgroup=str(path), owner=owner, pid=admission_records.PidNotRecorded()),
                pid=admission_records.PidNotRecorded()))
        swap = memory_feed.read_swap(steps, labels, 6, read_step_names())
        assert isinstance(swap, memory_feed.SwapReading)
        self.assertEqual({row["name"] for row in swap.rows if row["kind"] == "owner"}, set(labels))
        self.assertTrue(all("between steps" in row["detail"] for row in swap.rows if row["kind"] == "owner"))
        self.assertTrue(all(row.get("title_kind") == "staff" for row in swap.rows if row["kind"] == "owner"))

    def test_swap_leaves_detached_tool_scope_remainder_unclassified(self) -> None:
        gib = admission_records.GIB
        self.host_swap(8 * gib, 4 * gib)
        builds = self.cgroup("builds.slice", 4 * gib)
        detached = "builds.slice/builds-detached.slice"
        _ = self.cgroup(detached, 4 * gib)
        parent = self.cgroup(detached + "/tool.scope", 4 * gib)
        child = self.cgroup(detached + "/tool.scope/cargo.scope", gib)
        tool = admission_records.RunningStep("tool-owner", "tool owner", "between steps", str(parent), 0,
            admission_records.UnownedSliceMemory(gib, cgroup=str(parent), pid=700001), pid=700001)
        cargo = reservation_reading().view.running[0]
        memory = cargo.measured
        assert isinstance(memory, admission_records.MeasuredMemory)
        cargo = replace(cargo, measured=replace(memory, anonymous_source=admission_records.ScopeSource(child, frozenset())))
        with mock.patch.object(gate, "builds_slice_cgroup", return_value=builds):
            names = read_step_names()
            baseline = memory_feed.read_swap((cargo,), {}, 6, names)
            swap = memory_feed.read_swap((tool, cargo), {}, 6, names)
        assert isinstance(swap, memory_feed.SwapReading)
        self.assertEqual(swap, baseline)
        remainder, = (row for row in swap.rows if row["kind"] == "ungrouped")
        self.assertEqual((remainder["name"], remainder["bytes"]), ("Unclassified groups", 3 * gib))
        owner, = (row for row in swap.rows if row["kind"] == "owner")
        self.assertEqual(owner["bytes"], gib)
        self.assertEqual(swap.builds_ci, 4 * gib)

    def test_swap_shows_both_cgroups_below_a_detached_tool_scope(self) -> None:
        gib = admission_records.GIB
        total = 3 * gib // 4
        self.host_swap(2 * gib, total)
        user = "user.slice/user-1000.slice/user@1000.service"
        for group in ("user.slice", "user.slice/user-1000.slice", user):
            _ = self.cgroup(group, total)
        builds = user + "/builds.slice"
        detached = builds + "/builds-detached.slice"
        run = detached + "/builds-detached-r1.slice"
        for group in (builds, detached, run):
            _ = self.cgroup(group, total)
        parent = self.cgroup(run + "/tool.scope", total)
        _ = self.cgroup(run + "/tool.scope/first.scope", gib // 2)
        _ = self.cgroup(run + "/tool.scope/second.scope", gib // 4)
        tool = admission_records.RunningStep("", "tool", "unowned", str(parent), 0,
            admission_records.UnownedSliceMemory(gib, cgroup=str(parent), owner="tool", pid=700001), pid=700001)
        names = read_step_names()
        baseline = memory_feed.read_swap((), {}, 6, names)
        swap = memory_feed.read_swap((tool,), {}, 6, names)
        assert isinstance(swap, memory_feed.SwapReading)
        self.assertEqual(swap, baseline)
        self.assertEqual([(row["name"], row["bytes"]) for row in swap.rows if row["kind"] == "owner"],
                         [("first", gib // 2), ("second", gib // 4)])

    def test_swap_small_groups_and_total_use_the_same_current_host_reading(self) -> None:
        self.host_swap(4 * admission_records.GIB, 3 * admission_records.GIB)
        for number in range(3):
            _ = self.cgroup(f"owner-{number}.slice", admission_records.GIB // 2)
        gib = admission_records.GIB
        for returned in (0, gib):
            with self.subTest(returned=returned):
                host = admission_records.HostMemory(30 * gib, 60 * gib, 4 * gib, gib, build_and_ci_swap=0,
                                                    swap_in_window_bytes=returned)
                reading = captured_reading(host=host)
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                      mock.patch.object(gate.SwapInHistory, "read", side_effect=AssertionError("the feed must use the service reading"))):
                    page = memory_feed.reading(replace(memory_feed.read_configuration(), swap_rows=1))
                self.assertEqual((page["swap"]["used_bytes"], page["swap"]["capacity_bytes"]), (3 * gib, 4 * gib))
                self.assertEqual((page["swap"]["builds_ci_bytes"], page["swap"]["outside_bytes"]), (0, 3 * gib))
                self.assertEqual([row["kind"] for row in page["swap_by"]], ["owner", "smaller", "unattributed", "total"])
                self.assertEqual(sum(row["bytes"] for row in page["swap_by"][:-1]), 3 * admission_records.GIB)
                self.assertEqual(page["swap_by"][1]["bytes"], admission_records.GIB)
                self.assertEqual(page["ram"]["swap_target_bytes"], returned)
                self.assertEqual(page["ram"]["swap_covered_bytes"], returned)

    def test_swap_smaller_members_keep_the_staff_title_marker(self) -> None:
        rows = [memory_feed.swap_row(name, "", 1024, "outside", "owner")
                for name in ("staff owner", "program", "old reading")]
        rows[0]["title_kind"] = "staff"
        rows[1]["title_kind"] = "program"
        grouped, = memory_feed.pool_rows(rows, (), "outside", 3072, 0)
        self.assertEqual(grouped["kind"], "smaller")
        self.assertEqual(grouped["members"], [
            {"name": "staff owner", "bytes": 1024, "title_kind": "staff"},
            {"name": "program", "bytes": 1024, "title_kind": "program"},
            {"name": "old reading", "bytes": 1024, "title_kind": "program"}])

    def test_between_steps_hold_names_the_ended_step_and_current_unit(self) -> None:
        page = self.ended_step_hold_page("startup")
        row, = page["walk"]
        self.assertEqual(row["name"], "test hana")
        self.assertEqual(row["unit"], "startup")
        self.assertEqual(row.get("detail"), "between steps")
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        tips, _ = self.render_assignment_table(payload)
        self.assertNotRegex("\n".join(tips["walk"][0]), r"(?m)^Showrunner(?:  |$)")

    def test_released_holds_keep_the_recorded_caller(self) -> None:
        members = staff.StaffSnapshot(())
        for continuation in (False, True):
            with (self.subTest(continuation=continuation), AdmissionFixture() as fixture,
                  mock.patch.object(staff, "local_snapshot", return_value=members),
                  mock.patch.object(staff, "snapshot", return_value=members)):
                run = fixture.run_owner()
                first = fixture.request(run=run, step="gate", need=6 * admission_records.GIB)
                first = replace(first, identity=replace(first.identity, name="caller with no staff record"))
                grant = only_admitted(fixture.server.handle_request(first))
                _ = fixture.run_pass()
                running, = fixture.server.handle_request(wire.ViewRequest())
                assert isinstance(running, wire.ViewReply)
                with mock.patch.object(queue_snapshot, "read_view_snapshot",
                                       return_value=fixture_published_view(running.reading)):
                    running_row, = memory_feed.reading()["walk"]
                running_key = running_row.get("run_key")
                self.assertIsInstance(running_key, str, running_row)
                if continuation:
                    fixture.free(0)
                    _ = fixture.server.handle_request(fixture.request(run=run, need=8 * admission_records.GIB))
                fixture.release(grant)
                _ = fixture.run_pass()
                reply, = fixture.server.handle_request(wire.ViewRequest())
                assert isinstance(reply, wire.ViewReply)
                slot, = reply.reading.explanation.decided_from.slots
                self.assertIsInstance(slot, admission_records.ContinuationSlot if continuation
                                      else admission_records.BetweenStepsSlot)
                for stage, current in (("released", reply), ("snapshot", wire.parse_reply(wire.encode_reply(reply)))):
                    with self.subTest(stage=stage):
                        assert isinstance(current, wire.ViewReply)
                        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(current.reading)):
                            page = memory_feed.reading()
                        row, = [row for row in page["walk"] if row.get("between_steps")]
                        self.assertEqual(row["name"], first.identity.name)
                        self.assertEqual(row.get("caller"), first.identity.name)
                        self.assertEqual(row.get("run_key"), running_key)
                        self.assertNotEqual(row.get("key"), running_row.get("key"))

    def test_legacy_gate_holds_recover_the_fixed_staff_caller(self) -> None:
        inputs = captured_reading().explanation.decided_from
        policy = admission_policy_fixture()
        run = LiveBuildRun(101, "start", inputs.now - 15)
        director = staff.StaffRow(staff.StaffId("director"), "unit", "fixture unit", staff.StaffRoot(),
                                  current_session=staff.StaffId("director-session"))
        worker = staff.StaffRow(staff.StaffId("worker"), "worker", "fixture worker", staff.ReportsTo(director.id),
                                current_session=staff.StaffId("worker-session"))
        members = staff.StaffSnapshot((director, worker))
        absent = admission_records.EndedStepFactNotRecorded()
        for caller, member, expected in (
            (None, worker.id, worker.name),
            ({"kind": "EndedStepFactNotRecorded"}, worker.id, worker.name),
            ("", worker.id, worker.name),
            (" \t", worker.id, worker.name),
            ("—", worker.id, worker.name),
            (None, staff.StaffId("missing"), "unregistered session"),
            (None, admission_records.NoEndedStepStaff(), "unregistered session"),
            ("—", admission_records.NoEndedStepStaff(), "unregistered session"),
            ("owner not recorded", worker.id, worker.name),
            ("$CALLER", worker.id, worker.name),
            ("556caf6e-713d-47c0-a8fc-5dd5e8c26ce4", worker.id, worker.name),
            ("saved caller", staff.StaffId("missing"), "saved caller"),
        ):
            for legacy in (False, True):
                for continuation in (False, True):
                    with self.subTest(caller=caller, member=member, legacy=legacy, continuation=continuation):
                        facts = admission_records.EndedStepFacts("gate", admission_records.PackageNotRecorded(),
                                                                 absent, absent, member)
                        held = admission_records.BetweenStepsSlot(run, "finished", admission_records.GIB,
                                                                  inputs.now + 10, facts)
                        slot = admission_records.ContinuationSlot(held, "next") if continuation else held
                        reading = gate.queue_read_from(replace(inputs, slots=(slot,), reservations=()), policy)
                        raw = cast(dict[str, object], codec.snapshot_value(reading))
                        explanation = cast(dict[str, object], raw["explanation"])
                        decided = cast(dict[str, object], explanation["decided_from"])
                        encoded, = cast(list[dict[str, object]], decided["slots"])
                        if continuation:
                            encoded = cast(dict[str, object], encoded["slot"])
                        identity = cast(dict[str, object], encoded["identity"])
                        if legacy:
                            identity.update(kind="EndedStepIdentity", source="step", name="gate")
                        _ = identity.pop("caller_name", None)
                        if caller is not None:
                            identity["caller_name"] = caller
                        encoded["identity"] = identity

                        def view(_folder: Path) -> queue_snapshot.PublishedView:
                            decoded = cast(admission_records.QueueRead, codec.parse_snapshot_value(raw, admission_records.QueueRead))
                            decoded_slot, = decoded.explanation.decided_from.slots
                            restored = decoded_slot.slot if isinstance(decoded_slot, admission_records.ContinuationSlot) else decoded_slot
                            self.assertEqual(restored.identity, replace(facts, caller_name=expected))
                            self.assertEqual(restored.bytes, held.bytes)
                            return fixture_published_view(decoded)

                        with (mock.patch.object(staff, "snapshot", return_value=members),
                              mock.patch.object(queue_snapshot, "read_view_snapshot", side_effect=view)):
                            page = memory_feed.reading()
                        row, = [row for row in page["walk"] if row.get("between_steps")]
                        self.assertEqual(row["name"], expected)
                        self.assertEqual(row.get("caller"), expected)
                        self.assertEqual(page["reserved"], 1.0)

    def test_between_steps_holds_name_their_distinct_owners(self) -> None:
        inputs = captured_reading().explanation.decided_from
        policy = admission_policy_fixture()
        slots: list[admission_records.RunSlot] = []
        for pid, step, repository in ((101, "test hana", "hana"), (102, "check", "hana"),
                                      (103, "/fixture/check_rows.py", "hana"), (104, "", "widget")):
            run = LiveBuildRun(pid, str(pid), inputs.now - 15)
            reservation = memory_tests.ProgressKeepAsideTests.reservation(step, identity=str(pid), need=admission_records.GIB)
            reservation.update(repo=repository, run_origin=admission_records.CallerRun(run))
            ended = gate.ended_step_slot(reservation, inputs.now, policy)
            assert isinstance(ended, admission_records.BetweenStepsSlot)
            slots.append(ended if pid != 103 else admission_records.ContinuationSlot(ended, "successor"))
        reading = gate.queue_read_from(replace(inputs, slots=tuple(slots)), policy)
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            page = memory_feed.reading()
        self.assertEqual(len(page["walk"]), 4)
        self.assertEqual({row["pid"]: row["name"] for row in page["walk"]},
                         {101: "test hana", 102: "check", 103: "check_rows.py", 104: "widget build"})
        self.assertTrue(all(row.get("detail") == "between steps" for row in page["walk"]))

    def test_older_gap_remains_in_ram_without_an_unnamed_row(self) -> None:
        inputs = captured_reading().explanation.decided_from
        policy = admission_policy_fixture()
        run = LiveBuildRun(101, "101", inputs.now - 15)
        absent = admission_records.EndedStepFactNotRecorded()
        identity = admission_records.EndedStepFacts("check", admission_records.PackageNotRecorded(),
                                                    absent, absent, admission_records.NoEndedStepStaff())
        slot = admission_records.BetweenStepsSlot(run, "finished", admission_records.GIB, inputs.now + 10, identity)
        reading = gate.queue_read_from(replace(inputs, slots=(slot,)), policy)
        raw = cast(dict[str, object], codec.snapshot_value(reading))
        explanation = cast(dict[str, object], raw["explanation"])
        decided = cast(dict[str, object], explanation["decided_from"])
        del cast(list[dict[str, object]], decided["slots"])[0]["identity"]
        legacy = cast(admission_records.QueueRead, codec.parse_snapshot_value(raw, admission_records.QueueRead))
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(legacy)):
            page = memory_feed.reading()
        self.assertEqual(page["walk"], [])
        self.assertEqual(page["reserved"], 1.0)
        room = gate.inputs_room(legacy.explanation.decided_from, policy)
        assert isinstance(room, admission_records.MemoryRoom)
        self.assertEqual(room.kept, admission_records.GIB)

    def test_between_steps_hold_colors_the_resolved_unit(self) -> None:
        inputs = captured_reading().explanation.decided_from
        run = LiveBuildRun(101, "retained-run", inputs.now - 60)
        director = staff.StaffRow(staff.StaffId("panes"), "unit", "panes", staff.StaffRoot(),
                                 current_session=staff.StaffId("director-session"))
        facts = admission_records.EndedStepFacts("gate", admission_records.PackageNotRecorded(),
            admission_records.EndedStepFactNotRecorded(), "/fixture", director.id)
        slot = admission_records.BetweenStepsSlot(run, "previous", admission_records.GIB, inputs.now + 10, facts)
        reading = gate.queue_read_from(replace(inputs, slots=(slot,)), admission_policy_fixture())
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((director,)))):
            page = memory_feed.reading()
        row, = [row for row in page["walk"] if row.get("between_steps")]
        self.assertEqual(row["name"], "panes")
        self.assertEqual(row.get("detail"), "between steps")
        self.assertEqual(row.get("name_parts"), [{"kind": "staff", "text": "panes"}])
        self.assertIn('data-color-text="role.unit-director"', page.get("staff_names", {}).get("panes", ""))

    def test_a_verify_call_between_steps_keeps_the_kill_of_its_steps(self) -> None:
        # List 1010 row f: the hold row of a Verify call between its steps keeps its Kill.
        inputs = captured_reading().explanation.decided_from
        run = LiveBuildRun(101, "retained-run", inputs.now - 60)
        director = staff.StaffRow(staff.StaffId("panes"), "unit", "panes", staff.StaffRoot(),
                                 current_session=staff.StaffId("director-session"))
        facts = admission_records.EndedStepFacts("check", admission_records.PackageNotRecorded(),
            admission_records.EndedStepFactNotRecorded(), "/fixture", director.id)
        slot = admission_records.BetweenStepsSlot(run, "previous", admission_records.GIB, inputs.now + 10, facts)
        reading = gate.queue_read_from(replace(inputs, slots=(slot,)), admission_policy_fixture())
        leader = kill_action.GateRunCandidate(101, "retained-run", "director-session", "verify.sh")
        target = kill_action.GateKillTarget(leader, kill_action.GateChild(101, "retained-run", "verify.sh"),
                                            director.id, "panes, a unit director", "panes", "unit director")
        for machine, route, expected in (("natedev", target, leader.reference),
                                         ("natedev", kill_action.NoStopRoute(), None), ("mac", target, None)):
            with (self.subTest(machine=machine, expected=expected),
                  mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                  mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((director,))),
                  mock.patch.object(memory_feed, "host_name", return_value=machine),
                  mock.patch.object(kill_action, "verify_owner_target", return_value=route) as between):
                page = memory_feed.reading()
            row, = [row for row in page["walk"] if row.get("between_steps")]
            self.assertEqual(row.get("kill_ref"), expected)
            if machine == "natedev":
                self.assertEqual(between.call_args.args[:2], (run, "director-session"))
            else:
                between.assert_not_called()

    def test_remote_row_keeps_the_verified_kill_of_its_hidden_hold(self) -> None:
        inputs = captured_reading().explanation.decided_from
        run = LiveBuildRun(101, "77", inputs.now - 60)
        director = staff.StaffRow(staff.StaffId("panes"), "unit", "panes", staff.StaffRoot(),
                                 current_session=staff.StaffId("director-session"))
        facts = admission_records.EndedStepFacts("build", admission_records.PackageNotRecorded(),
            admission_records.EndedStepFactNotRecorded(), "/fixture", director.id)
        slot = admission_records.BetweenStepsSlot(run, "previous", admission_records.GIB, inputs.now + 10, facts)
        gpu = admission_records.RunningStep("remote-session", "fixture", "gate", "/fixture", 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=admission_records.PidNotRecorded(), started_at=inputs.now - 30,
            assignment_host="hana-gpu", assignment_target="hana-gpu", owner_run=run)
        reading = gate.queue_read_from(replace(inputs, running=(gpu,), slots=(slot,)), admission_policy_fixture())
        hold_candidate = kill_action.GateRunCandidate(run.pid, run.start_time, "director-session", "verify.sh")
        hold_stop = kill_action.GateKillTarget(hold_candidate, kill_action.GateChild(run.pid, run.start_time, "verify.sh"),
                                               director.id, "panes, a unit director", "panes", "unit director")
        remote_candidate = kill_action.GateRunCandidate(run.pid, run.start_time, gpu.session_id, "gate")
        remote_stop = replace(hold_stop, candidate=remote_candidate)
        no_route = kill_action.NoStopRoute()
        for hold, remote, expected in ((hold_stop, no_route, hold_candidate.reference),
                                       (no_route, remote_stop, remote_candidate.reference),
                                       (hold_stop, remote_stop, remote_candidate.reference),
                                       (no_route, no_route, None)):
            with (self.subTest(hold=hold, remote=remote),
                  mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                  mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((director,))),
                  mock.patch.object(memory_feed, "host_name", return_value="natedev"),
                  mock.patch.object(gate, "process_table", return_value={}),
                  mock.patch.object(kill_action, "verify_owner_target", return_value=hold),
                  mock.patch.object(kill_action, "gate_target", return_value=remote)):
                page = memory_feed.reading()
                row, = page["walk"]
                self.assertEqual(row.get("machine"), "hana-gpu")
                self.assertEqual(row.get("kill_ref"), expected)
                payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                _tips, table = self.render_assignment_table(payload)
                self.assertEqual(re.findall(r'data-kill-ref="([^"]+)"', table), [expected] if expected else [])

    def test_live_run_between_steps_shows_as_between_steps_not_unowned_processes(self) -> None:
        # List 718: the natedev owner of a guest run showed in the "unowned processes" group.
        live = leftover_step(30, small=True)
        memory = live.measured
        assert isinstance(memory, admission_records.UnownedSliceMemory)
        activity = memory.activity
        assert isinstance(activity, ScopeProcesses)
        run = LiveBuildRun(70, "live", 199_000)
        live = replace(live, session_name="phases", step="between steps", pid=70, run=run,
                       measured=replace(memory, activity=replace(activity, run=run)))
        reading = captured_reading(running=(live, leftover_step(45, small=True)))
        owner = unit_labels.UnitLabels("helper", "hana", "builder")
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(unit_labels, "unit_labels_for", return_value={"fixture": owner})):
            page = memory_feed.reading()
        row, = [cast(memory_feed.RunRow, row) for row in page["walk"] if row.get("between_steps")]
        self.assertEqual((row["pid"], row["name"], row["unit"], row["detail"], row["keep_text"]),
                         (70, "python3", "builder", "between steps", ""))
        grouped, = [cast(memory_feed.RunRow, row) for row in page["walk"] if row.get("group")]
        self.assertEqual([part["pid"] for part in grouped["parts"]], [45])

    def test_pressure_failure_names_the_path_without_the_python_error(self) -> None:
        values = memory_feed.read_stalls()
        for value in values.values():
            assert isinstance(value, memory_feed.PressureNotRecorded)
            self.assertEqual(value.reason, f"Pressure is unreadable: {self.root / 'proc/pressure/memory'}")
            self.assertNotIn("Errno", value.reason)

    def test_history_shorter_than_the_recent_window_names_the_configuration_error(self) -> None:
        _ = (self.root / "buildlog.conf").write_text("# whole: 1..\ntop_cost_recent_days=8\n")
        with (mock.patch.object(charts, "page_data") as provider,
              mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reservation_reading()))):
            page = memory_feed.reading()
            text = memory_feed.report_file(memory_feed.report_reading(memory_feed.read_configuration().history_days)).text
        provider.assert_not_called()
        self.assertIn("history_days", text)
        self.assertIn("top_cost_recent_days", text)
        self.assertTrue(page["walk"])

    def test_feed_import_keeps_command_modules_out_of_the_process(self) -> None:
        probe = textwrap.dedent("""
            import json
            import sys
            from scripts.build_queue import memory_feed, queue_view

            build = queue_view.MacBuild(710001, "/fixture/mac/worktree", 200000)
            memory_feed.mac_build_units((build,), ())
            print(json.dumps(sorted(sys.modules)))
        """)
        source_root = Path(memory_feed.__file__).resolve().parents[2]
        result = subprocess.run([sys.executable, "-c", probe], cwd=source_root,
                                capture_output=True, text=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS,
                                check=True)
        loaded = cast(list[str], json.loads(result.stdout))
        command_modules = {
            "scripts.accounts.accounts",
            "scripts.aws_target.gpu_size_trial",
            "scripts.build_queue.admission_service",
            "scripts.build_targets.mac_linux",
            "scripts.copies.copies",
            "scripts.herdr.herdr",
            "scripts.mac_test.offload",
            "scripts.production.the_list",
            "scripts.review_links.console",
        }
        self.assertEqual(command_modules.intersection(loaded), set())

    def test_installed_feed_sources_and_startup_files_change_the_fixed_version(self) -> None:
        installed = self.root / "installed"
        for relative in memory_feed.FEED_CODE_PATHS:
            target = installed / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            _ = target.write_text("fixture\n")
        cases = (
            ("scripts/build_queue/memory_feed.py", True),
            ("scripts/herdr/pane_reader.py", True),
            ("scripts/mac_test/command_capture.py", True),
            ("scripts/mac_test/offload.py", True),
            ("scripts/mac_test/offload_folder_record.py", True),
            ("scripts/buildlog/charts.py", True),
            ("scripts/buildlog/holds.py", True),
            ("scripts/production/hold_words.py", True),
            ("scripts/build_queue/memory_live.html", True),
            ("config/memory_feed.conf", True),
            ("config/build_steps.conf", False),
            ("scripts/unrelated.py", False),
        )
        before = memory_feed.installed_feed_code_version(installed)
        for relative, changes_version in cases:
            with self.subTest(path=relative):
                target = installed / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                previous = target.read_text() if target.exists() else ""
                _ = target.write_text("changed fixture\n")
                self.assertEqual(memory_feed.installed_feed_code_version(installed) != before, changes_version)
                _ = target.write_text(previous)
        (installed / "scripts/build_queue/memory_feed.py").unlink()
        self.assertEqual(memory_feed.installed_feed_code_version(installed), "")

    def test_an_installed_schema_change_requires_a_restart_before_the_next_read(self) -> None:
        installed = self.root / "installed"
        source = installed / "scripts" / "build_queue" / "admission_records.py"
        for relative in memory_feed.FEED_CODE_PATHS:
            target = installed / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            _ = target.write_text("fixture\n")
        _ = source.write_text("schema = 'before'\n")
        before = memory_feed.installed_feed_code_version(installed)

        def install_schema(seconds: float) -> None:
            self.assertEqual(seconds, 0.125)
            _ = source.write_text("schema = 'after'\n")
            self.assertNotEqual(memory_feed.installed_feed_code_version(installed), before)

        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(captured_reading())) as view,
              mock.patch.object(memory_feed, "LOADED_FEED_CODE_VERSION", before),
              mock.patch.object(time, "sleep", side_effect=install_schema)):
            self.assertEqual(memory_feed.main(["--code-root", str(installed)]), 1)
        view.assert_called_once_with(self.root / "buildlog" / "admission")
        self.assertNotEqual(memory_feed.installed_feed_code_version(installed), before)
        changed = replace(captured_reading(), explanation=replace(captured_reading().explanation, now=200_001))
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(changed)) as restarted,
              mock.patch.object(memory_feed, "LOADED_FEED_CODE_VERSION", memory_feed.installed_feed_code_version(installed))):
            self.assertEqual(memory_feed.main(["--once", "--code-root", str(installed)]), 0)
        restarted.assert_called_once_with(self.root / "buildlog" / "admission")
        page = cast(dict[str, object], json.loads((self.output / "memory.json").read_text()))
        self.assertEqual(page["read_at"], 200_001)

    def test_each_wait_state_keeps_its_reason_and_the_other_readings(self) -> None:
        words = fixture_hold_words()
        held_reasons: list[admission_records.HomeHeld] = []
        for has_saved_words in (False, True):
            with mock.patch.object(store, "host_name", return_value="natedev"), AdmissionFixture() as fixture, fixture.loop_turn():
                holders = fixture.root / "holders"
                _ = build_hold.write_hold(holders, build_hold.HolderIdentity("research", "research"),
                    "a disk walk", build_hold.NoReleaseEta(), datetime.fromtimestamp(fixture.clock.now(), UTC))
                if has_saved_words:
                    path = build_hold.holder_path(holders, "research")
                    record = cast(dict[str, object], json.loads(path.read_text()))
                    _ = path.write_text(json.dumps({**record, "words": hold_words.words_record(words)}) + "\n")
                request = fixture.service_request()
                waiting, = fixture.server.handle_request(request)
                assert isinstance(waiting, wire.Wait)
                held_step, = queue_snapshot.read_view_snapshot(fixture.state_dir).reading.view.waiting
            assert isinstance(held_step.reason, admission_records.HomeHeld)
            held_reasons.append(held_step.reason)
        held_without_words, held_with_words = held_reasons
        hold_reason = "natedev is held by research for a disk walk; waiting for release"
        reasons = (
            (admission_records.PressureUnavailable("cannot read /private/proc/pressure/memory"), "/private/proc/pressure/memory", False),
            (admission_records.StartSpacingWait(200_010), "another step just started; the queue waits a few seconds between starts", False),
            (placement.CargoFolderWait(), placement.CARGO_FOLDER_WAIT_REASON, False),
            (admission_records.BehindHead("first", 1, "head-session"), "behind", False),
            (admission_records.BehindHead("compiler", 2, "second-session"), "behind compiler: nextest, which waits for memory on natedev", True),
            (held_without_words, hold_reason, False),
            (held_with_words, hold_reason + " | " + hold_words.words_line(words), False),
        )
        for reason, expected, has_blocker in reasons:
            with self.subTest(reason=reason):
                reading = with_wait_reason(reservation_reading(), reason)
                if has_blocker:
                    first = admission_records.WaitingStep(201, "first-session", "first", "build",
                        "/fixture", 1, admission_records.GIB, admission_records.ReadyForAdmission())
                    second = replace(first, pid=202, session_id="second-session", session_name="second",
                        step="nextest", since=2, reason=admission_records.NeedsMemory(), unit="compiler")
                    reading = replace(reading, view=replace(reading.view,
                        waiting=(first, second, *reading.view.waiting)))
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
                    page = memory_feed.reading()
                row = page["waiters"][-1 if has_blocker else 0]
                self.assertIn(expected, row["reason"])
                if isinstance(reason, admission_records.HomeHeld):
                    self.assertEqual(row["reason"], expected)
                    self.assertEqual(row.get("why"), "build hold")
                if isinstance(reason, placement.CargoFolderWait):
                    self.assertEqual(row["name"], "fixture: nextest")
                if has_blocker:
                    self.assertNotIn("first step in line", row["reason"])
                self.assertTrue(page["walk"])
                self.assertGreater(page["room"], 0)

    def test_a_wait_behind_another_follower_keeps_the_complete_reason(self) -> None:
        head = admission_records.WaitingStep(201, "head-session", "builds", "test-affected", "/fixture", 1,
            admission_records.GIB, admission_records.NeedsMemory(attempt=admission_records.RetryAfterMemoryStop()))
        middle = replace(head, pid=202, session_id="middle-session", session_name="queue", step="verify hana", since=2,
            reason=admission_records.BehindHead("builds", 1, "head-session"))
        cause = admission_records.BehindHead("queue", 2, "middle-session")
        reading = with_wait_reason(reservation_reading(), cause)
        follower, = reading.view.waiting
        head_reason = "retry after a memory stop: no room"
        middle_reason = f"behind builds: test-affected, which waits for {head_reason}"
        follower_reason = f"behind queue: verify hana, which waits for {middle_reason}"
        blocker = admission_records.HeldBehindHead(admission_records.Waiter(
            pid=middle.pid, start_time="", need=middle.need, since=middle.since,
            session_name=middle.session_name, step=middle.step))
        for waiting in ((head, middle, follower), (middle, head, follower)):
            with self.subTest(order=[step.pid for step in waiting]):
                moved = replace(reading, view=replace(reading.view, waiting=waiting))
                reply = wait_reply(cause, 3, text=f"behind #{waiting.index(middle) + 1}")
                snapshot = replace(reply.snapshot, head_reason=cause,
                    decision=replace(reply.snapshot.decision, order_hold=blocker),
                    blocker_phrase=admission_records.blocking_wait_phrase(middle.reason, waiting))
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(moved)),
                      redirect_stderr(io.StringIO()) as output):
                    page = memory_feed.reading()
                    admission_client.WaitOutput()(replace(reply, snapshot=snapshot))
                self.assertIn(f"reason: {follower_reason}", output.getvalue().split("; "))
                self.assertEqual({row["pid"]: row["reason"] for row in page["waiters"]},
                    {head.pid: head_reason, middle.pid: middle_reason, follower.pid: follower_reason})

    def test_a_move_keeps_the_recorded_blocker_when_session_and_join_time_match(self) -> None:
        with AdmissionFixture() as fixture:
            _ = fixture.occupy_host()
            fixture.free(0)
            since = fixture.clock.now() - 1
            head = fixture.request(step="test-affected", since=since)
            head = replace(head, identity=replace(head.identity, unit="builds"))
            other = fixture.request(since=since)
            other = replace(other, identity=replace(other.identity, session_id=head.identity.session_id, unit="queue"))
            follower = fixture.request()
            server = fixture.server
            for request in (head, other, follower):
                self.assertIsInstance(server.handle_request(request)[0], wire.Wait)
            wait = server.waiters[follower.episode].last_reply
            assert isinstance(wait, wire.Wait)
            order = wait.snapshot.decision.order_hold
            assert isinstance(order, admission_records.HeldBehindHead)
            self.assertEqual(admission_records.waiter_owner(order.waiter),
                             admission_records.run_owner(head.owner.pid, head.owner.start_time))
            before = queue_snapshot.read_view_snapshot(fixture.state_dir).reading
            line = before.view.move_line
            assert isinstance(line, admission_records.QueueMoveLine)
            self.assertEqual([row.pid for row in before.view.waiting], [head.owner.pid, other.owner.pid, follower.owner.pid])
            moved, = server.handle_request(wire.QueueMoveRequest(
                "move-matching-waiter", line.members[1].row_id, line.revision, wire.QueueHeadDrop()))
            assert isinstance(moved, wire.QueueMoved)
            after = queue_snapshot.read_view_snapshot(fixture.state_dir).reading
            self.assertEqual([row.pid for row in after.view.waiting], [other.owner.pid, head.owner.pid, follower.owner.pid])
            self.assertEqual(server.waiters[follower.episode].last_reply, wait)
            expected = "behind builds: test-affected, which waits for memory on natedev"
            with redirect_stderr(io.StringIO()) as output:
                admission_client.WaitOutput()(wait)
            self.assertIn(f"reason: {expected}", output.getvalue().split("; "))
            for reading in (before, after):
                with (self.subTest(order=[row.pid for row in reading.view.waiting]),
                      mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading))):
                    page = memory_feed.reading()
                    row, = (row for row in page["waiters"] if row["pid"] == follower.owner.pid)
                    self.assertEqual(row["reason"], expected)

    def test_caller_and_page_use_the_recorded_owner_at_the_second_link(self) -> None:
        with AdmissionFixture() as fixture:
            _ = fixture.occupy_host()
            fixture.free(0)
            since = fixture.clock.now() - 3
            other = fixture.request(since=since)
            head = fixture.request(step="test-affected", since=since)
            head = replace(head, identity=replace(head.identity, session_id=other.identity.session_id, unit="builds"))
            middle = fixture.request(since=since + 1)
            middle = replace(middle, identity=replace(middle.identity, unit="queue"))
            follower = fixture.request()
            for request in (other, head, middle, follower):
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.Wait)
            saved = fixture.server.waiters
            head_owner = admission_records.waiter_owner(saved[head.episode].row)
            links = {
                admission_records.waiter_owner(saved[middle.episode].row): saved[head.episode].row,
                admission_records.waiter_owner(saved[follower.episode].row): saved[middle.episode].row,
            }
            admission_pass = gate.admission_pass

            def chain_pass(inputs: admission_records.QueueInputs, now: float,
                           policy: admission_records.AdmissionPolicy) -> gate.PassResult:
                result = admission_pass(inputs, now, policy)
                rows: list[gate.PassRow] = []
                for row in result.rows:
                    if row.owner == head_owner:
                        row = replace(row, reason=admission_records.NeedsMemory(),
                            decision=replace(row.decision, order_hold=admission_records.NoOrderHold()))
                    elif (blocker := links.get(row.owner)) is not None:
                        row = replace(row, reason=admission_records.BehindHead(
                            blocker.get("unit", ""), blocker["since"], blocker.get("session_id", "")),
                            decision=replace(row.decision, order_hold=admission_records.HeldBehindHead(blocker)))
                    rows.append(row)
                return replace(result, rows=tuple(rows))

            with mock.patch.object(gate, "admission_pass", side_effect=chain_pass):
                _ = fixture.run_pass()
            reading = queue_snapshot.read_view_snapshot(fixture.state_dir).reading
            self.assertEqual([row.pid for row in reading.view.waiting],
                             [request.owner.pid for request in (other, head, middle, follower)])
            wait = saved[follower.episode].last_reply
            assert isinstance(wait, wire.Wait)
            expected = "behind queue: nextest, which waits for behind builds: test-affected, which waits for memory on natedev"
            with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                  redirect_stderr(io.StringIO()) as output):
                page = memory_feed.reading()
                admission_client.WaitOutput()(wait)
            row, = (row for row in page["waiters"] if row["pid"] == follower.owner.pid)
            self.assertEqual(row["reason"], expected)
            self.assertIn(f"reason: {expected}", output.getvalue().split("; "))

    def test_a_schema_install_during_import_restarts_a_fresh_interpreter(self) -> None:
        cases = (("scripts.build_queue", "snapshot_codec", "codec"), ("scripts.buildlog", "charts", "charts"))
        for package, module, alias in cases:
            with self.subTest(module=module):
                installed = self.root / "installed" / module
                source = Path(memory_feed.__file__).resolve().parents[1]
                _ = shutil.copytree(source, installed / "scripts", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                (installed / "config").mkdir()
                _ = shutil.copyfile(conf.path("memory_feed"), installed / "config/memory_feed.conf")
                _ = write_config_fixture(installed / 'config/console.conf')
                _ = write_config_fixture(installed / "config/waits.conf")
                probe = textwrap.dedent("""
                    import builtins
                    import json
                    import sys
                    from pathlib import Path
                    from unittest import mock

                    root = Path(sys.argv[1])
                    source = root / sys.argv[2].replace('.', '/') / (sys.argv[3] + '.py')
                    original_import = builtins.__import__
                    changed = False
                    def install_during_import(name, globals=None, locals=None, fromlist=(), level=0):
                        global changed
                        result = original_import(name, globals, locals, fromlist, level)
                        if name == sys.argv[2] and sys.argv[3] in fromlist and not changed:
                            changed = True
                            source.write_text(source.read_text() + '\\nfrom dataclasses import dataclass\\n'
                                '@dataclass(frozen=True)\\nclass InstalledSchemaRevision:\\n    revision: str\\n')
                        return result
                    builtins.__import__ = install_during_import
                    from scripts.build_queue import memory_feed
                    builtins.__import__ = original_import
                    assert changed
                    assert not hasattr(getattr(memory_feed, sys.argv[4]), 'InstalledSchemaRevision')
                    with (mock.patch.object(memory_feed.program_memory_feed, 'configured_feed', return_value=None),
                          mock.patch.object(memory_feed.admission_client, 'view',
                            side_effect=AssertionError('The old decoder must not read the queue'))):
                        status = memory_feed.main(['--once', '--code-root', str(root)])
                    print(json.dumps({'status': status, 'changed':
                        memory_feed.LOADED_FEED_CODE_VERSION != memory_feed.installed_feed_code_version(root)}))
                    sys.exit(status)
                """)
                result = subprocess.run([sys.executable, "-c", probe, str(installed), package, module, alias], cwd=installed,
                    env={**os.environ, "PYTHONPATH": str(installed / "scripts/lib/python_startup")}, capture_output=True, text=True,
                    timeout=test_hang_guard.TEST_HANG_GUARD_SECS, check=False)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout), {"status": 1, "changed": True})
                restarted = textwrap.dedent("""
                    import sys
                    from unittest import mock
                    from scripts.build_queue import memory_feed
                    decoded = memory_feed.codec.parse_snapshot_value(
                        {'kind': 'InstalledSchemaRevision', 'revision': 'after'},
                        getattr(memory_feed, sys.argv[2]).InstalledSchemaRevision)
                    with (mock.patch.object(memory_feed.program_memory_feed, 'configured_feed', return_value=None),
                          mock.patch.object(memory_feed.queue_view, 'refresh_mac_builds'),
                          mock.patch.object(memory_feed.scheduled_runs.ScheduledRuns, 'refresh',
                            return_value={'read_at': 200001, 'zone': 'UTC', 'jobs': []}),
                          mock.patch.object(memory_feed, 'STEVE_DUMP_COMMAND', (str(memory_feed.PROC / 'missing-steve'),)),
                          mock.patch.object(memory_feed, 'steve_journal', return_value=''),
                          mock.patch.object(memory_feed, 'report_reading',
                            return_value=memory_feed.charts.IndexUnavailable('private report fixture')),
                          mock.patch.object(memory_feed, 'reading', return_value={
                            'ok': True, 'read_at': 200001, 'decoder_revision': decoded.revision})):
                        sys.exit(memory_feed.main(['--once', '--code-root', sys.argv[1]]))
                """)
                result = subprocess.run([sys.executable, "-c", restarted, str(installed), alias], cwd=installed,
                    env={**os.environ, "PYTHONPATH": str(installed / "scripts/lib/python_startup")}, capture_output=True, text=True,
                    timeout=test_hang_guard.TEST_HANG_GUARD_SECS, check=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                page = cast(dict[str, object], json.loads((self.output / "memory.json").read_text()))
                self.assertEqual(page["decoder_revision"], "after")

    def test_retired_copy_wait_does_not_reach_the_queued_table(self) -> None:
        reading = cloud_reading(with_wait_reason(captured_reading(), admission_records.NeedsMemory()))
        folder = self.root / "buildlog" / "admission"
        folder.mkdir(parents=True)
        now = reading.explanation.now
        encoded = wire.encode_reply(wire.ViewReply(reading))
        queue_snapshot.write_view_snapshot(folder, now, now, encoded.encode())
        before = memory_feed.reading()

        envelope = cast(dict[str, object], json.loads(encoded))
        reply = cast(dict[str, object], envelope["data"])
        saved = cast(dict[str, object], reply["reading"])
        identity = wire.Identity("slot-session", "slot-showrunner", "gate", "proof", "slot-unit")
        for facts in (identity, replace(identity, job=StepJob("test-all", unit="widget"))):
            with self.subTest(job=facts.job):
                saved["repository_slots"] = [{
                    "kind": "RepositorySlotRow",
                    "owner": codec.snapshot_value(wire.Owner(701001, "start")),
                    "identity": codec.snapshot_value(facts),
                    "since": now - 60,
                    "machine": "natedev",
                    "wait": {"kind": "RepositorySlotWaiting", "repository": "widget", "held": [1, 2], "maximum": 2},
                }]
                queue_snapshot.write_view_snapshot(folder, now, now, json.dumps(envelope).encode())
                after = memory_feed.reading()
                self.assertEqual(after["waiters"], before["waiters"])
                self.assertEqual(after["reserved"], before["reserved"])
                self.assertEqual(after["used"], before["used"])
                self.assertEqual(after["waiting"], before["waiting"])

    def test_wrapped_verify_command_names_the_first_call_in_feed_notes(self) -> None:
        verify = "bash ~/.claude/scripts/direct/verify.sh --session-dir"
        cases = (
            ("startup", f"{verify} /fixture/sessions/startup test hana --filter 'name with spaces'",
             ("hana", "--filter", "name with spaces"), "verify test hana --filter 'name with spaces'"),
            ("widget", f"direnv allow . >/dev/null; direnv exec . {verify} /fixture/sessions/widget test hana_diegetic; "
             + f"{verify} /fixture/sessions/widget build hana_diegetic --example scrolling --local test",
             ("hana_diegetic",), "verify test hana_diegetic"),
        )
        for unit, command, arguments, call in cases:
            with (self.subTest(unit=unit),
                  mock.patch.object(queue_wait, "verify_package", return_value=arguments[0]) as parse):
                name, _, facts = queue_wait.command_queue_job(("bash", "-c", command), RECORDED_STEP_NAMES)
                assert isinstance(name, memory_feed.QueueRowName)
                step = f"test {arguments[0]}"
                row = memory_feed.queue_row_labels(name, name, unit=memory_feed.StaffUnitName(unit))
                self.assertEqual(row["title"], {"unit": unit, "step": step})
                self.assertEqual(memory_feed.call_notes(facts, name).get("verify"),
                    {"verb": "test", "call": call, "position": 1, "total": 1, "step": step})
                parse.assert_called_once_with("test", arguments)

    def test_queue_row_name_rejects_shell_words_and_ids_inside_names(self) -> None:
        for name in ("startup bash", "startup /bin/env", "exec -a", "startup $UNIT",
                     "test 556caf6e-713d-47c0-a8fc-5dd5e8c26ce4"):
            with self.subTest(name=name):
                self.assertIsInstance(recorded_step(name, read_step_names()), NoNamedStep)
                self.assertEqual(memory_feed.QueueRowName.script("check.service.sh"), "check.service.sh")

    def test_queue_names_are_typed_on_every_machine(self) -> None:
        _ = (self.root / "build_admission.conf").write_text("ci_label=hana CI · {runner} · {job}\n")
        page = self.owner_machine_page(unit_labels.UnitLabels("unknown"), ci=True)
        for row in (*page["walk"], *page["waiters"]):
            with self.subTest(row=row["name"], machine=row.get("machine")):
                self.assertIsInstance(row["name"], memory_feed.QueueRowName)

    def test_queue_row_name_skips_blank_names_wrappers_and_session_ids(self) -> None:
        self.assertIsInstance(recorded_step(" ", read_step_names()), NoNamedStep)
        for wrapper in ("bash", "sh", "zsh", "dash", "env", "direnv", "python", "python3", "python3.13"):
            with self.subTest(wrapper=wrapper):
                self.assertIsInstance(recorded_step(f"/bin/{wrapper}", read_step_names()), NoNamedStep)
                self.assertEqual(memory_feed.QueueRowName.script("script.py"), "script.py")
                self.assertIsInstance(memory_feed.QueueRowName.recorded_program(wrapper), NoNamedStep)
        for program in ("make", "c++"):
            with self.subTest(program=program):
                self.assertEqual(memory_feed.QueueRowName.recorded_program(program), program)
        self.assertIsInstance(recorded_step("556caf6e-713d-47c0-a8fc-5dd5e8c26ce4", read_step_names()), NoNamedStep)

    def test_every_recorded_build_step_has_its_own_name(self) -> None:
        script = Path(__file__).resolve().parents[1] / "direct/verify.sh"
        accepted = re.search(r'^case "\$CMD" in\n    ([\w|-]+)\) ;;', script.read_text(), re.MULTILINE)
        assert accepted is not None
        verbs = set(accepted[1].split("|"))
        jobs = (("gate.py",), ("gate.py", "--tests-only"), ("gate.py", "--types-only"),
                ("gate.py", "--promote-only"), ("gate.py", "--affected"), ("gate.py", "--affected", "--module", "test_sample"))
        recorded_jobs: list[str] = []
        for command in jobs:
            job = command_job(command)
            assert isinstance(job, StepJob)
            recorded_jobs.append(job.step)
        steps = verbs | parse.CARGO_BUILD_VERBS | RECORDED_VERBS | set(recorded_jobs)
        for step in sorted(steps):
            with self.subTest(step=step):
                self.assertEqual(parse.step_name(["cargo", step]), step)
                name = recorded_step(step, RECORDED_STEP_NAMES)
                self.assertIsInstance(name, memory_feed.QueueRowName)
                self.assertEqual(name, "cargo run" if step == "run" else step)

    def test_script_name_survives_recorded_package_metadata(self) -> None:
        self.assertEqual(memory_feed.build_row_step("/fixture/check_rows.py", "hana", "hana", "/fixture/hana",
                                                   RECORDED_STEP_NAMES), "check_rows.py")

    def test_between_steps_hold_uses_the_recorded_step_text(self) -> None:
        inputs = captured_reading().explanation.decided_from
        policy = admission_policy_fixture()
        run = LiveBuildRun(101, "101", inputs.now - 15)
        for step, names in ((parse.step_name(["bash", "-c", ":"]), ["bash"]), ("", [])):
            with self.subTest(step=step):
                reservation = memory_tests.ProgressKeepAsideTests.reservation(step, need=admission_records.GIB)
                reservation.update(repo="", worktree="/", run_origin=admission_records.CallerRun(run))
                slot = gate.ended_step_slot(reservation, inputs.now, policy)
                assert isinstance(slot, admission_records.BetweenStepsSlot)
                reading = gate.queue_read_from(replace(inputs, slots=(slot,)), policy)
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
                    page = memory_feed.reading()
                self.assertEqual([row["name"] for row in page["walk"]], names)
                self.assertEqual(page["reserved"], 1.0)

    def test_a_wait_without_a_name_source_keeps_other_waits_in_order(self) -> None:
        base = with_wait_reason(captured_reading(), admission_records.NeedsMemory())
        known = replace(base.view.waiting[0], step="check")
        for step, folder, names in (("", "", []), (parse.step_name(["bash", "-c", ":"]), "/", ["fixture: bash"]),
                                    ("unknown", "/", ["fixture: unknown"])):
            with self.subTest(step=step, folder=folder):
                missing = replace(known, pid=known.pid + 1, step=step, project="", folder=folder)
                reading = cloud_reading(replace(base, view=replace(base.view, waiting=(missing, known))))
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
                    page = memory_feed.reading()
                self.assertEqual([row["name"] for row in page["waiters"]],
                                 [*names, "fixture: check", "route-two"])

    def test_blank_or_unrelated_configured_name_uses_the_verb(self) -> None:
        for text in ("", "umask"):
            with self.subTest(text=text):
                _ = write_config_fixture(self.root / "build_steps.conf", f"names.test={text}\n")
                self.assertEqual(recorded_step("test", read_step_names()), "test")

    def test_recorded_queue_rows_always_have_a_name(self) -> None:
        _ = write_config_fixture(self.root / "build_steps.conf", "names.test=\n")
        make = parse.step_name(["make", "-f", "/fixture/Makefile"])
        bash = parse.step_name(["bash", "-c", ":"])
        cxx = parse.step_name(["c++", "/fixture/main.cpp"])
        cases = (("", "hana"), (" ", "hana"), ("556caf6e-713d-47c0-a8fc-5dd5e8c26ce4", "hana"),
                 ("umask", "hana"), ("$UNIT", "hana"), ("unrecognized", "local repo"),
                 ("unrecognized", "hana"), ("test", "hana"), ("mend", "local repo"), ("install", ""), ("fix", ""),
                 (make, ""), (bash, ""), (cxx, ""))
        policy = admission_policy_fixture()
        gib = admission_records.GIB
        for step, repository in cases:
            with self.subTest(step=step, repository=repository):
                folder = f"/fixture/{repository}" if repository else "/"
                reservation = memory_tests.ProgressKeepAsideTests.reservation(step)
                reservation.update(repo=repository, worktree=folder)
                inputs = memory_tests.ProgressKeepAsideTests.inputs((reservation,), (
                    admission_records.MeasuredMemory(gib, anonymous=admission_records.AnonymousRunUse(gib)),))
                inputs = replace(inputs, running=(replace(inputs.running[0], project=repository),))
                run = LiveBuildRun(101, "101", inputs.now - 15)
                ended = gate.ended_step_slot({**reservation, "run_origin": admission_records.CallerRun(run)}, inputs.now, policy)
                self.assertIsInstance(ended, admission_records.BetweenStepsSlot)
                assert isinstance(ended, admission_records.BetweenStepsSlot)
                legacy = admission_records.BetweenStepsSlot(LiveBuildRun(102, "102", run.started_at),
                    "legacy", gib, ended.lifetime, admission_records.HoldPredatesStepFacts())
                read = with_converted_executions(gate.queue_read_from(replace(inputs, slots=(ended, legacy)), policy))
                read = with_wait_reason(read, admission_records.NeedsMemory())
                wait = replace(read.view.waiting[0], step=step, project=repository, folder=folder)
                token = replace(wait, pid=201, reason=admission_records.TokenWaitingWaiter(wait.since))
                cloud = cloud_reading(replace(read, view=replace(read.view, waiting=(wait, token))))
                cloud = replace(cloud, cloud=tuple(replace(row, identity=replace(row.identity, step=step))
                    for row in cloud.cloud))
                build = queue_view.MacBuild(90082, folder, inputs.now - 30, f"cargo {step}", repository)
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(cloud)),
                      mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(inputs.now, (build,)))):
                    page = memory_feed.reading()
                # Each row shows `<owner>: <what>`; this test checks the "what" part.
                by_pid = {row["pid"]: row["name"].rpartition(codec.ROW_SEPARATOR)[2]
                          for row in (*page["walk"], *page["waiters"]) if isinstance(row["pid"], int)}
                if not repository:
                    expected_names = {pid: step for pid in (50, 101, 200, 201, 900)}
                    for pid, name in expected_names.items():
                        with self.subTest(pid=pid):
                            self.assertIn(pid, by_pid)
                            self.assertEqual(by_pid[pid], name)
                self.assertTrue({50, 101, 200, 201, 900, 700001, 700002, 90082} <= by_pid.keys())
                self.assertNotIn(legacy.run.pid, by_pid)
                shown_reserved = sum(row["reserved"] for row in page["walk"] if "reserved" in row)
                self.assertEqual(page["reserved"], shown_reserved + legacy.bytes / gib)
                if step == "unrecognized":
                    self.assertEqual(by_pid[101], f"{repository} build")
                if step in ("test", "mend"):
                    self.assertEqual(by_pid[101], step)
                for row in (*page["walk"], *page["waiters"]):
                    with self.subTest(pid=row["pid"]):
                        self.assertTrue(row["name"].strip())
                        self.assertNotIn(row["name"], {"run", "Build step", "Between steps", "Unknown program"})

    def test_move_progress_uses_only_the_top_level_bump_record(self) -> None:
        fixture = self.bump_fixture()
        expected = person_actions.bump_progress(fixture.state_dir)
        state = fixture.state_dir / "state.json"
        data = cast(dict[str, object], json.loads(state.read_bytes()))
        data["ledger"] = {"unrelated": "large" * 100000, "bumps": {}}
        _ = state.write_text(json.dumps(data, separators=(",", ":")))
        self.assertTrue(expected.refusals)
        self.assertEqual(memory_feed.move_progress(fixture.state_dir), replace(expected, moves={}))

    def test_move_progress_rejects_a_null_last_duplicate_move_time(self) -> None:
        fixture = self.bump_fixture()
        path = fixture.state_dir / "state.json"
        data = cast(dict[str, object], json.loads(path.read_bytes()))
        bumps = cast(dict[str, object], data["bumps"])
        move = person_actions.AppliedBump("step", fixture.fixture_owner(200, "200"), 1.0, "user", 2, 1, 3.0)
        bumps["moves"] = {"step": codec.snapshot_value(move)}
        valid = json.dumps(data, separators=(",", ":"))
        self.assertIn('"at":3.0', valid)
        _ = path.write_text(valid.replace('"at":3.0', '"at":3,"at":null'))
        self.assertEqual(memory_feed.move_progress(fixture.state_dir), person_actions.BumpProgress())

    def test_move_progress_rejects_a_5000_digit_ledger_integer(self) -> None:
        fixture = self.bump_fixture()
        path = fixture.state_dir / "state.json"
        valid = path.read_bytes()
        self.assertTrue(valid.startswith(b"{"))
        _ = path.write_bytes(b'{"large":' + b"9" * 5000 + b"," + valid[1:])
        self.assertEqual(memory_feed.move_progress(fixture.state_dir), person_actions.BumpProgress())

    def test_move_progress_accepts_utf16_state(self) -> None:
        fixture = self.bump_fixture()
        path = fixture.state_dir / "state.json"
        expected = person_actions.bump_progress(fixture.state_dir)
        self.assertTrue(expected.refusals)
        _ = path.write_bytes(path.read_text().encode("utf-16"))
        self.assertEqual(memory_feed.move_progress(fixture.state_dir), replace(expected, moves={}))

    def test_move_progress_rejects_corrupt_json_outside_bumps(self) -> None:
        fixture = self.bump_fixture()
        path = fixture.state_dir / "state.json"
        valid = path.read_bytes()
        self.assertTrue(memory_feed.move_progress(fixture.state_dir).refusals)
        _ = path.write_bytes(valid.replace(b'"ledger":', b'"ledger":!,', 1))
        self.assertEqual(memory_feed.move_progress(fixture.state_dir), person_actions.BumpProgress())

    def test_move_progress_discards_large_move_history(self) -> None:
        fixture = self.bump_fixture()
        path = fixture.state_dir / "state.json"
        data = cast(dict[str, object], json.loads(path.read_bytes()))
        bumps = cast(dict[str, object], data["bumps"])
        expected = person_actions.bump_progress(fixture.state_dir)
        move = person_actions.AppliedBump("step", fixture.fixture_owner(200, "200"), 1.0, "user", 2, 1, 3.0)
        bumps["moves"] = dict.fromkeys(map(str, range(10000)), codec.snapshot_value(move))
        _ = path.write_text(json.dumps(data, separators=(",", ":")))
        self.assertEqual(len(person_actions.bump_progress(fixture.state_dir).moves), 10000)
        self.assertEqual(memory_feed.move_progress(fixture.state_dir), replace(expected, moves={}))

    def test_bump_notices_show_saved_time_and_refusal_until_the_pass(self) -> None:
        fixture = self.bump_fixture()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root), "USER_ZONE": "America/Los_Angeles"}):
            waiting = memory_feed.reading()["bump_notices"]
            self.assertEqual(waiting, [
                {"unit": "queue", "detail": "not applied: the step left the queue"},
                {"unit": "report", "detail": "saved at 08:30 PST, waiting for the queue"},
            ])
        _ = fixture.server.run_pass()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root), "USER_ZONE": "America/Los_Angeles"}):
            applied = memory_feed.reading()
        self.assertEqual(applied["bump_notices"], waiting[:1])
        self.assertEqual(applied["queued_priority_units"], ["report"])

    def test_applied_bump_orders_the_rows_after_restart_and_the_rows_carry_no_move(self) -> None:
        # nate, 11-30 (List 919): the Moved column is removed, so no row carries last_move.
        fixture = self.enterContext(AdmissionFixture(log_dir=self.root / "buildlog"))
        fixture.free(0)
        fixture.hold_starts()
        fixture.clock.epoch = datetime(2026, 11, 23, 20, 22, tzinfo=UTC).timestamp()
        plain = fixture.request(owner=fixture.fixture_owner(200, "200"))
        request = fixture.request(owner=fixture.fixture_owner(201, "201"), since=fixture.clock.now() + 1)
        request = replace(request, identity=replace(request.identity, unit="report"),
                          sidecar=str(fixture.scope(request.owner)))
        _ = fixture.server.handle_request(plain)
        _ = fixture.server.handle_request(request)
        _ = self.enterContext(mock.patch.object(unit_labels, "unit_labels_for", return_value={
            plain.identity.session_id: unit_labels.UnitLabels("phases", "fixture-runner", "phases"),
            request.identity.session_id: unit_labels.UnitLabels("report", "fixture-runner", "report"),
        }))
        key = fixture.server.waiters[request.episode].row.get("move_id", "")
        assert key
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        nate = fixture_member("showrunner", name="nate")
        _ = fixture_member("unit", name="nate", parent=nate.id)
        person_actions.save_bump(fixture.state_dir, person_actions.Bump("move-201",
            person_actions.SetBump(key, 2), "report", str(nate.id), fixture.clock.now(), "urgent"))
        _ = fixture.server.run_pass()
        fixture.restart()
        _ = fixture.server.handle_request(plain)
        _ = fixture.server.handle_request(request)
        _ = fixture.server.run_pass()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root), "USER_ZONE": "America/Los_Angeles"}):
            page = memory_feed.reading()
            waiting = page["waiters"]
            registry = page.get("staff_names", {})
            self.assertNotIn("nate", registry)
            self.assertIn('data-color-text="role.showrunner"', registry.get(nate.id, ""))
            self.assertEqual(page["priority_text"], 'queue priority: report (nate: "urgent")')
            self.assertEqual(waiting[0].get("priority_lines"), ['report (nate: "urgent")'])
            self.assertEqual([(row["pid"], "last_move" in row) for row in waiting], [(201, False), (200, False)])
        fixture.free(60 * admission_records.GIB)
        write_pressure_reading(fixture.root / "pressure")
        _ = fixture.server.handle_request(request)
        _ = fixture.server.run_pass()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root), "USER_ZONE": "America/Los_Angeles"}):
            running = memory_feed.reading()["walk"]
            moved, = [row for row in running if row["pid"] == 201]
            self.assertNotIn("last_move", moved)

    def move_fixture(self) -> AdmissionFixture:
        fixture = self.enterContext(AdmissionFixture(log_dir=self.root / "buildlog"))
        fixture.free(0)
        fixture.hold_starts()
        fixture.clock.epoch = datetime(2026, 11, 23, 16, 30, tzinfo=UTC).timestamp()
        request = fixture.request(owner=fixture.fixture_owner(200, "200"))
        request = replace(request, identity=replace(request.identity, unit="report"))
        _ = self.enterContext(mock.patch.object(unit_labels, "unit_labels_for",
            return_value={request.identity.session_id: unit_labels.UnitLabels("report", "fixture-runner", "report")}))
        _ = fixture.server.handle_request(request)
        approved_moves.save_action(fixture.state_dir, approved_moves.PersonAction("gone",
            approved_moves.MoveRun("departed-step", 3, approved_moves.WordsApproval(), 1), "queue",
            admission_records.PLAIN_SHELL_ACTOR, "", fixture.clock.now(), "urgent"))
        _ = fixture.server.run_pass()
        step_key = fixture.server.waiters[request.episode].row.get("move_id", "")
        assert step_key
        approved_moves.save_action(fixture.state_dir, approved_moves.PersonAction("waiting",
            approved_moves.MoveRun(step_key, 1, approved_moves.WordsApproval(), 1), "report",
            admission_records.PLAIN_SHELL_ACTOR, "", fixture.clock.now(), "urgent"))
        return fixture

    def test_move_notices_show_saved_time_and_refusal_until_the_pass(self) -> None:
        fixture = self.move_fixture()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root), "USER_ZONE": "America/Los_Angeles"}):
            waiting = memory_feed.reading()["move_notices"]
            self.assertEqual(waiting, [
                {"unit": "queue", "detail": "Not applied: the run left the queue"},
                {"unit": "report", "detail": "Move saved at 08:30 PST, waiting for the queue"},
            ])
        _ = fixture.server.run_pass()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root), "USER_ZONE": "America/Los_Angeles"}):
            applied = memory_feed.reading()
        # An applied record of the same actor clears that actor's earlier refusal.
        self.assertEqual(applied["move_notices"], [])
        first = applied["waiters"][0]
        self.assertEqual(first.get("approved_move"), {"from_place": 1, "to_place": 1, "at": "08:30 PST", "by": "nate in a plain shell",
                                                      "words": "urgent", "grant": False})

    def test_an_approved_move_orders_the_rows_after_restart_and_the_rows_carry_no_last_move(self) -> None:
        # nate, 11-30 (List 919): the Moved column is removed, so no row carries last_move.
        fixture = self.enterContext(AdmissionFixture(log_dir=self.root / "buildlog"))
        fixture.free(0)
        fixture.hold_starts()
        fixture.clock.epoch = datetime(2026, 11, 23, 20, 22, tzinfo=UTC).timestamp()
        plain = fixture.request(owner=fixture.fixture_owner(200, "200"))
        request = fixture.request(owner=fixture.fixture_owner(201, "201"), since=fixture.clock.now() + 1)
        request = replace(request, identity=replace(request.identity, unit="report"),
                          sidecar=str(fixture.scope(request.owner)))
        _ = fixture.server.handle_request(plain)
        _ = fixture.server.handle_request(request)
        _ = self.enterContext(mock.patch.object(unit_labels, "unit_labels_for", return_value={
            plain.identity.session_id: unit_labels.UnitLabels("phases", "fixture-runner", "phases"),
            request.identity.session_id: unit_labels.UnitLabels("report", "fixture-runner", "report"),
        }))
        key = fixture.server.waiters[request.episode].row.get("move_id", "")
        assert key
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        nate = fixture_member("showrunner", name="nate")
        approved_moves.save_action(fixture.state_dir, approved_moves.PersonAction("move-201",
            approved_moves.MoveRun(key, 2, approved_moves.WordsApproval(), 1), "report", str(nate.id), str(nate.id),
            fixture.clock.now(), "urgent"))
        _ = fixture.server.run_pass()
        fixture.restart()
        _ = fixture.server.handle_request(plain)
        _ = fixture.server.handle_request(request)
        _ = fixture.server.run_pass()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root), "USER_ZONE": "America/Los_Angeles"}):
            waiting = memory_feed.reading()["waiters"]
            self.assertEqual([(row["pid"], "last_move" in row) for row in waiting], [(201, False), (200, False)])
            self.assertEqual(waiting[0].get("approved_move"), {"from_place": 2, "to_place": 1, "at": "12:22 PST", "by": "nate",
                                                               "words": "urgent", "grant": False})
        fixture.free(60 * admission_records.GIB)
        write_pressure_reading(fixture.root / "pressure")
        _ = fixture.server.handle_request(request)
        _ = fixture.server.run_pass()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root), "USER_ZONE": "America/Los_Angeles"}):
            running = memory_feed.reading()["walk"]
            moved, = [row for row in running if row["pid"] == 201]
            self.assertNotIn("last_move", moved)

    def test_queue_priority_reaches_the_feed_and_clears_when_removed(self) -> None:
        base = captured_reading()
        first = with_queue_priority(base)
        priority = first.explanation.priority
        assert isinstance(priority, admission_records.QueuePriority)
        two = replace(first, explanation=replace(first.explanation, priority=admission_records.QueuePriority(
            (*priority.entries, {"kind": "UnitPriorityEntry", "unit": "cables", "why": "urgent", "set_at": first.explanation.now,
                                 "set_by": "actor"}))))
        cases = ((first, "queue priority: research (the user's bump)"),
                 (two, "queue priority: research (the user's bump), cables (urgent)"), (base, ""))
        for reading, expected in cases:
            with self.subTest(expected=expected):
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
                    payload = memory_feed.reading()
                self.assertEqual(payload["priority_text"], expected)
                entries = reading.explanation.priority
                self.assertEqual(payload["unmatched_priority_entries"],
                    list(entries.entries) if isinstance(entries, admission_records.QueuePriority) else [])

    def test_queued_priorities_follow_the_captured_order_and_clear_when_removed(self) -> None:
        base = reservation_reading()
        for units, expected in (((), []), (("research",), ["research"]),
                                (("research", "cables"), ["research", "cables"]),
                                (("cables", "research", "absent"), ["research", "cables"]),
                                (("absent",), [])):
            with self.subTest(priority=units):
                reading = queued_reading(base, units)
                labels = {step.session_id: unit_labels.UnitLabels(step.unit, "fixture-runner", step.unit)
                          for step in reading.view.waiting}
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                      mock.patch.object(unit_labels, "unit_labels_for", return_value=labels)):
                    payload = memory_feed.reading()
                self.assertEqual(payload["queued_priority_units"], expected)
                self.assertEqual([row["pid"] for row in payload["waiters"]], [200, 201, 202, 203])
                self.assertEqual([row["since"] for row in payload["waiters"]], [100, 90, 80, 70])
                decoded = cast(dict[str, object], json.loads(memory_feed.page_json(payload)))
                self.assertEqual(decoded["queued_priority_units"], expected)

    def test_queue_notes_follow_the_head_and_the_priority_unit(self) -> None:
        reading = cloud_reading(with_queue_priority(with_wait_reason(
            reservation_reading(), admission_records.StartSpacingWait(110))))
        for priority, unit in ((True, "research"), (False, "research"), (True, "other")):
            with self.subTest(priority=priority, unit=unit):
                labels = {step.session_id: unit_labels.UnitLabels("fixture", "fixture-production", unit)
                          for step in (*reading.view.running, *reading.view.waiting)}
                current = reading if priority else replace(reading, explanation=replace(
                    reading.explanation, priority=admission_records.NoQueuePriority()))
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(current)),
                      mock.patch.object(unit_labels, "unit_labels_for", return_value=labels)):
                    page = memory_feed.reading()
                for row in (*page["walk"], *page["waiters"]):
                    expected = ["research (the user's bump)"] if priority and row["unit"] == "research" else []
                    self.assertEqual(row.get("priority_lines", []), expected)
                    self.assertEqual([entry["unit"] for entry in row.get("priority_entries", [])],
                                     ["research"] if expected else [])
                self.assertEqual(page["unmatched_priority_lines"],
                    ["research (the user's bump)"] if priority and unit == "other" else [])
                self.assertEqual([row for row in page["waiters"] if "head_room" in row], [])
                self.assertNotIn("head_text", page)

    def test_can_run_on_names_the_mac_only_when_its_routes_allow_the_step(self) -> None:
        for fit, expected in ((target_availability.Allowed("busy with nextest hana"), "natedev or mac"),
                              (target_availability.NotAllowed("creates a Linux install"), "natedev"),
                              (target_availability.FitUnreadable("Mac state unreadable"), "natedev"),
                              (target_availability.NoMacTarget(), "natedev")):
            with self.subTest(fit=fit):
                self.assertEqual(memory_feed.local_runs_on(fit).text(), expected)

    def test_can_run_on_names_a_route_that_limits_the_step_before_the_mac_routes(self) -> None:
        routes = target_availability.MacRoutes((snapshot(MAC, targets.Free()), snapshot(NATEDEV, targets.Free())), {}, UTC)
        for route, expected in ((target_config.WRITES_TREE, "natedev"),
                                (target_config.MAC_ONLY, "mac"),
                                (target_config.PinnedTarget("mac"), "mac"),
                                (target_config.PinnedTarget("natedev"), "natedev")):
            with self.subTest(route=route), mock.patch.object(routes, "fit") as fit:
                self.assertEqual(memory_feed.step_runs_on(route, routes, "nextest", "/fixture/hana", "hana").text(), expected)
                self.assertEqual(memory_feed.mac_only_route(route, routes), expected == "mac")
                fit.assert_not_called()
        with mock.patch.object(routes, "fit", return_value=target_availability.Allowed("no block or claim recorded")):
            self.assertEqual(memory_feed.step_runs_on(target_config.ANY_ELIGIBLE_TARGET, routes, "nextest",
                                                      "/fixture/hana", "hana"), memory_feed.RunsOn(("natedev", "mac")))

    def test_a_mac_only_step_names_what_holds_the_mac_on_its_queued_run_and_waiting_rows(self) -> None:
        base = with_wait_reason(reservation_reading(), admission_records.ReadyForAdmission())
        reason = "it edits the merged checkout on natedev with mend and fmt, and the push goes from there"
        cases = (
            (target_config.MAC_ONLY, "mac", True, "build hold by research (hana) until released"),
            (target_config.PinnedTarget("mac"), "mac", True, "build hold by research (hana) until released"),
            (target_config.PinnedTarget("natedev"), "natedev", False, ""),
            (target_config.WRITES_TREE, "natedev", False, "edits the tree"),
            (target_config.LocalRequired(reason), "natedev", False,
             "edits the merged checkout on natedev with mend and fmt, and the push goes from there"),
        )
        for route, runs_on, mac_only, because in cases:
            with self.subTest(route=route):
                view, explanation = base.view, base.explanation
                reading = replace(base, view=replace(view,
                    running=tuple(replace(step, route=route) for step in view.running),
                    waiting=tuple(replace(step, route=route) for step in view.waiting)),
                    explanation=replace(explanation, running=tuple(replace(entry, step=replace(entry.step, route=route))
                                                                  for entry in explanation.running)))
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                      mock.patch.object(target_availability, "read_snapshots", return_value=(
                          snapshot(MAC, targets.Free()), snapshot(NATEDEV, targets.Free()))),
                      mock.patch.object(target_availability.MacRoutes, "holds", return_value="build hold by research (hana) until released")):
                    page = memory_feed.reading()
                running, = [row for row in page["walk"] if row.get("queued")]
                waiting, = page["waiters"]
                for row in (running, waiting):
                    self.assertEqual(row.get("because"), because)
                    if mac_only:
                        self.assertEqual((row.get("runs_on"), row.get("mac_state")),
                                         ("mac", "build hold by research (hana) until released"))
                    else:
                        self.assertEqual(row.get("runs_on"), runs_on)
                        self.assertNotIn("mac_state", row)
                    self.assertEqual(row.get("mac_text"), "")

    def test_target_notes_name_what_holds_the_mac_only_for_a_mac_only_step_while_something_holds_it(self) -> None:
        routes = target_availability.MacRoutes((snapshot(MAC, targets.Free()), snapshot(NATEDEV, targets.Free())), {}, UTC)
        with mock.patch.object(routes, "holds", return_value="busy with check cargo-handler"):
            self.assertEqual(memory_feed.target_notes(target_config.PinnedTarget("mac"), routes, "nextest", "/r", "p"),
                             {"runs_on": "mac", "targets": ["mac"], "because": "busy with check cargo-handler", "mac_state": "busy with check cargo-handler",
                              "mac_text": ""})
        with mock.patch.object(routes, "holds", return_value=""):
            self.assertEqual(memory_feed.target_notes(target_config.MAC_ONLY, routes, "nextest", "/r", "p"),
                             {"runs_on": "mac", "targets": ["mac"], "because": "", "mac_text": "Mac: no block or claim recorded"})

    def test_direct_request_reason_reaches_the_waiter_page(self) -> None:
        for reason in ("", "it edits the merged checkout on natedev with mend and fmt, and the push goes from there"):
            with self.subTest(reason=reason), AdmissionFixture() as fixture:
                _ = fixture.occupy_host()
                original = fixture.request(step="check")
                fixture.free(0)
                with (mock.patch.dict(os.environ, {"BUILD_QUEUE_LOCAL_REASON": reason}),
                      mock.patch.object(admission_client, "CLOCK", fixture.clock),
                      mock.patch.object(step_estimator, "step_estimate", return_value=step_estimator.StepEstimate(
                          original.profile, step_estimator.ReusableEstimate()))):
                    request = admission_client.step_request(list(original.argv), original.cwd, original.owner,
                        original.since, original.sidecar, original.episode)
                with fixture.loop_turn():
                    replies = fixture.server.handle_request(wire.parse_request(wire.encode_request(request)))
                    self.assertTrue(any(isinstance(reply, wire.Wait) for reply in replies), repr(replies))
                    reply, = fixture.server.handle_request(wire.ViewRequest())
                    assert isinstance(reply, wire.ViewReply)
                    reading = reply.reading
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
                    page = memory_feed.reading()
                row, = page["waiters"]
                self.assertEqual(row.get("runs_on"), "natedev")
                self.assertEqual(row.get("mac_text"), "")
                self.assertEqual(row.get("because"), reason.removeprefix("it ") if reason else "direct cargo command")

    def test_wait_behind_the_head_agrees_with_the_caller(self) -> None:
        gib = admission_records.GIB
        for limited in (True, False):
            with self.subTest(limited=limited), AdmissionFixture() as fixture:
                if limited:
                    _ = write_config_fixture(fixture.root / "build_targets.conf", "lanes.natedev.fixture=1\n")
                    _ = only_admitted(fixture.server.handle_request(fixture.request(step="test-affected", need=gib)))
                    fixture.allow_next_start()
                    expected = (f"behind builds: test-affected, which waits for 1 of 1 fixture runs on {fixture.server.host}"
                                " (fixture test-affected)")
                else:
                    _ = fixture.occupy_host()
                    fixture.free(0)
                    expected = "behind builds: test-affected, which waits for memory on natedev"
                head = fixture.request(step="test-affected", since=fixture.clock.now() - 1)
                head = replace(head, identity=replace(head.identity, unit="builds"))
                follower = fixture.request(step="test-affected", need=gib)
                head_wait, = fixture.connect(head).replies()
                wait, = fixture.connect(follower).replies()
                assert isinstance(head_wait, wire.Wait) and isinstance(wait, wire.Wait), (head_wait, wait)
                view, = fixture.connect(wire.ViewRequest()).replies()
                assert isinstance(view, wire.ViewReply)
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(view.reading)),
                      mock.patch.object(admission_client, "CLOCK", fixture.clock), redirect_stderr(io.StringIO()) as output):
                    page = memory_feed.reading()
                    admission_client.WaitOutput()(wait)
                row, = (row for row in page["waiters"] if row["pid"] == follower.owner.pid)
                self.assertEqual(row["reason"], expected)
                self.assertIn(f"reason: {expected}", output.getvalue().split("; "))

    def test_memory_blocker_after_a_granted_row_agrees_with_the_caller(self) -> None:
        gib = admission_records.GIB
        with AdmissionFixture() as fixture:
            fixture.hold_starts()
            now = fixture.clock.now()
            first = fixture.request(need=gib, since=now - 2)
            head = fixture.request(need=18 * gib, since=now - 1)
            head = replace(head, identity=replace(head.identity, unit="compiler"))
            follower = fixture.request(need=gib)
            for request in (first, head, follower):
                self.assertIsInstance(fixture.server.handle_request(request)[0], wire.Wait)
            fixture.free(15 * gib)
            write_pressure_reading(fixture.root / "pressure")
            with mock.patch.object(gate, "start_spacing_after", return_value=admission_records.NextStartAt(now)):
                _ = fixture.run_pass()
            self.assertIn(first.episode, fixture.server.reservations)
            wait = fixture.server.waiters[follower.episode].last_reply
            assert isinstance(wait, wire.Wait)
            decoded = wire.parse_reply(wire.encode_reply(wait))
            assert isinstance(decoded, wire.Wait)
            view, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(view, wire.ViewReply)
            with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(view.reading)),
                  mock.patch.object(admission_client, "CLOCK", fixture.clock), redirect_stderr(io.StringIO()) as output):
                page = memory_feed.reading()
                admission_client.WaitOutput()(decoded)
            expected = "behind compiler: nextest, which waits for memory on natedev"
            row, = (row for row in page["waiters"] if row["pid"] == follower.owner.pid)
            with self.subTest(display="Builds"):
                self.assertEqual(row["reason"], expected)
            with self.subTest(display="caller"):
                self.assertIn(f"reason: {expected}", output.getvalue().split("; "))

    def test_all_targets_excluded_names_each_target_in_the_row_and_tooltip(self) -> None:
        from scripts.build_queue.placement_test_support import (
            PlacementFixture, local_candidate, mac_linux_candidate, placement_request,
        )

        with PlacementFixture() as fixture:
            _ = write_config_fixture(fixture.root / "build_targets.conf", "lanes.natedev.fixture=0\nlanes.mac.hana=0\n")
            step = placement_request(fixture)
            guest = replace(mac_linux_candidate(), eligibility=placement.FixedExclusion("command"))
            candidates = (*step.constraints.candidates, guest, local_candidate(fixture))
            request = replace(step, constraints=replace(step.constraints, candidates=candidates),
                identity=replace(step.identity, verify=admission_records.VerifyCall("test", "verify test", 1, 1)))
            reply, = fixture.connect(request).replies()
            assert isinstance(reply, wire.PlacementWait), reply
            view, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(view, wire.ViewReply), view
            waiter, = view.reading.view.waiting
            self.assertIsInstance(waiter.reason, placement.AllTargetsExcluded)
            self.assertEqual(waiter.reason, placement.all_targets_excluded(reply.eligibility))
            expected = ("all targets excluded · mac: repository lane is closed · "
                        "mac-linux: the target does not support this command · natedev: the fixture lane on natedev is 0")
            self.assertEqual(limits_view.wait_words(waiter.reason).one, "1 run waits · " + expected)
            with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(view.reading)):
                page = memory_feed.reading()
            row, = page["waiters"]
            self.assertEqual(row["reason"], expected)
            self.assertEqual(row.get("candidate_reasons"), expected)
            tips, table = self.render_assignment_table(cast(dict[str, object], json.loads(memory_feed.page_json(page))))
            self.assertIn(expected, "\n".join(tips["waiters"][0]))
            self.assertIn("all targets excluded", table)

    def test_verify_wait_with_a_closed_natedev_lane_lists_the_mac(self) -> None:
        from scripts.build_queue.placement_test_support import PlacementFixture, local_candidate, placement_request, publish_candidate
        from scripts.mac_test import eligibility

        with PlacementFixture() as fixture:
            fixture.configure(next_step_gap_seconds=60)
            _ = write_config_fixture(fixture.root / "build_targets.conf", "lanes.natedev.fixture=0\n")
            _ = fixture.run_pass()
            fixture.clock.advance(1)
            step = placement_request(fixture)
            _ = publish_candidate(fixture, step, placement.TemporaryExclusion("busy"))
            request = replace(step,
                identity=replace(step.identity, verify=admission_records.VerifyCall("test", "verify test", 1, 1)),
                constraints=replace(step.constraints, candidates=(local_candidate(fixture), *step.constraints.candidates)))
            reply, = fixture.connect(request).replies()
            assert isinstance(reply, wire.PlacementWait), reply
            self.assertEqual(reply.eligibility[0].eligibility, placement.FixedExclusion("the fixture lane on natedev is 0"))
            view, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(view, wire.ViewReply)
            job = targets.RunningJob("nextest fixture", datetime.now(UTC), targets.NotSeenIdle())
            snapshots = (snapshot(MAC, targets.Running((job,))), snapshot(NATEDEV, targets.Free()))
            with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(view.reading)),
                  mock.patch.object(target_availability, "read_snapshots", return_value=snapshots),
                  mock.patch.object(build_targets, "step_policy",
                                    return_value=eligibility.KnownRepository("fixture", str(fixture.root)))):
                page = memory_feed.reading()
            row, = page["waiters"]
            self.assertEqual(row["pid"], request.owner.pid)
            self.assertEqual(row.get("runs_on"), "mac")
            self.assertEqual(row.get("targets"), ["mac"])
            self.assertEqual(row["reason"], "waiting for mac")

    def test_verify_wait_at_the_natedev_limit_keeps_its_mac_route(self) -> None:
        from scripts.build_queue.placement_test_support import PlacementFixture, local_candidate, placement_request, publish_candidate
        from scripts.mac_test import eligibility

        with PlacementFixture() as fixture:
            fixture.configure(next_step_gap_seconds=60)
            _ = write_config_fixture(fixture.root / "build_targets.conf", "lanes.natedev.fixture=1\n")
            _ = fixture.run_pass()
            _ = only_admitted(fixture.server.handle_request(fixture.request(step="test-affected")))
            fixture.allow_next_start()
            fixture.clock.advance(1)
            step = placement_request(fixture)
            busy = placement.TemporaryExclusion("busy")
            _ = publish_candidate(fixture, step, busy)
            request = replace(step,
                identity=replace(step.identity, verify=admission_records.VerifyCall("test", "verify test", 1, 1)),
                constraints=replace(step.constraints, candidates=(local_candidate(fixture), *step.constraints.candidates)))
            reply, = fixture.connect(request).replies()
            assert isinstance(reply, wire.PlacementWait), reply
            self.assertEqual(reply.wait, wire.PlacementResourceWait("mac", "busy"))
            assert isinstance(reply.wait, wire.PlacementResourceWait)
            events: list[str] = []
            with redirect_stderr(io.StringIO()) as output:
                admission_client.WaitOutput(on_event=events.append, local_reason="").resource_wait(reply.wait)
            self.assertEqual(events, ['resource {"resource":"mac","reason":"busy","holder":{"kind":"none"}}'])
            self.assertEqual(output.getvalue().splitlines(), ["waiting for mac: busy"])
            self.assertIn(placement.CandidateEligibility(step.constraints.candidates[0].destination, busy),
                          reply.eligibility)
            view, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(view, wire.ViewReply)
            waiting, = view.reading.view.waiting
            assert isinstance(waiting.reason, admission_records.HeadAdmissionStatus), waiting.reason
            limit = admission_records.RunLimitWait(1, 1, "fixture", fixture.server.host)
            self.assertEqual(waiting.reason.cause, limit)
            job = targets.RunningJob("nextest fixture", datetime.now(UTC), targets.NotSeenIdle())
            snapshots = (snapshot(MAC, targets.Running((job,))), snapshot(NATEDEV, targets.Free()))
            with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(view.reading)),
                  mock.patch.object(target_availability, "read_snapshots", return_value=snapshots),
                  mock.patch.object(build_targets, "step_policy",
                                    return_value=eligibility.KnownRepository("fixture", str(fixture.root)))):
                page = memory_feed.reading()
            row, = page["waiters"]
            self.assertEqual(row["pid"], request.owner.pid)
            self.assertEqual(row.get("runs_on"), "natedev or mac")
            self.assertEqual(row.get("targets"), ["natedev", "mac"])
            named = replace(limit, holders=("fixture test-affected",))
            self.assertEqual(row.get("candidate_reasons"), f"natedev: {admission_records.run_limit_text(named)} · mac: busy")

    def test_verify_wait_row_names_the_local_pressure_and_busy_mac(self) -> None:
        for token_first in (False, True):
            with self.subTest(token_first=token_first):
                page = self.mac_wait_during_local_pressure_page(token_first=token_first)
                place = 2 if token_first else 1
                self.assertEqual(len(page["waiters"]), place)
                if token_first:
                    self.assertEqual(page["waiters"][0].get("why"), "Cargo token")
                self.assertIn(memory_feed.MachineWait(machine="natedev", place=place, reason="memory pressure"),
                              page["waiters"][-1]["machine_waits"])
                payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                row = cast(list[dict[str, object]], payload["waiters"])[-1]
                order_note = "Newest eligible copy starts first"
                row["order_note"] = order_note
                tips, table = self.render_assignment_table(payload)
                shown = icons_as_names(table)
                self.assertIn('<span class="wait-note" data-inline-wait-reason="">[natedev] memory pressure</span>', shown)
                self.assertEqual(shown.count("memory pressure"), 1)
                self.assertIn('<span class="wait-note" data-candidate-reasons="">[mac] busy</span>', shown)
                self.assertEqual(shown.count("[mac] busy"), 1)
                self.assertIn(f'<span class="wait-note">{order_note}</span>', table)
                tip = "\n".join(tips["waiters"][-1])
                self.assertIn("natedev: memory pressure · mac: busy", tip)
                self.assertEqual(tip.count("memory pressure"), 1)
                self.assertEqual(tip.count("mac: busy"), 1)

        host, guest, scaler = gate_candidates(placement.AllowedHost())
        local = replace(host, eligibility=placement.TemporaryExclusion("memory pressure on natedev"))
        mac = replace(guest, destination=replace(guest.destination, target="mac", host="mac"),
                      eligibility=placement.TemporaryExclusion("busy"))
        local_only = placement.GateTargets(("natedev",), (("mac-linux", "off"), ("aws", "off")))
        for candidates, selection in (((local, mac, guest, scaler), None), ((local,), local_only)):
            page = self.placement_wait_page("/fixture/claude_commands", candidates, selection=selection,
                                            reason=admission_records.MemoryPressure(30.0))
            self.assertIn(memory_feed.MachineWait(machine="natedev", place=1, reason="memory pressure"),
                          page["waiters"][0]["machine_waits"])
            for unavailable in (False, True):
                with self.subTest(selection=selection, unavailable=unavailable):
                    payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                    row, = cast(list[dict[str, object]], payload["waiters"])
                    if unavailable:
                        row["head_room"] = {"unavailable": True}
                    tips, table = self.render_assignment_table(payload)
                    tip = "\n".join(tips["waiters"][0])
                    self.assertIn("Waits for", tip)
                    self.assertEqual(tip.count("natedev: memory pressure"), 1)
                    self.assertEqual(icons_as_names(table).count("[natedev] memory pressure"), 1)
                    if selection is None:
                        self.assertEqual(tip.count("mac: busy"), 1)
                        self.assertNotIn("Because", tip)
                    else:
                        self.assertIn("mac-linux: the target is off · aws: the target is off", tip)

    def test_placed_mac_build_shows_the_verify_call_without_process_evidence(self) -> None:
        page = self.mac_verify_call_page()
        placed, unrelated = [row for row in page["walk"] if row.get("kind") == "mac-build"]
        self.assertEqual(placed.get("verify"), {
            "step": "nextest", "verb": "test", "call": "verify test sample --no-cache", "position": 1, "total": 1})
        self.assertEqual(placed.get("about"), "Runs the selected tests")
        self.assertEqual(unrelated.get("about"), "Runs the selected tests")
        self.assertNotIn("verify", unrelated)
        self.assertEqual(unrelated.get("call"), "cargo nextest run")
        self.assertNotIn("call", placed)

    def test_verify_call_reaches_running_and_waiting_feed_rows(self) -> None:
        page = self.verify_call_page()
        running, = [row for row in page["walk"] if "verify" in row]
        direct, waiting = page["waiters"]
        running_call = running.get("verify")
        waiting_call = waiting.get("verify")
        assert running_call is not None and waiting_call is not None
        self.assertEqual((running_call["step"], running_call["position"]), ("nextest", 2))
        self.assertEqual((waiting_call["step"], waiting_call["position"]), ("check", 1))
        self.assertEqual(running_call["call"], "verify final sample --local 'creates a Linux install'")
        self.assertEqual(waiting_call["call"], running_call["call"])
        self.assertEqual((running_call["verb"], waiting_call["total"]), ("final", 2))
        self.assertNotIn("verify", direct)

    def test_a_verify_call_under_copies_gets_kill_through_its_copies_run(self) -> None:
        # List 1010 row d: a Verify call that copies.py runs has no detached record of its own.
        run = kill_action.GateRunCandidate(4242, "77", "session", "verify.sh")
        target = kill_action.GateKillTarget(run, kill_action.GateChild(4243, "78", "verify.sh"), staff.StaffId("unit"),
                                            "report, a unit director", "report", "unit director")
        # List 1010 row b: a Verify call that a session shell started stops by TERM to its top verify.sh.
        leader = kill_action.GateRunCandidate(4243, "78", "session", "verify.sh")
        session = kill_action.GateKillTarget(leader, kill_action.GateChild(4243, "78", "verify.sh"),
                                             staff.StaffId("unit"), "report, a unit director", "report", "unit director")
        none = kill_action.NoStopRoute()
        routes: tuple[tuple[kill_action.GateKillTarget | kill_action.NoStopRoute,
                            kill_action.GateKillTarget | kill_action.NoStopRoute, str | None], ...] = (
            (target, none, run.reference), (none, session, leader.reference), (none, none, None))
        for route, session_route, expected in routes:
            with (self.subTest(expected=expected),
                  mock.patch.object(memory_feed, "host_name", return_value="natedev"),
                  mock.patch.object(kill_action, "resolved_target", return_value=none),
                  mock.patch.object(kill_action, "copies_verify_target", return_value=route) as copies,
                  mock.patch.object(kill_action, "session_cargo_target", return_value=none),
                  mock.patch.object(kill_action, "session_verify_target", return_value=session_route)):
                page = self.verify_call_page()
            running, = [row for row in page["walk"] if "verify" in row]
            self.assertEqual(running.get("kill_ref"), expected)
            copies.assert_called_once()

    def test_the_page_shortens_calls_without_changing_the_record(self) -> None:
        cases = (
            ("verify test " + " ".join(f"--filter check_{index}" for index in range(14)),
             "verify test · 14 filters"),
            ("verify test --filter=first --filter second --no-cache", "verify test --no-cache · 2 filters"),
            ("verify check /work/project/ --manifest-path='/work/project/Cargo test.toml'",
             "verify check project '--manifest-path=Cargo test.toml'"),
            ("verify test --run-id fixture --commit f4ab123 --job 786a38ed-dffe-4fea-b6cf-814fa44aeee5",
             "verify test --run-id --commit --job"),
            ("verify final sample --local 'creates a Linux install'", "verify final sample --local 'creates a Linux install'"),
            ("verify test --filter first --filter second hana", "verify test hana · 2 filters"),
            ("verify test --filter=first --filter=second hana", "verify test hana · 2 filters"),
            ("verify test --no-cache --no-cache hana", "verify test hana · --no-cache ×2"),
            ("verify check --keep-going --keep-going hana", "verify check hana · --keep-going ×2"),
            ("verify test hana --mac screenshots --fetch target/shots",
             "verify test hana --mac screenshots --fetch target/shots"),
            ("verify test --features hana/dynamic_linking", "verify test --features hana/dynamic_linking"),
        )
        for original, expected in cases:
            with self.subTest(call=original):
                saved = admission_records.VerifyCall("test", original, 1, 1)
                verify = memory_feed.call_notes(saved, "nextest").get("verify")
                assert verify is not None
                self.assertEqual(verify["call"], expected)
                self.assertEqual(saved.call, original)

    def test_a_call_that_shlex_cannot_split_still_has_command_parts(self) -> None:
        # The Step cell tooltip is the one place that shows the call.
        notes = memory_feed.call_notes(admission_records.VerifyCall("test", "verify test hana --local 'open", 1, 1), "nextest")
        self.assertEqual(notes.get("command"), {"program": "verify", "verb": "test", "packages": ["hana"],
                                                "options": [("--local", "'open")], "lists": []})

    def test_cargo_and_gate_commands_use_the_call_formatter(self) -> None:
        cases = (
            (("cargo", "test", "-p", "sample", "--release"), "cargo test -p sample --release"),
            (("cargo", "test", "-F", "hana/dynamic_linking", "--manifest-path=work/project/Cargo.toml"),
             "cargo test -F hana/dynamic_linking --manifest-path=work/project/Cargo.toml"),
            (("cargo", "check", "--manifest-path=~/work/project/Cargo.toml"),
             "cargo check --manifest-path=Cargo.toml"),
            (("cargo", "test", "-v", "-v"), "cargo test · -v ×2"),
            (("cargo", "test", "--", "--skip", "first", "--skip", "second", "hana"), "cargo test -- hana · 2 skips"),
            (("py", "gate.py", "--tests-only", "--module", "one", "--module=two"),
             "gate.py --tests-only · 2 modules"),
            (("py", "gate.py", "--checkout", "/work/project/", "--tests-only", "--module", "suite/module"),
             "gate.py --checkout project --tests-only --module suite/module"),
        )
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                self.assertEqual(memory_feed.build_command_call(arguments), expected)

    def test_the_step_tooltip_command_splits_into_parts(self) -> None:
        cases: tuple[tuple[tuple[str, ...], memory_feed.PageCommand], ...] = (
            (("/nix/store/cargo", "nextest", "run", "-p", "a", "--package=b", "--filter", "x::y", "--filter", "x::z",
              "--", "--nocapture"),
             {"program": "cargo", "verb": "nextest", "packages": ["a", "b"], "options": [("", "run"), ("--", "--nocapture")],
              "lists": [{"flag": "--filter", "values": ["x::y", "x::z"]}]}),
            (("cargo", "test", "-v", "-v", "--", "--skip", "first", "--skip", "second", "hana"),
             {"program": "cargo", "verb": "test", "packages": [], "options": [("-v ×2", ""), ("--", "hana")],
              "lists": [{"flag": "--skip", "values": ["first", "second"]}]}),
            (("gate.py", "--tests-only", "--module", "one", "--module=two"),
             {"program": "gate.py", "verb": "", "packages": [], "options": [("--tests-only", "")],
              "lists": [{"flag": "--module", "values": ["one", "two"]}]}),
            (("verify", "final", "sample", "--local", "creates a Linux install"),
             {"program": "verify", "verb": "final", "packages": ["sample"],
              "options": [("--local", "creates a Linux install")], "lists": []}),
            (("verify", "example", "--target", "hana-gpu", "--box-type", "g4dn.2xlarge", "--region", "eu-south-1",
              "--outside-daily-limit", "Nate approved this run"),
             {"program": "verify", "verb": "example", "packages": [],
              "options": [("--target", "hana-gpu"), ("--box-type", "g4dn.2xlarge"), ("--region", "eu-south-1"),
                          ("--outside-daily-limit", "Nate approved this run")], "lists": []}),
        )
        for words, expected in cases:
            with self.subTest(words=words):
                self.assertEqual(memory_feed.command_parts(words), expected)

    def test_queued_cargo_keeps_the_command_from_the_admission_child(self) -> None:
        base = with_wait_reason(reservation_reading(), admission_records.NeedsMemory())
        waiter, = base.view.waiting
        current: admission_records.RankedWaiter = {
            "pid": waiter.pid, "start_time": "waiter", "need": waiter.need, "since": waiter.since,
            "session_id": waiter.session_id, "session_name": waiter.session_name,
            "step": waiter.step, "folder": waiter.folder, "order": admission_records.NormalOrder(),
        }
        reading = replace(base, ordered=((Path("fixture.waiting"), current),))
        proc = self.root / "proc"
        write_process(proc, waiter.pid, start="waiter")
        child = waiter.pid + 1
        write_process(proc, child, parent=waiter.pid)
        _ = (proc / str(child) / "cmdline").write_text(
            "\0".join(("python3", "queue_place.py", "admit", "--pid", str(waiter.pid), "--",
                        "cargo", "nextest", "run", "-p", "hana")) + "\0")
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            waiting, = memory_feed.reading()["waiters"]
        self.assertEqual(waiting.get("call"), "cargo nextest run -p hana")
        self.assertNotIn("verify", waiting)

    def test_queued_tooltips_use_the_verify_route_or_the_direct_command_reason(self) -> None:
        page = self.macroute_page()
        self.assertEqual([row.get("mac_text") for row in page["waiters"]], [
            "Mac: busy with nextest hana_catalyst",
            "",
            ""])
        self.assertEqual([row.get("runs_on") for row in page["waiters"]],
                         ["natedev or mac", "natedev",
                          "natedev"])

        hold = "build hold by fixture owner until released — fixture hold"
        disk = "the target needs more disk space"
        cases: tuple[tuple[Literal["claim", "hold", "outage", "free", "staging hold", "two holds"],
                           bool, bool, str, str, str, bool], ...] = (
            ("claim", True, False, "", "Mac: busy with nextest hana_catalyst", "busy with nextest hana_catalyst", False),
            ("claim", False, False, "", "Mac: busy with nextest hana_catalyst", "—", False),
            ("hold", False, False, "", "Mac: blocked by fixture owner until released", hold, False),
            ("hold", False, True, "", "", hold, False),
            ("hold", False, False, "blocked", "", hold, False),
            ("staging hold", False, False, "blocked", "", "blocked", False),
            ("two holds", False, False, "blocked", "", hold, False),
            ("hold", False, False, "disk", "", disk, False),
            ("hold", False, False, "disk", "", disk, True),
            ("hold", False, True, "", "", "memory", True),
            ("free", False, False, "blocked", "", "blocked", False),
            ("outage", False, False, "blocked", "", "blocked", False),
            ("outage", False, False, "", "Mac: unreachable, fixture outage", "unreachable, fixture outage", False),
        )
        for mac_state, claim_matches, mac_only, placement_reason, mac_note, mac_reason, hold_owner in cases:
            with self.subTest(mac_state=mac_state, claim_matches=claim_matches, mac_only=mac_only,
                              placement_reason=placement_reason, hold_owner=hold_owner):
                rows = self.macroute_page(mac_state=mac_state, claim_matches=claim_matches, mac_only=mac_only,
                                          placement_reason=placement_reason, hold_owner=hold_owner)["waiters"]
                self.assertEqual([row.get("mac_text") for row in rows], [mac_note, "", ""])
                route = "mac" if mac_only else "natedev or mac"
                self.assertEqual([row.get("runs_on") for row in rows], [route, "natedev", "natedev"])
                waits = [] if mac_only else [memory_feed.MachineWait(machine="natedev", place=1, reason="memory")]
                self.assertEqual(rows[0]["machine_waits"], [*waits,
                    memory_feed.MachineWait(machine="mac", place=1, reason=mac_reason)])

        staging_hold = "build hold by staging owner until released — fixture hold"
        pinned_cases: tuple[tuple[Literal["hold", "two holds", "staging only", "staging second"],
                                  bool, str, str, str], ...] = (
            ("two holds", False, "mac-staging", "", staging_hold),
            ("staging only", False, "mac-staging", "", staging_hold),
            ("staging second", False, "mac-staging", "", staging_hold),
            ("staging second", True, "mac-staging", "", "memory"),
            ("hold", True, "", "fixture", "memory"),
        )
        for mac_state, hold_owner, pinned_target, linux_only_package, reason in pinned_cases:
            with self.subTest(mac_state=mac_state, pinned_target=pinned_target, hold_owner=hold_owner,
                              linux_only_package=linux_only_package):
                row, *_ = self.macroute_page(mac_state=mac_state, pinned_target=pinned_target, hold_owner=hold_owner,
                                            linux_only_package=linux_only_package)["waiters"]
                target = pinned_target or "natedev"
                self.assertEqual(row.get("targets"), [target])
                self.assertEqual(row["machine_waits"], [memory_feed.MachineWait(machine=target, place=1,
                    reason=reason)])
                self.assertEqual(row.get("because"), "" if hold_owner else staging_hold)
                if hold_owner:
                    if linux_only_package:
                        self.assertEqual(row.get("mac_text"), "Mac: no, fixture is Linux only")
                    else:
                        self.assertEqual(row.get("mac_text"), "")
                    self.assertNotIn("mac_state", row)
                    self.assertNotIn("because_parts", row)

    def test_queued_tooltips_reuse_mac_repository_scopes_across_readings(self) -> None:
        folders = tuple(self.root / name for name in ("first", "second", "third", "new"))
        for folder in folders:
            (folder / ".git").mkdir(parents=True)
            _ = (folder / ".git/config").write_text("[core]\n")
        changed = folders[0] / ".git/config"
        for label, active, edit_config in (
            ("first read", folders[:3], False),
            ("same folders", folders[:3], False),
            ("new folder", folders[1:], False),
            ("new config", folders[:3], True),
        ):
            with (self.subTest(label=label),
                  mock.patch.object(target_availability, "working_claims", wraps=target_availability.working_claims) as live):
                if edit_config:
                    _ = changed.write_text("[remote \"origin\"]\nurl = /other\n")
                lookups: list[str] = []
                rows = self.macroute_page(folders=active, recorded_scope=True, scope_lookups=lookups)["waiters"]
                self.assertEqual([row["machine_waits"][-1]["reason"] for row in rows],
                                 ["busy with nextest hana_catalyst"] * 3)
                self.assertEqual(lookups, [])
                self.assertEqual(live.call_count, len(active))
        updated = self.macroute_page(folders=folders[:1], recorded_scope=True, claim_matches=False)["waiters"]
        self.assertEqual(updated[0]["machine_waits"][-1]["reason"], "—")

    def test_legacy_mac_waits_read_the_current_scope_on_each_feed_read(self) -> None:
        folder = self.root / "legacy"
        for matches, expected in ((True, "busy with nextest hana_catalyst"), (False, "—")):
            with self.subTest(matches=matches):
                lookups: list[str] = []
                row, = self.macroute_page(folders=(folder,), claim_matches=matches, scope_lookups=lookups)["waiters"]
                self.assertEqual(row["machine_waits"][-1]["reason"], expected)
                self.assertEqual(lookups, [str(folder)])
        mac = snapshot(MAC, targets.Free())
        routes = target_availability.MacRoutes((mac,), {}, UTC)
        with mock.patch.object(target_availability, "working_claims", return_value=()) as live:
            self.assertEqual(memory_feed.mac_wait_reason(routes, str(folder), ()), "")
            live.assert_called_once_with(mac)

    def test_head_room_rows_are_inside_the_queue_cap_and_add_up(self) -> None:
        gib = admission_records.GIB
        self.ram_fixture()
        tools = memory_feed.BuildToolRam(rust_analyzer=gib, sccache=0, other=0)
        room = admission_records.MemoryRoom(28 * gib, 3 * gib, 2 * gib, 8 * gib, 7 * gib, (),
                                            ci_use=3 * gib, agent_swap_demand=10 * gib)
        ram = memory_feed.ram_blocks(room, tools, 100.0, 1)
        for ahead in (0, 2):
            with self.subTest(ahead=ahead):
                check = admission_records.RoomCheck(16 * gib, (7 - ahead) * gib, False, basis=admission_records.DoesNotFit())
                shown = memory_feed.head_room(check, room, ram)
                rows = [(row["label"], row["gib"]) for row in shown["rows"]]
                self.assertEqual(rows, [("Queue cap", 21.0), ("− Builds", 6.0), ("− Build reserved", 8.0),
                                        *([("− Earlier waiters", float(ahead))] if ahead else []), ("= Head room" if ahead else "= Free", 7.0 - ahead)])
                self.assertEqual(max(0, rows[0][1] - sum(amount for _, amount in rows[1:-1])), rows[-1][1])
                self.assertEqual(rows[0][1], memory_feed.gib(ram["cap_bytes"]))
                self.assertEqual(shown["unavailable"], "")
                self.assertNotIn("note", shown)
        for available, build in ((16, 3), (8, 0), (2, 0)):
            with self.subTest(available=available):
                short = replace(room, available=available * gib, signed_room=(available - 21) * gib)
                check = admission_records.RoomCheck(16 * gib, short.signed_room, False,
                                                   basis=admission_records.DoesNotFit())
                blocks = memory_feed.ram_blocks(short, tools, 100.0, 1)
                shown = memory_feed.head_room(check, short, blocks)
                self.assertEqual([(row["label"], row["gib"]) for row in shown["rows"]],
                                 [("Queue cap", float(6 + build)), ("− Builds", 6.0), ("− Build reserved", float(build)),
                                  ("= Free", 0.0)])
                self.assertEqual(shown["rows"][0]["gib"] - sum(row["gib"] for row in shown["rows"][1:-1]),
                                 shown["rows"][-1]["gib"])
                self.assertEqual(shown["rows"][2]["gib"], memory_feed.gib(blocks["build_covered_bytes"]))
                self.assertNotIn("note", shown)
        swap_short = replace(room, available=4 * gib, agent_swap_demand=6 * gib, signed_room=-11 * gib)
        check = admission_records.RoomCheck(16 * gib, -11 * gib, False, basis=admission_records.DoesNotFit())
        swap_ram = memory_feed.ram_blocks(swap_short, tools, 100.0, 1)
        self.assertEqual(swap_ram["swap_covered_bytes"], gib)
        self.assertEqual(swap_ram["swap_target_bytes"], 6 * gib)
        shown = memory_feed.head_room(check, swap_short, swap_ram)
        self.assertEqual([(row["label"], row["gib"]) for row in shown["rows"]],
                         [("Queue cap", 6.0), ("− Builds", 6.0), ("− Build reserved", 0.0), ("= Free", 0.0)])
        self.assertNotIn("note", shown)
        no_swap = replace(room, agent_swap_demand=0, signed_room=17 * gib)
        check = admission_records.RoomCheck(16 * gib, 17 * gib, False, basis=admission_records.DoesNotFit())
        no_swap_ram = memory_feed.ram_blocks(no_swap, tools, 100.0, 1)
        self.assertEqual(no_swap_ram["swap_target_bytes"], 0)
        self.assertEqual(no_swap_ram["swap_covered_bytes"], 0)
        shown = memory_feed.head_room(check, no_swap, no_swap_ram)
        self.assertEqual([(row["label"], row["gib"]) for row in shown["rows"]],
                         [("Queue cap", 31.0), ("− Builds", 6.0), ("− Build reserved", 8.0), ("= Free", 17.0)])
        self.assertNotIn("note", shown)
        run = admission_records.RunMemory("organon", gib, admission_records.RunUseUnavailable("no cgroup"))
        unavailable = memory_feed.head_room(check, replace(room, runs=(admission_records.RunKeepAside(run, gib),)), ram)
        self.assertEqual((unavailable["unavailable"], unavailable["rows"]),
                         ("memory use is unavailable for organon: no cgroup", []))
        unread = memory_feed.head_room(check, admission_records.ReadingUnavailable("meminfo is missing"), ram)
        self.assertEqual((unread["unavailable"], unread["rows"]), ("meminfo is missing", []))

    def test_only_a_head_that_memory_holds_shows_its_room_rows(self) -> None:
        gib = admission_records.GIB
        reading = with_wait_reason(reservation_reading(), admission_records.NeedsMemory())
        room = admission_records.RoomCheck(20 * gib, 15 * gib, False, basis=admission_records.DoesNotFit())
        expected_rows = [[("Queue cap", 28.0), ("− Builds", 1.0),
                          ("− Build reserved", 9.0), ("− Earlier waiters", 3.0), ("= Head room", 15.0)]]
        states: tuple[tuple[Literal["admit", "hold"], admission_records.HeadCause], ...] = (
            ("admit", admission_records.NeedsMemory()), ("hold", admission_records.NeedsMemory()),
            ("hold", admission_records.StartSpacingWait(110)), ("hold", admission_records.GpuSlotWait(1, 1)))
        for state, cause in states:
            with self.subTest(state=state):
                head = admission_records.HeadExplanation(reading.view.waiting[0], admission_records.NeedSourceNotRecorded(),
                    admission_records.AdmissionDecision(state, 0, 0, 0, 0), room,
                    admission_records.FreeCheck(30 * gib, 20 * gib, 0, 0, 0, True), False,
                    cause=cause)
                current = replace(reading, explanation=replace(reading.explanation, head=head))
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(current)):
                    page = memory_feed.reading()
                shown = [[(row["label"], row["gib"]) for row in waiter["head_room"]["rows"]]
                         for waiter in page["waiters"] if "head_room" in waiter]
                self.assertEqual(shown, expected_rows if state == "hold" else [])
                self.assertNotIn("admission_check", page)
                first = page["waiters"][0]
                self.assertEqual((first.get("place"), first.get("why")),
                                 (1, "memory"))
                self.assertEqual([row.get("first_in_line", False) for row in page["waiters"]],
                                 [index == 0 for index in range(len(page["waiters"]))])
        # The step the queue admits next shows its room, even when another step is ahead of it in the list.
        last = reading.view.waiting[-1]
        head = admission_records.HeadExplanation(last, admission_records.NeedSourceNotRecorded(),
            admission_records.AdmissionDecision("hold", 0, 0, 0, 0), room,
            admission_records.FreeCheck(30 * gib, 20 * gib, 0, 0, 0, True), False, cause=admission_records.NeedsMemory())
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(replace(reading, explanation=replace(reading.explanation, head=head)))):
            page = memory_feed.reading()
        last_pid = last.run.pid if isinstance(last.run, LiveBuildRun) else last.pid
        self.assertEqual([row.get("first_in_line", False) for row in page["waiters"]],
                         [row["pid"] == last_pid for row in page["waiters"]])

    def test_gpu_floor_wait_stays_visible_without_a_place_or_a_head(self) -> None:
        gib = admission_records.GIB
        inputs = replace(reservation_reading().explanation.decided_from,
                         host=admission_records.HostMemory(2 * gib, 60 * gib))
        floor: admission_records.Waiter = {"pid": 200, "start_time": "200", "need": 9 * gib, "since": 100,
            "step": "build", "folder": "/fixture/hana", "gpu_claim": "hana-gpu"}
        ordinary: admission_records.Waiter = {"pid": 201, "start_time": "201", "need": 9 * gib, "since": 101,
            "step": "nextest", "folder": "/fixture/demo", "unit": "compiler"}
        follower: admission_records.Waiter = {**ordinary, "pid": 202, "start_time": "202", "since": 102}
        policy = replace(admission_policy_fixture(), safety_bytes=3 * gib)
        for rows in ([floor], [floor, ordinary, follower]):
            ordered = [(self.root / str(row["pid"]), row) for row in rows]
            reading = gate.queue_read_from(replace(inputs, ordered=ordered), policy)
            publish_fixture_view(self.root / "buildlog" / "admission", reading, ADMISSION_NOW)
            page = memory_feed.reading()
            waiters = page["waiters"]
            with self.subTest(rows=len(rows), check="place"):
                self.assertEqual([row.get("place") for row in waiters], list(range(len(rows))))
            with self.subTest(rows=len(rows), check="head"):
                self.assertEqual([row["pid"] for row in waiters if row.get("first_in_line")],
                                 [ordinary["pid"]] if len(rows) > 1 else [])
                self.assertNotIn("head_room", waiters[0])
            with self.subTest(rows=len(rows), check="reason"):
                self.assertEqual(waiters[0]["reason"], "memory safety floor (3.0 GiB)")
                local_waits = [wait for wait in waiters[0]["machine_waits"] if wait["machine"] == "natedev"]
                self.assertEqual(codec.snapshot_value(local_waits),
                                 [{"machine": "natedev", "place": {"kind": "OutsideMemoryLine"},
                                   "reason": "memory safety floor (3.0 GiB)"}])
                if len(rows) > 1:
                    self.assertIn(memory_feed.MachineWait(machine="natedev", place=1, reason="memory"),
                                  waiters[1]["machine_waits"])
                    self.assertEqual(waiters[2]["reason"], "behind compiler: nextest, which waits for memory on natedev")
                    self.assertEqual([row["pid"] for row in waiters if row.get("show_reason")],
                                     [ordinary["pid"], follower["pid"]])

    def test_fits_follows_the_walk_room_check(self) -> None:
        # List 1027: the room a held remote start keeps makes the walk refuse a step that the free memory alone fits.
        reading = with_wait_reason(reservation_reading(), admission_records.NeedsMemory())
        captured = reading.explanation.room
        assert isinstance(captured, admission_records.MemoryRoom)
        waiter = reading.view.waiting[0]
        self.assertLessEqual(waiter.need, captured.signed_room)
        for passes in (False, True):
            with self.subTest(passes=passes):
                basis = admission_records.Fits() if passes else admission_records.DoesNotFit()
                check = admission_records.RoomCheck(waiter.need, waiter.need if passes else waiter.need - 1, passes, basis=basis)
                head = admission_records.HeadExplanation(waiter, admission_records.NeedSourceNotRecorded(),
                    admission_records.AdmissionDecision("hold", 0, 0, 0, 0), check,
                    admission_records.FreeCheck(captured.available, waiter.need, 0, 0, 0, True), False,
                    cause=admission_records.NeedsMemory())
                current = replace(reading, explanation=replace(reading.explanation, head=head))
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(current)):
                    first = memory_feed.reading()["waiters"][0]
                self.assertIs(first.get("fits"), passes)

    def test_builds_page_shows_the_repository_run_limit(self) -> None:
        wait = admission_records.RunLimitWait(2, 2, "claude_commands", "natedev")
        reading = with_wait_reason(reservation_reading(), wait)
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            page = memory_feed.reading()
        row = cast(memory_feed.MemoryWaitRow, page["waiters"][0])
        self.assertEqual(row["why"], "2 of 2 claude_commands runs on natedev")

    def test_aws_full_is_named_when_a_gate_waits_and_starts_on_natedev(self) -> None:
        line, table, event = self.aws_state_during_local_gate("full")
        detail = "AWS claude_commands: 8 of 8"
        self.assertIn(f"; {detail};", line)
        self.assertIn(detail, table)
        self.assertEqual(event["aws_gate_state"], detail)

    def test_aws_off_is_named_when_a_gate_waits_on_natedev(self) -> None:
        line, table, event = self.aws_state_during_local_gate("off")
        detail = "AWS: off"
        self.assertIn(f"; {detail};", line)
        # nate, 12-16 (L2918): the page shows AWS as its icon, not its name in words.
        self.assertIn("[aws] off", icons_as_names(table))
        self.assertEqual(event["aws_gate_state"], detail)

    def test_only_a_gate_that_allows_aws_reports_its_full_limit(self) -> None:
        local_line, local_table, local_event = self.aws_state_during_local_gate("local")
        aws_line, aws_table, aws_event = self.aws_state_during_local_gate("full")
        detail = "AWS claude_commands: 8 of 8"
        self.assertNotIn("AWS", local_line)
        self.assertNotIn(detail, local_table)
        self.assertNotIn("aws_gate_state", local_event)
        self.assertIn(detail, aws_line)
        self.assertIn(detail, aws_table)
        self.assertEqual(aws_event["aws_gate_state"], detail)

    def test_mac_idle_alert_reaches_the_feed_and_clears_with_the_watch_state(self) -> None:
        _ = write_config_fixture(self.root / "mac_test.conf", "stale_seconds=300\n")
        _ = write_idle_config(self.root)
        reading = captured_reading()
        now = reading.explanation.now
        words = fixture_hold_words()
        blocked = ("MAC BLOCKED by research since 07:23 (P15 F11 L0 run): 7 steps wait for the Mac, "
                   + "idle 10 min; /build:mac unblock clears it.")
        cases = (
            ("idle", 0, words, blocked + " | " + hold_words.words_line(words)),
            ("idle", 0, UNRECORDED_WORDS, blocked),
            ("busy", 0, UNRECORDED_WORDS, ""),
            ("unreachable", 0, UNRECORDED_WORDS, "MAC UNREACHABLE until 07:38: 7 steps wait for the Mac."),
            ("unreadable", 0, UNRECORDED_WORDS, "MAC IDLE WATCH: Mac state unreadable: P15 F11 L0 run."),
            ("idle", 301, UNRECORDED_WORDS, "MAC IDLE WATCH: no reading since 07:28; check buildlog-sample.timer."),
            ("absent", 0, UNRECORDED_WORDS, ""),
        )
        for state, written_age, recorded, expected in cases:
            with self.subTest(state=state, written_age=written_age, words=recorded):
                path = write_idle_alert(self.root / "mac-idle", now, written_age=written_age, words=recorded)
                if state == "absent":
                    path.unlink()
                else:
                    saved = cast(dict[str, object], json.loads(path.read_text()))
                    saved.update(state=state, until=now + 300)
                    _ = path.write_text(json.dumps(saved))
                live = write_live_mac_state(self.root / "mac-state", block=state == "idle", words=recorded,
                                            unreachable_until=now + 300 if state == "unreachable" else 0)
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)), \
                     mock.patch.object(time, "time", return_value=now), \
                     mock.patch.dict(os.environ, {"MAC_TEST_STATE_DIR": str(live)}):
                    page = memory_feed.reading()
                payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                self.assertEqual(payload["mac_idle_alert"], expected)

    def test_mac_block_shows_its_card_and_waiter_line_and_omits_the_duplicate_alert(self) -> None:
        from scripts.build_targets import build_targets, targets
        from scripts.build_targets.target_config import LocalTarget, SshTarget
        from scripts.mac_test import eligibility

        _ = write_idle_config(self.root)
        reading = queued_reading(captured_reading(), ())
        reading = replace(reading, view=replace(reading.view, waiting=tuple(
            replace(row, route=target_config.ANY_ELIGIBLE_TARGET) for row in reading.view.waiting)))
        now = reading.explanation.now
        since = datetime.fromtimestamp(now - 600, UTC)
        words = fixture_hold_words()
        block = targets.Held("research", "P15 F11 L0 run", since, targets.UntilReleased(),
                             targets.HolderSession("mac-owner"), words=words)
        snapshots = (
            targets.TargetSnapshot(SshTarget("mac", "macos", self.root / "mac.conf"), (block,), (), eligibility.NO_BACKOFF),
            targets.TargetSnapshot(LocalTarget("natedev", "linux"), (targets.Free(),), (), eligibility.NO_BACKOFF))
        labels = {"mac-owner": unit_labels.UnitLabels("director", "hana", "research")}
        background = limits_view.Background(frozenset({"https://example.invalid/team/hana"}),
                                            limits_view.Metric("money", None, None, "USD"))
        mac = limits_view.MacReading(limits={"hana": 1}, claims_readable=True)
        for admission_error, expected in (("", ""), ("fixture down", "MAC IDLE WATCH: admission query failed: fixture down.")):
            with self.subTest(admission_error=admission_error):
                path = write_idle_alert(self.root / "mac-idle", now)
                saved = cast(dict[str, object], json.loads(path.read_text()))
                saved.update(admission_error=admission_error)
                _ = path.write_text(json.dumps(saved))
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)), \
                     mock.patch.object(time, "time", return_value=now), \
                     mock.patch.object(target_availability, "read_snapshots", return_value=snapshots), \
                     mock.patch.object(unit_labels, "unit_labels_for", return_value=labels), \
                     mock.patch.object(build_targets, "step_policy", return_value=eligibility.KnownRepository("hana")):
                    page = memory_feed.reading(limit_source=lambda _: background, mac_source=lambda _: mac)
                self.assertEqual(page["mac_idle_alert"], expected)
                limits = page.get("build_limits")
                assert limits is not None
                self.assertEqual(limits.mac.state, "Held")
                self.assertEqual([(row.name, row.mac.used, row.mac.limit) for row in limits.repositories],
                                 [("hana", 0, 1)])
                reason = "P15 F11 L0 run | " + hold_words.words_line(words)
                self.assertEqual(page["targets"], [{"target": "mac", "state": "Blocked", "reason": reason,
                    "holder": "research", "unit": "research", "showrunner": "hana", "since": "since " + since.strftime("%H:%M UTC"),
                    "until": "until released"}])
                self.assertEqual({waiter.get("runs_on") for waiter in page["waiters"]}, {"natedev or mac"})
                self.assertEqual({tuple(waiter.get("targets", ())) for waiter in page["waiters"]}, {("natedev", "mac")})

    def test_build_limits_matches_the_page_cap_including_a_shortfall(self) -> None:
        gib = admission_records.GIB
        start = datetime.now(UTC) - timedelta(seconds=1)
        end = start + timedelta(minutes=1)
        policy = replace(admission_policy_fixture(), agent_swap_share_percent=100,
                         build_reserve_share_percent=100)
        running = admission_records.RunningStep("build", "build", "check", "/fixture", 7 * gib,
            admission_records.MeasuredMemory(5 * gib, anonymous=admission_records.AnonymousRunUse(5 * gib)),
            pid=100)
        ci = ci_step(gib, RunningServiceJob(start.timestamp()))
        builds = self.root / "user/builds.slice"
        write_scope(builds, current=9 * gib, anonymous=9 * gib)
        background = limits_view.Background(frozenset(), limits_view.Metric("money", None, None, "USD"))
        directory = store.root() / "admission"
        directory.mkdir(parents=True)
        for available, expected_cap in ((8, 14.0), (2, 10.0)):
            host = admission_records.HostMemory(available * gib, 64 * gib, 8 * gib, 7 * gib,
                                                swap_in_window_bytes=gib)
            inputs = admission_records.QueueInputs([], (running, ci), (fixture_reservation(100, 7 * gib),),
                host, admission_records.NO_PRESSURE_HOLD, admission_records.ReadyToStart(), start.timestamp())
            reading = gate.queue_read_from(inputs, policy)
            queue_snapshot.write_view_snapshot(directory, start.timestamp(), end.timestamp(),
                                               wire.encode_reply(wire.ViewReply(reading)).encode())
            page = memory_feed.reading(limit_source=lambda _: background)
            limits = page.get("build_limits")
            assert limits is not None
            metric = next(metric for metric in limits.natedev.shared if metric.label == "memory")
            self.assertEqual(page["ram"]["cap_bytes"], int(expected_cap * gib))
            self.assertEqual(page["cap"], expected_cap)
            with self.subTest(available=available, text="Build limits"):
                self.assertEqual(metric.limit, page["cap"])
                self.assertEqual(metric.used, 6.0)

    def test_memory_report_keeps_the_full_reserves_from_the_saved_pass(self) -> None:
        gib = admission_records.GIB
        start = datetime.now(UTC) - timedelta(seconds=1)
        end = start + timedelta(minutes=1)
        policy = replace(admission_policy_fixture(), agent_swap_share_percent=100,
                         build_reserve_share_percent=100)
        run = admission_records.RunningStep("build", "build", "check", "/fixture", 7 * gib,
            admission_records.MeasuredMemory(5 * gib, anonymous=admission_records.AnonymousRunUse(5 * gib)),
            pid=100)
        ci = ci_step(gib, RunningServiceJob(start.timestamp()))
        directory = store.root() / "admission"
        directory.mkdir(parents=True)
        connection = self.enterContext(closing(sqlite3.connect(":memory:")))
        index.create_schema(connection)
        for available, cap, safety, swap, room, shortfall in (
            (8, 10, 3, 1, 2, ""), (2, 6, 2, 0, 0, "; shortfall 4.0 GiB")
        ):
            with self.subTest(available=available):
                host = admission_records.HostMemory(available * gib, 64 * gib, 8 * gib, 7 * gib,
                                                    swap_in_window_bytes=gib)
                inputs = admission_records.QueueInputs([], (run, ci), (fixture_reservation(100, 7 * gib),),
                    host, admission_records.NO_PRESSURE_HOLD, admission_records.ReadyToStart(), start.timestamp())
                queue_snapshot.write_queue_snapshot(directory, inputs, policy)
                with (mock.patch.object(memory, "earlyoom_kills", return_value=[]),
                      mock.patch.object(memory, "kernel_oom_kills", return_value=[]),
                      mock.patch.object(queue_snapshot, "read_view_snapshot", side_effect=AssertionError)):
                    report = memory.window_report(connection, start, end)
                self.assertEqual(report.splitlines()[1],
                    f"Cap {cap:.1f} GiB; anonymous use 5.0 GiB + CI use 1.0 GiB + free {available:.1f} GiB"
                    + f" − safety {safety:.1f} GiB − {swap:.1f} GiB swap coming back; kept aside 2.0 GiB"
                    + f"; room {room:.1f} GiB{shortfall}")

    def test_build_limits_feed_maps_cells_to_existing_settings(self) -> None:
        page = self.lane_limits_page()
        limits = page.get("build_limits")
        assert limits is not None
        self.assertEqual({machine: {name: (setting.key, setting.value, setting.minimum, setting.maximum)
                                    for name, setting in rows.items()}
                          for machine, rows in limits.lane_settings.items()}, {
            "natedev": {"claude_commands": ("lanes.natedev.claude_commands", "1", "0", None),
                        "cargo-liner": ("lanes.natedev.cargo-liner", "0", "0", None),
                        "bevy_brp": ("lanes.natedev.bevy_brp", "99", "0", None),
                        "hana": ("lanes.natedev.hana", "1", "0", None),
                        "hana GPU tests": ("lanes.natedev.hana.gpu_tests", "3", "0", None)},
            "mac": {},
            "mac_linux": {},
            "aws": {"claude_commands": ("lanes.claude-aws.claude_commands", "8", "0", None),
                    "hana GPU tests": ("lanes.hana-gpu.hana.gpu_tests", "4", "0", None)},
        })
        self.assertIsNotNone(limits.aws_hana_gpu)
        self.assertEqual(limits.shared_aws_gate_repositories, {"claude_commands", "cargo-liner"})
        self.assertEqual([row.name for row in limits.repositories],
                         ["claude_commands", "hana", "bevy_brp", "cargo-liner", "nateroids", "obsidian_knife"])

    def test_aws_gpu_run_stays_out_of_the_hana_aws_cell(self) -> None:
        page = self.lane_limits_page(aws_gpu_running=True)
        limits = page.get("build_limits")
        assert limits is not None and limits.aws_hana_gpu is not None
        self.assertEqual(sum(row.get("assignment_target") == "hana-gpu" for row in page["walk"]), 2)
        cell = next(row.aws for row in limits.repositories if row.name == "hana")
        self.assertEqual(limits.aws_hana_gpu.used, 1)
        self.assertEqual((cell.used, cell.limit), (None, 0))

    def test_build_limits_cache_reuses_the_map_until_its_file_changes(self) -> None:
        path = conf.path(limits_view.LANE_SETTINGS_DOCUMENT)
        if path.exists():
            self.addCleanup(path.write_bytes, path.read_bytes())
        else:
            self.addCleanup(path.unlink, missing_ok=True)
        _ = write_config_fixture(path, "enabled.natedev=off\nlanes.natedev.hana.gpu_tests=4\n")
        with (mock.patch.object(limits_view, "lane_table_settings", wraps=limits_view.lane_table_settings) as make_map,
              mock.patch.object(conf, "read", wraps=conf.read) as read):
            first = memory_feed.read_lane_table_settings()
            self.assertIs(memory_feed.read_lane_table_settings(), first)
            self.assertEqual(first.switches["natedev"].value, "off")
            self.assertEqual(first.quotas["natedev"][limits_view.HANA_GPU_TESTS], "4")
            make_map.assert_called_once()
            read.assert_called_once()
            _ = write_config_fixture(path, "enabled.natedev=on\nlanes.natedev.hana.gpu_tests=3\n")
            second = memory_feed.read_lane_table_settings()
            self.assertEqual(second.switches["natedev"].value, "on")
            self.assertEqual(second.edits["natedev"][limits_view.HANA_GPU_TESTS].value, "3")
            self.assertEqual(make_map.call_count, 2)
            path.unlink()
            self.assertEqual(memory_feed.read_lane_table_settings(), limits_view.LaneTableSettings())

    def test_build_limits_disables_an_invalid_live_value(self) -> None:
        limits = self.lane_limits_page(gpu_slots="-1").get("build_limits")
        assert limits is not None
        self.assertNotIn(limits_view.HANA_GPU_TESTS, limits.lane_settings["natedev"])
        hana = next(row for row in limits.repositories if row.name == "hana")
        assert hana.natedev.gpu is not None
        self.assertEqual(hana.natedev.gpu.limit, 4)

    def test_feed_carries_saved_machine_facts_into_build_limits(self) -> None:
        reading = queued_reading(captured_reading(), ())
        now = reading.explanation.now
        background = limits_view.Background(frozenset(), limits_view.Metric("money", None, None, "USD"))
        saved: machine_facts.SavedFacts = {"version": machine_facts.VERSION, "written": now, "machines": {
            "natedev": machine_facts.facts("read", load=8.04, cpus=32),
            "mac": machine_facts.facts("read", link_ms=3.2, load=1.5, cpus=12, battery={"percent": 85, "mains": True}),
            "aws": machine_facts.facts("no_box")}}

        def limits() -> limits_view.BuildLimits:
            with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)), \
                 mock.patch.object(time, "time", return_value=now):
                page = memory_feed.reading(limit_source=lambda _: background, mac_source=lambda _: None)
            shown = page.get("build_limits")
            assert shown is not None
            return shown

        self.assertEqual(limits().mac.facts, "facts not sampled")
        _ = (self.root / "machine-facts.json").write_text(json.dumps(saved))
        shown = limits()
        self.assertEqual(shown.words["mac"], "mac")
        self.assertEqual((shown.natedev.facts, shown.mac.facts, shown.aws.facts),
                         ("load 8.0/32", "link 3 ms · load 1.5/12", "no box running"))
        self.assertEqual(shown.mac.battery, {"percent": 85, "mains": True})

    def test_cloud_rows_show_stage_and_location(self) -> None:
        reading = cloud_reading(reservation_reading())
        first = reading.cloud[0]
        assert isinstance(first.progress, cloud_progress.CloudProgress)
        for stage, region, zone, location in (
            ("tools ready", "", "", ""),
            ("tests start", "eu-south-2", "eu-south-2a", "eu-south-2, zone a"),
            ("launch", "", "", ""),
            ("uploading", "eu-south-2", "eu-south-2b", "eu-south-2, zone b"),
            ("recording", "eu-south-2", "us-east-1b", "eu-south-2, zone us-east-1b"),
            ("", "", "eu-south-2a", "zone eu-south-2a"),
            ("", "eu-south-2", "", "eu-south-2"),
            ("", "", "", ""),
        ):
            with self.subTest(stage=stage, region=region, zone=zone):
                state = "uploading" if stage == "uploading" else "setup" if stage == "launch" else "running"
                current = replace(first, progress=replace(first.progress, state=state, stage=stage,
                                                          region=region, zone=zone))
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(
                        replace(reading, cloud=(current, *reading.cloud[1:])))),
                      mock.patch.object(queue_view, "cloud_push_interval", return_value=queue_view.CloudPushInterval(5))):
                    page = memory_feed.reading()
                payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                rows = cast(list[dict[str, object]], payload["walk"])
                remote, = [row for row in rows if row.get("kind") == "cloud"]
                self.assertEqual(remote["stage"], stage or "testing")
                self.assertEqual(remote["location"], location)
                status = " · ".join(part for part in (state if state != "running" else "", stage, location,
                                                    "7 of 12 modules", "1 failed module") if part)
                self.assertEqual(remote["status"], status)
                self.assertEqual(remote["chart_status"], "1 failed module")
                self.assertEqual(remote.get("run_folder"), {"kind": "RunFolderNotReported"})
                self.assertTrue(all("run_folder" not in row for row in page["waiters"]))

    def test_cloud_rows_of_a_run_outside_the_daily_limit_carry_its_words(self) -> None:
        words = "run the ten box trials"
        gate = ("python3", "/repo/scripts/copies/copies.py", "run", "--repo=/repo", "--",
                "python3", "/repo/scripts/production/gate.py", "--affected")
        for argv, expected in (((*gate, OUTSIDE_DAILY_LIMIT_FLAG, words), words),
                               ((*gate, f"{OUTSIDE_DAILY_LIMIT_FLAG}={words}"), words), (gate, None)):
            with self.subTest(argv=argv):
                page = self.gate_job_page("gate", argv)
                rows = [*(row for row in page["walk"] if row.get("kind") == "cloud"),
                        *(row for row in page["waiters"] if row.get("kind") == "cloud")]
                self.assertEqual([row.get("outside_daily_limit") for row in rows], [expected, expected])

    def test_unreadable_gate_rows_strip_the_showrunner_prefix_on_local_and_cloud_rows(self) -> None:
        merge_staff = unit_labels.make_labels("sdlc-merge-gate", unit_labels.UnderShowrunner("sdlc", "sdlc", ""),
                                             unit_labels.DirectsUnit("sdlc-merge-gate"))
        page = self.gate_job_page("gate", (), owner=merge_staff)
        rows = [*(row for row in page["walk"] if row.get("queued") or row.get("kind") == "cloud"),
                *(row for row in page["waiters"] if row.get("kind") in (None, "cloud"))]
        self.assertEqual(len(rows), 4)
        for row in rows:
            with self.subTest(pid=row["pid"]):
                self.assertEqual(row["name"], "merge-gate")
                self.assertEqual(staff_names.parts_text(row.get("name_parts", [])), "merge-gate")

    def test_gate_modes_and_jobs_show_approved_names_on_local_and_cloud_rows(self) -> None:
        approved = {"integrate", "test all", "test named", "test affected", "test nightly", "fast track",
                    "promote", "CI", "toolchain trial"}
        modes = {mode.value for mode in SuiteMode}
        self.assertEqual(modes, memory_feed.GATE_STEPS)
        for mode in sorted(modes):
            cases = (("--affected",), ("--affected", "--full"), ("--affected", "--module", "test_sample")) if mode == SuiteMode.TARGETED.value else (
                ("--unit", "devtools", "--merge-branch", "sdlc"),
                ("--tests-only", "--full"), ("--tests-only", "--module", "test_sample"),
                ("--types-only", "--merge-branch", "sdlc"), ("--promote-only",))
            for arguments in (*cases, memory_feed.CommandUnreadable("missing cmdline"), admission_records.PidNotRecorded()):
                with self.subTest(mode=mode, arguments=arguments):
                    argv = ("python3", "gate.py", *arguments) if isinstance(arguments, tuple) else ()
                    page = self.gate_job_page(mode, argv,
                        running_pid=arguments if isinstance(arguments, admission_records.PidNotRecorded) else 700000)
                    job = command_job(argv)
                    names = read_step_names()
                    named = names.shown(job.step) if isinstance(job, StepJob) else ""
                    if argv:
                        self.assertIn(named, approved)
                    local_run, = [row for row in page["walk"] if row.get("queued")]
                    cloud_run, = [row for row in page["walk"] if row.get("kind") == "cloud"]
                    local_wait, = [row for row in page["waiters"] if not row.get("kind")]
                    cloud_wait, = [row for row in page["waiters"] if row.get("kind") == "cloud"]
                    for row in (local_run, cloud_run, local_wait, cloud_wait):
                        self.assertEqual(row["name"], "devtools: " + named if named else "devtools")
                        self.assertEqual(row["title"]["step"], named or "devtools")
                        self.assertEqual(staff_names.parts_text(row.get("name_parts", [])), row["name"])
                        about = names.about(job) if isinstance(job, StepJob) else "Runs a merge or test job"
                        self.assertEqual(row.get("about", ""), about)
                        self.assertEqual(row.get("changes", ""), names.changes(job) if isinstance(job, StepJob) else "")

        for step, flag in (("gate", "--tests-only"), ("test-affected", "--affected")):
            with self.subTest(step=step):
                copied = ("python3", "/repo/scripts/copies/copies.py", "run", "--repo=/repo", "--",
                          "python3", "/repo/scripts/production/gate.py", flag, "--full")
                page = self.gate_job_page(step, copied)
                local, = [row for row in page["walk"] if row.get("queued")]
                waiting, = [row for row in page["waiters"] if not row.get("kind")]
                for row in (local, waiting):
                    self.assertIn(row["title"]["step"], approved)
                    self.assertEqual(row["name"], "devtools: test all")
                    self.assertEqual(row.get("about"), "Runs every test module")

        page = self.gate_job_page("gate", (), job=StepJob("test-all"))
        local, = [row for row in page["walk"] if row.get("queued")]
        waiting, = [row for row in page["waiters"] if not row.get("kind")]
        for row in (local, waiting):
            self.assertEqual(row["name"], "devtools: test all")
            self.assertEqual(row.get("about"), "Runs every test module")

        base = captured_reading()
        inputs = base.explanation.decided_from
        policy = admission_policy_fixture()
        owner = staff.StaffRow(staff.StaffId("director"), "unit", "devtools", staff.StaffRoot(),
                               current_session=staff.StaffId("director-session"))
        for step, expected in (("test-all", "test all"), ("gate", "devtools")):
            with self.subTest(ended_step=step):
                run = LiveBuildRun(101, "101", inputs.now - 15)
                reservation = memory_tests.ProgressKeepAsideTests.reservation(step, need=admission_records.GIB)
                reservation.update(run_origin=admission_records.CallerRun(run), slot_staff=owner.id,
                                   session_name=owner.name)
                hold = gate.ended_step_slot(reservation, inputs.now, policy)
                assert isinstance(hold, admission_records.BetweenStepsSlot)
                reading = gate.queue_read_from(replace(inputs, slots=(hold,)), policy)
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                      mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner,)))):
                    held, = memory_feed.reading()["walk"]
                self.assertEqual(held["name"], expected)
                self.assertEqual(held["unit"], "devtools")

        from scripts.aws_target.aws_trial import PAIRED_TRIAL_JOB

        # Without a staff unit the stored caller name is the owner, and the title shows the whole name.
        for unit_known, name, title in ((True, "devtools: test named", "test named"),
                                        (False, "{caller}: test named", "{caller}: test named")):
            with self.subTest(paired_trial_unit_known=unit_known):
                trial = self.gate_job_page(PAIRED_TRIAL_JOB.step, (), unit_known=unit_known, job=PAIRED_TRIAL_JOB)
                for rows, caller in ((trial["walk"], "route-one"), (trial["waiters"], "route-two")):
                    row, = [row for row in rows if row.get("kind") == "cloud"]
                    self.assertEqual(row["title"]["step"], title.format(caller=caller))
                    self.assertEqual(row["name"], name.format(caller=caller))
                    self.assertEqual(row.get("about"), "Runs 1 named test modules")
                    self.assertEqual(row.get("changes"), "")

        integration = self.gate_job_page("gate", ("python3", "gate.py"), showrunner=True)
        for rows in (integration["walk"], integration["waiters"]):
            row, = [row for row in rows if row.get("kind") == "cloud"]
            self.assertEqual(row["name"], "sdlc: integrate")

    def test_pre_merge_test_rows_show_their_name_on_local_and_cloud_rows(self) -> None:
        job = StepJob("pre-merge-test")
        page = self.gate_job_page("gate", (), job=job)
        local_run, = [row for row in page["walk"] if row.get("queued")]
        cloud_run, = [row for row in page["walk"] if row.get("kind") == "cloud"]
        local_wait, = [row for row in page["waiters"] if not row.get("kind")]
        cloud_wait, = [row for row in page["waiters"] if row.get("kind") == "cloud"]
        for row in (local_run, cloud_run, local_wait, cloud_wait):
            self.assertEqual(row["name"], "devtools: pre-merge test")
            self.assertEqual(row["title"]["step"], "pre-merge test")
            self.assertEqual(row.get("about"), "Tests a change before the merge tool puts it on main")
            self.assertEqual(row.get("changes"), "")

        page = self.gate_job_page("gate", (), job=job, showrunner=True)
        for rows in (page["walk"], page["waiters"]):
            row, = [row for row in rows if row.get("kind") == "cloud"]
            self.assertEqual(row["name"], "sdlc: pre-merge test")

    def test_cloud_full_tests_use_the_test_all_name_and_description(self) -> None:
        page = self.gate_job_page("gate", ("python3", "scripts/production/gate.py", "--tests-only", "--full"))
        row, = [row for row in page["walk"] if row.get("kind") == "cloud"]
        self.assertEqual(row["name"], "devtools: test all")
        self.assertEqual(row.get("about"), "Runs every test module")
        self.assertEqual(row.get("changes"), "")
        self.assertEqual(row.get("call"), "gate.py --tests-only --full")

    def test_step_owners_name_every_machine_and_both_tables(self) -> None:
        for owner, name in (
            (unit_labels.make_labels("impl", unit_labels.UnderShowrunner("hana", "hana", ""),
                unit_labels.UnderDirector("research", "research", "")), "research: nextest"),
            (unit_labels.make_labels("hana", unit_labels.RunsProduction("hana"), unit_labels.NoDirector()),
                "hana: nextest"),
        ):
            with self.subTest(role=owner.role):
                page = self.owner_machine_page(owner)
                self.assertEqual({row.get("machine") for row in page["walk"]}, {"fixture", "mac", "aws"})
                for row in (*page["walk"], *page["waiters"]):
                    self.assertEqual(row["name"], name)
                    parts = row.get("name_parts", [])
                    self.assertEqual(staff_names.parts_text(parts), name)
                    self.assertEqual([part["text"] for part in parts if part["kind"] == "staff"],
                                     ["research"] if owner.role is unit_labels.OwnerRole.UNIT else [])
                    self.assertEqual(row.get("showrunner"), "hana")
                    self.assertEqual(row["unit"], owner.unit)

    def test_unknown_showrunner_keeps_queue_and_limits_labels(self) -> None:
        owner = unit_labels.make_labels("director", unit_labels.NoShowrunner(), unit_labels.DirectsUnit("research"))
        origin = "https://example.invalid/team/hana"
        background = limits_view.Background(frozenset({origin}), limits_view.Metric("money", None, None, "USD"),
            routes=limits_view.RoutesRead(), origins=limits_view.Origins(resolved={"/private/cloud": origin, "/private/waiting": origin}))
        page = self.owner_machine_page(owner, limit_background=background)
        mac, = (row for row in page["walk"] if row.get("kind") == "mac-build")
        self.assertEqual((mac["unit"], mac.get("row_owner"), mac.get("showrunner")), ("research", "research", "—"))
        limits = page.get("build_limits")
        assert limits is not None
        aws = next(repo.aws for repo in limits.repositories if repo.name == "hana")
        self.assertEqual(aws.runs, ["route-one: nextest"])
        self.assertEqual([name for group in aws.waits.values() for name in group.names], ["route-two: nextest"])
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        tips, table = self.render_assignment_table(payload)
        self.assertIn('<span class="name">research</span></span><span class="owner"></span>', table)
        self.assertNotIn(">unknown<", table)
        self.assertNotRegex("\n".join(tips["walk"][page["walk"].index(mac)]), r"(?m)^Showrunner(?:  |$)")

    def test_decoded_work_rows_keep_caller_names_separate_from_display_labels(self) -> None:
        for stored, reservation, caller, held in (
            ("recorded caller", "reservation caller", "recorded caller", "recorded caller"),
            ("", "reservation caller", "staff member", "reservation caller"),
            (" \t", "reservation caller", "staff member", "reservation caller"),
            ("—", "reservation caller", "staff member", "reservation caller"),
            ("$CALLER", "reservation caller", "staff member", "reservation caller"),
            ("unregistered session", "reservation caller", "staff member", "reservation caller"),
            ("unregistered session", "unregistered session", "staff member", "staff member"),
        ):
            with self.subTest(stored=stored, reservation=reservation):
                page = self.caller_selection_page(stored_caller=stored, reservation_caller=reservation)
                running, waiting = page["walk"], page["waiters"]
                self.assertEqual([row["pid"] for row in running], [700001, 50, 301, 302, 304])
                self.assertEqual([row["pid"] for row in waiting], [200, 700002, 303])
                self.assertEqual(len({row.get("key") for row in (*running, *waiting)}), 8)
                self.assertEqual(page["reserved"], 11.0)
                self.assertEqual((running[1]["name"], running[1].get("ci_label")),
                                 ("hana CI: nextest", "hana CI"))
                self.assertEqual((running[2].get("caller"), running[2].get("owner_text")), (held, held))
                for row in (running[0], *waiting):
                    with self.subTest(pid=row["pid"]):
                        self.assertEqual((row.get("caller"), row.get("owner_text")), (caller, caller))
                        self.assertEqual((row["unit"], row.get("showrunner")), ("fixture unit", "fixture showrunner"))
                self.assertEqual(waiting[0]["name"], "fixture unit")
                self.assertEqual(waiting[0]["title"]["step"], "fixture unit")
                for cloud_row in (running[0], *waiting[1:]):
                    self.assertEqual(cloud_row["name"], "fixture unit: nextest")
                    self.assertEqual(cloud_row["title"], {"unit": "fixture unit", "step": "nextest"})

    def test_local_and_cloud_rows_show_each_item_source(self) -> None:
        self._check_item_rows(old_record=False)

    def test_rows_from_an_old_record_show_no_item(self) -> None:
        self._check_item_rows(old_record=True)

    def test_a_feed_refresh_decodes_no_unchanged_archive_files(self) -> None:
        self.seed_merge_archive(self.merge_group_fixture(changes=1), 30)
        changed = land_runs.state_dir() / "groups" / "done" / "g-20000101T000000-00000000.json"
        read = merge_group_record._read  # pyright: ignore[reportPrivateUsage]
        with mock.patch.object(merge_group_record, "_read", wraps=read) as decode:
            _ = self.feed_json(captured_reading())
            _ = self.feed_json(captured_reading())
            decode.assert_not_called()

            info = changed.stat()
            os.utime(changed, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
            _ = self.feed_json(captured_reading())
            _ = self.feed_json(captured_reading())
            decode.assert_called_once_with(changed)

    def test_the_merge_feed_reads_the_list_item_title(self) -> None:
        with isolated_staff_file(self.root / "staff.json", {}):
            keeper = self._fixture_list_keeper()
            _ = the_list.add(keeper.id, "The List short title", owner=keeper.id, source="test", number=2467, changes={})
            group, active = self.running_bisect_fixture(keeper=keeper.id)
            reading, _ = self.running_bisect_reading(group, active)

            page = self.merge_group_feed(group, reading, group_id=group.group_id)

        members = cast(list[dict[str, object]], self.merge_group_json(page["walk"])["members"])
        self.assertEqual([member["title"] for member in members], ["The List short title", "Change beta", "Change gamma"])

    def test_the_merge_feed_reads_each_needed_list_file_once(self) -> None:
        with isolated_staff_file(self.root / "staff.json", {}):
            keeper = self._fixture_list_keeper()
            _ = the_list.add(keeper.id, "A change", owner=keeper.id, source="test", number=2467, changes={})
            _ = the_list.add(keeper.id, "Another item", owner=keeper.id, source="test", number=2470, changes={})
            # A row saved before List 2467 one source, with no items.
            with mock.patch.object(merge_checkpoint, "validate_queued_checkpoint", return_value=()):
                _ = land_queue.add("delta 1", invocation=f"delta 1 {'d' * 40} --started __STARTED__",
                                   destination="sdlc", branch="main", policy="all", item=f"{keeper.id}/L2467")
            land_queue.hold_rows(["delta 1"], [list_destination.ListDestination(keeper.id, 2467)])
            group, active = self.running_bisect_fixture()
            reading, _ = self.running_bisect_reading(group, active)
            folder = list_records.folder(keeper.id)
            with (mock.patch.object(Path, "glob", autospec=True, side_effect=Path.glob) as glob,
                  mock.patch.object(Path, "iterdir", autospec=True, side_effect=Path.iterdir) as iterdir,
                  mock.patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened):
                page = self.merge_group_feed(group, reading, group_id=group.group_id)

        self.assertFalse([call.args for call in glob.call_args_list + iterdir.call_args_list if call.args[0] == folder])
        opened_paths = [cast(Path, call.args[0]) for call in opened.call_args_list]
        self.assertEqual([path.name for path in opened_paths if path.parent == folder], ["L2467.md"])
        member = cast(list[dict[str, object]], self.merge_group_json(page["walk"])["members"])[0]
        self.assertEqual(member["item_key"], f"{keeper.id}/L2467")
        self.assertFalse(any(row["name"] == "delta 1" for row in page["waiters"]))

    def test_the_feed_fixture_uses_private_record_roots(self) -> None:
        for path in (record_store.state_root(), land_runs.state_dir()):
            self.assertTrue(path.is_relative_to(self.root), path)
        self.assertEqual(record_store.state_root(), self.root / "list-state")

    def test_the_feed_shows_no_row_for_a_change_that_waits_for_approval(self) -> None:
        with isolated_staff_file(self.root / "staff.json", {}):
            producer = self._fixture_list_keeper()
            item = the_list.add(producer.id, "A queued change", owner=producer.id, source="test",
                                changes={"producer": producer.id})
            for unit, letter, reference in (("alpha", "a", f"{producer.id}/{item.id}"),
                                            ("beta", "b", ""), ("gamma", "c", "")):
                commit = letter * 40
                # Rows saved before List 2467 one source, with no items.
                with mock.patch.object(merge_checkpoint, "validate_queued_checkpoint", return_value=()):
                    land_queue.add(f"{unit} 1", invocation=f"{unit} 1 {commit} --started __STARTED__",
                                   destination="sdlc", branch="main", policy="all", item=reference)
            land_queue.hold_rows(["gamma 1"], [list_destination.ListDestination(producer.id, item.number)])
            page = self.feed_json(reservation_reading())

        self.assertEqual([row["key"] for row in page["waiters"] if str(row["key"]).startswith("land-")], [])

    def test_a_claimed_group_waits_as_one_row_before_its_land_starts(self) -> None:
        group = self.merge_group_fixture(queued=True)

        page = self.feed_json(reservation_reading())

        self._assert_merge_group_json(page["waiters"], group, active=0, pending=3)
        view = self.merge_group_json(page["waiters"])
        self.assertIs(view.get("waiting"), True)
        self.assertEqual((view.get("round"), view.get("rounds"), view.get("active_items")), (0, [], []))
        self.assertFalse(any("merge_group" in row for row in page["walk"]))

    def test_a_builds_refresh_does_not_save_a_queue_disposition(self) -> None:
        commit = "a" * 40
        with mock.patch.object(merge_checkpoint, "validate_queued_checkpoint", return_value=()):
            land_queue.add("alpha 1", invocation=f"alpha 1 {commit} --started __STARTED__",
                           destination="sdlc", branch="main", policy="all", item="L2467", approved_by="fixture-producer")
            claim = land_queue.claim_group()
        assert claim is not None
        group = merge_group_record.load(claim.group_id)
        _ = group.set_outcome(group.members[0].row, merge_bisect.Outcome.SENT_BACK, completion_receipt=commit)
        before = land_queue.line_path().read_bytes()

        with mock.patch.object(land_queue, "write_text_atomic", wraps=atomic_file.write_text_atomic) as write:
            _ = self.feed_json(reservation_reading())
        write.assert_not_called()
        self.assertEqual(land_queue.line_path().read_bytes(), before)

    def test_a_claimed_group_without_a_land_adds_no_admission_row(self) -> None:
        reading = with_wait_reason(captured_reading(), admission_records.ReadyForAdmission())
        before = self.feed_json(reading)
        _ = self.merge_group_fixture()
        page = self.feed_json(reading)

        for table in ("walk", "waiters"):
            self.assertEqual([row["key"] for row in page[table]], [row["key"] for row in before[table]])

    def test_a_standalone_land_does_not_inherit_a_matching_group(self) -> None:
        group = self.merge_group_fixture(changes=1).begin(merge_group_record.Step.GATING)
        page = self.merge_group_feed(group, reservation_reading())

        self.assertFalse(any("merge_group" in row for row in page["walk"]))
        self.assertFalse(any("merge_group" in row for row in page["waiters"]))

    def test_a_nested_standalone_land_does_not_inherit_its_parent_group(self) -> None:
        group = self.merge_group_fixture().begin(merge_group_record.Step.GATING)
        reading = with_wait_reason(reservation_reading(), admission_records.ReadyForAdmission())
        grouped = self.merge_group_feed(group, reading, group_id=group.group_id)
        self.assertEqual(self.merge_group_json(grouped["walk"])["id"], group.group_id)
        self.assertEqual(self.merge_group_json(grouped["waiters"])["id"], group.group_id)

        nested = self.merge_group_feed(group, reading, group_id=group.group_id, nested_land_pid=74)

        for table in ("walk", "waiters"):
            self.assertEqual([row["key"] for row in nested[table]], [row["key"] for row in grouped[table]])
            self.assertFalse(any("merge_group" in row for row in nested[table]), nested[table])

    def test_land_lookup_distinguishes_standalone_from_no_land_record(self) -> None:
        group = self.merge_group_fixture()
        _ = self.merge_group_feed(group, reservation_reading())
        proc = self.root / "proc"
        read_start = functools.partial(process_start.proc_table_start, proc_root=proc)
        with mock.patch.object(land_runs, "process_start", side_effect=read_start):
            lands, _, _ = memory_feed._land_queue_views(self.merge_archive, memory_feed.FeedStaff(staff.StaffSnapshot(())))  # pyright: ignore[reportPrivateUsage]
        processes = {**gate.process_table(proc), 74: gate.ProcessIdentity(0, "74")}
        lookup = memory_feed._process_land_group  # pyright: ignore[reportPrivateUsage]
        match = memory_feed._LandMatch  # pyright: ignore[reportPrivateUsage]
        self.assertIs(lookup(processes, lands, 73, "73"), match.STANDALONE)
        self.assertIs(lookup(processes, lands, 74, "74"), match.NO_RECORD)

    def test_a_merge_row_names_its_real_state_and_cause(self) -> None:
        group = self.merge_group_fixture()
        state = memory_feed._merge_group_state  # pyright: ignore[reportPrivateUsage]
        line = memory_feed._MergeLine  # pyright: ignore[reportPrivateUsage]
        result: land_runs.LandResult = {"commit": "1" * 40, "production": "linus", "unit": "queue", "phase": "p",
                                        "landed": False, "step": "promote", "state": "failed",
                                        "detail": "mac ~/.claude: rc=128 ssh failed", "time": "2026-12-11T09:00:08+00:00",
                                        "group_id": group.group_id}
        later: land_runs.LandResult = {**result, "commit": "2" * 40, "group_id": "g-other", "state": "",
                                       "time": "2026-12-11T09:01:00+00:00"}
        with mock.patch.object(land_runs, "last_results", return_value={"a": result, "b": later}):
            stops = memory_feed._merge_group_stops()  # pyright: ignore[reportPrivateUsage]
        held = group.update(hold=merge_group_record.Hold(merge_group_record.HoldReason.NO_VERDICT, (),
                                                          merge_group_record.Release.RESEND))
        self.assertEqual(list(stops), [group.group_id])
        view = memory_feed._merge_group_view(group, {}, waiting=True)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual([
            state(group, view, running=True, line=line({}, {}, 0)),
            state(held, view, running=False, line=line(stops, {}, 0)),
            state(group, view, running=False, line=line(stops, {group.pinned.production: "linus x"}, 63)),
            state(group, view, running=False, line=line({group.group_id: {**result, "detail": "copy refused"}}, {}, 0)),
            state(group, view, running=False, line=line({group.group_id: {**result, "step": "run"}}, {}, 0)),
            state(group, view, running=False, line=line({}, {group.pinned.production: "linus x"}, 63)),
            state(group, view, running=False, line=line({}, {"other": "other x"}, 63)),
            state(group, view, running=False, line=line({}, {}, 0))], [
            f"The merge unit prepares test run {group.run_count + 1}.",
            "held, because a test run gave no result. Waits for the merge unit to send the merge group again",
            "stopped, because the copy to the Mac failed at the last step",
            "stopped, because the copy to the live folders failed at the last step",
            "stopped, because the merge run failed in its run step",
            "waits for the bump of linus x to merge first",
            "waits for the merge group of 63 changes to finish",
            "waits for its first test run"])
        words = memory_feed._merge_run_words  # pyright: ignore[reportPrivateUsage]
        self.assertEqual([words({**view, "part": "all", "changes": 63, "round": 1}),
                          words({**view, "part": "main", "pending": 38, "round": 2}),
                          words({**view, "part": "search", "pending": 38, "active": 38, "round": 3}),
                          words({**view, "part": "search", "pending": 38, "active": 16, "round": 4}),
                          words({**view, "part": "preparing", "round": 52})],
                         ["Test run 1 runs now. It tests all 63 changes together.",
                          "Test run 2 runs now. It tests main with none of the waiting changes.",
                          "Test run 3 runs now. It tests the 38 waiting changes together.",
                          "Test run 4 runs now. It tests 16 of the 38 waiting changes to find the change that fails.",
                          "The merge unit prepares test run 53."])
        # The user, Dec 15 (List 2696): the row names the merge unit that serves the merge branch, and its showrunner.
        showrunner = staff.StaffRow(staff.StaffId("production"), "showrunner", view["runner"], staff.StaffRoot(),
                                    current_session=staff.StaffId("production-session"))
        merge_unit = staff.StaffRow(staff.StaffId("merge-unit"), "unit", "fixture-merge", staff.ReportsTo(showrunner.id),
                                    current_session=staff.StaffId("merge-session"), unit_type=staff.UnitDetails("merge"))
        wait_row = memory_feed._merge_group_wait_row  # pyright: ignore[reportPrivateUsage]
        row = wait_row(group.group_id, view, "waits for its first test run",
                       memory_feed.FeedStaff(staff.StaffSnapshot((showrunner, merge_unit))))
        self.assertEqual((row["name"], row["unit"], row["showrunner"], row["reason"], row["since"]),
                         (f"Merge group: {view['changes']} changes", "fixture-merge", view["runner"],
                          "waits for its first test run", view["since"]))
        # A production with no merge unit shows the production name alone.
        row = wait_row(group.group_id, view, "waits for its first test run", memory_feed.FeedStaff(staff.StaffSnapshot(())))
        self.assertEqual((row["unit"], row["showrunner"]), (view["runner"], ""))

    def test_the_merge_group_view_names_the_part_each_run_tests(self) -> None:
        def part(group: merge_group_record.GroupRecord) -> str:
            return memory_feed._merge_group_view(group, {}, waiting=False)["part"]  # pyright: ignore[reportPrivateUsage]

        group = self.merge_group_fixture()
        parts = [part(group)]
        group = group.begin(merge_group_record.Step.GATING)
        parts.append(part(group))
        command = merge_bisect.CommandId(".", ("gate.py",))
        red = merge_bisect.GateResult("2" * 40, "2" * 40, (command,), {command: merge_bisect.Failed(frozenset({"test_x"}))})
        evidence = merge_group_record.Evidence(group.subset_id, group.base_commit, merge_bisect.Purpose.BISECT, red)
        group = group.update(plan=group.start_plan(red), evidence=(evidence,)).begin(merge_group_record.Step.GATING)
        parts.append(part(group))
        plan, progress = group.plan, group.progress
        assert plan is not None and isinstance(progress, merge_group_record.Gating)
        green = merge_bisect.GateResult(group.base_commit, group.base_commit, (command,), {command: merge_bisect.PASSED})
        evidence = merge_group_record.Evidence(group.subset_id, group.base_commit, progress.run.purpose, green)
        searching = group.update(plan=merge_bisect.observe(plan, progress.run, green),
                                 evidence=(*group.evidence, evidence)).begin(merge_group_record.Step.GATING)
        parts.append(part(searching))
        self.assertEqual(parts, ["preparing", "all", "main", "search"])
        held = searching.update(hold=merge_group_record.Hold(merge_group_record.HoldReason.ENTRY_FAILED, (),
                                                             merge_group_record.Release.RESEND))
        view = memory_feed._merge_group_view  # pyright: ignore[reportPrivateUsage]
        self.assertEqual((view(searching, {}, waiting=True)["hold"], view(held, {}, waiting=True)["hold"]),
                         ("", "one change was refused"))

    def test_the_running_bisect_shows_its_subset_and_active_count(self) -> None:
        group, active = self.running_bisect_fixture()
        reading, member_item = self.running_bisect_reading(group, active)
        page = self.merge_group_feed(group, reading, group_id=group.group_id)

        self._assert_merge_group_json(page["walk"], group, active=len(active), pending=3)
        child, = [row for row in page["walk"] if "merge_group" in row]
        self.assertEqual(child["item"], {"kind": "ItemRecord", **member_item.payload()})
        self.assertFalse(any("merge_group" in row for row in page["waiters"]))

    def test_the_bisect_round_uses_saved_group_tests_and_current_members(self) -> None:
        group, active = self.running_bisect_fixture()
        reading, _ = self.running_bisect_reading(group, active)

        page = self.merge_group_feed(group, reading, group_id=group.group_id)

        view = self.merge_group_json(page["walk"])
        with self.subTest(field="round"):
            self.assertEqual(view.get("round"), 3)
            self.assertIs(view.get("waiting"), False)
        with self.subTest(field="earlier rounds"):
            self.assertEqual(view.get("rounds"), [
                {"round": 1, "purpose": "bisect", "result": "failed"},
                {"round": 2, "purpose": "main", "result": "passed"},
            ])
        members = cast(list[dict[str, object]], view["members"])
        with self.subTest(field="active members"):
            self.assertEqual(view.get("active_items"), [member.item for member in group.members if member.row in active])
            self.assertEqual({member["commit"]: member.get("active") for member in members},
                             {member.row.commit: member.row in active for member in group.members})

    def test_the_finished_merge_group_shows_each_saved_outcome(self) -> None:
        group = self.merge_group_fixture()
        first, second, third = (member.row for member in group.members)
        group = group.set_outcome(first, merge_bisect.Outcome.MERGED)
        group = group.set_outcome(second, merge_bisect.Outcome.SENT_BACK)
        group = group.set_outcome(third, merge_bisect.Outcome.MERGED)
        for row in (first, second, third):
            request = cast(merge_checkpoint.MergeRequest, cast(object, SimpleNamespace(
                commit=row.commit, production=SimpleNamespace(name="sdlc"), unit=SimpleNamespace(name=row.unit),
                phase=row.phase)))
            merge_checkpoint._group_land_receipt(request, group, landed=row != second,  # pyright: ignore[reportPrivateUsage]
                                                 step="", state="", detail="")
        results = land_runs.last_results()
        self.assertEqual({result.get("group_id") for result in results.values()}, {group.group_id})
        group_id = results[first.commit].get("group_id", "")

        page = self.merge_group_feed(group, reservation_reading(), group_id=group_id)

        self._assert_merge_group_json(page["walk"], group, active=0, pending=0, merged=2, sent_back=1)
        self.assertFalse(any("merge_group" in row for row in page["waiters"]))
        archived = self.merge_group_feed(group.close(), reservation_reading(), group_id=group_id)
        self.assertFalse(any("merge_group" in row for row in archived["walk"]))

    def test_running_and_waiting_rows_without_a_merge_group_omit_its_key(self) -> None:
        page = self.feed_json(with_wait_reason(reservation_reading(), admission_records.ReadyForAdmission()))

        self.assertTrue(page["walk"])
        self.assertTrue(page["waiters"])
        for row in (*page["walk"], *page["waiters"]):
            self.assertNotIn("merge_group", row)

    def test_mac_ci_uses_the_configured_label_without_a_staff_owner(self) -> None:
        _ = (self.root / "build_admission.conf").write_text("ci_label=hana CI · {runner} · {job}\n")
        page = self.owner_machine_page(unit_labels.UnitLabels("unknown"), ci=True)
        mac, = [row for row in page["walk"] if row.get("kind") == "mac-build"]
        self.assertEqual(mac["name"], "hana CI: nextest")
        self.assertEqual(mac.get("ci_label"), "hana CI · hana-mac-1 · test-hana")
        self.assertEqual(mac["title"]["step"], "hana CI · hana-mac-1 · test-hana")
        self.assertEqual(mac.get("showrunner"), "hana")
        self.assertEqual(mac.get("owner_text"), "hana")
        self.assertEqual(mac["unit"], "")
        for runner, job, label in (("", "", "hana CI"), ("hana-mac-1", "", "hana CI"),
                                   ("", "test-hana", "hana CI")):
            with self.subTest(runner=runner, job=job):
                build = queue_view.MacBuild(90082, "/private/hana", 0, "cargo nextest run", "hana",
                    origin=queue_view.MacBuildOrigin.CI, ci_runner=runner, ci_job=job)
                row = memory_feed.mac_work_row(build, queue_view.MacBuildReading(1, (build,)),
                                              unit_labels.UnitLabels("unknown"), names=read_step_names())
                self.assertEqual(row["name"], "hana CI: nextest")
                self.assertEqual(row.get("ci_label"), label)

    def test_mac_rows_resolve_the_source_checkout_and_session(self) -> None:
        checkout = self.root / "workspace"
        runner = staff.StaffRow(staff.StaffId(fixture_runtime_id("runner")), "showrunner", "spacetime", staff.StaffRoot(),
            current_session=staff.StaffId(fixture_runtime_id("runner-session")))
        idle_checkout = self.root / "idle-checkout"
        source_mac_host = "fixture-mac"
        idle_runner = staff.StaffRow(staff.StaffId(fixture_runtime_id("idle-runner")), "showrunner", "idle",
            staff.StaffRoot(), current_session=staff.StaffId(""),
            worktree=staff.PresentWorktree(source_mac_host, idle_checkout))
        unit_checkout = self.root / "praxis-checkout"
        unit = staff.StaffRow(staff.StaffId(fixture_runtime_id("unit")), "unit", "praxis", staff.ReportsTo(runner.id),
            current_session=staff.StaffId(fixture_runtime_id("unit-session")),
            worktree=staff.PresentWorktree(FIXTURE_MACHINE, unit_checkout), unit_type=staff.UnitDetails("direct"))
        mirror = staff.StaffRow(staff.StaffId(fixture_runtime_id("mirror")), "showrunner", "mirror",
            staff.StaffRoot(), current_session=staff.StaffId(fixture_runtime_id("mirror-session")))
        members = staff.StaffSnapshot((runner, idle_runner, unit, mirror))
        reading = captured_reading()
        now = reading.explanation.now
        build = queue_view.MacBuild(7801, "/Users/nate/mirror/hana", now - 1, "cargo clippy", "hana",
                                   gate_label=queue_view.MacGateLabel.PLACEMENT)
        call_id = "v20261123T211623-1723351-13033"
        idle_call_id = "v20261123T211624-1723351-13034"
        recent_call_id = "v20261123T211625-1723351-13035"
        index_file = index.index_path()
        index_file.parent.mkdir()
        ledger_source = f"{source_mac_host}/2026-11.jsonl"
        ledger_path = store.root() / ledger_source
        with closing(sqlite3.connect(index_file)) as database, database:
            index.create_schema(database)
            index.add_call(database, {"id": call_id, "tool": "verify.sh", "caller": "verify",
                "worktree": str(self.root / "moved-worktree"), "session": unit.current_session}, "verify-fixture.jsonl")
            index.add_call(database, {"id": idle_call_id, "tool": "verify.sh", "caller": "verify",
                "cwd": str(idle_checkout), "session": "", "host": source_mac_host}, "verify-fixture.jsonl")
            index.add_step(database, {"id": "mac-step", "call_id": call_id, "caller": "verify-mac",
                "worktree": build.folder, "step": "clippy", "status": 0}, "mac-fixture.jsonl")
        store.append_line(ledger_path, {
            "kind": "call", "id": recent_call_id, "tool": "verify.sh", "host": source_mac_host,
            "cwd": str(idle_checkout), "worktree": "", "session": "", "outcome": "ran", "status": 0,
            "started_at": "2026-11-23T21:16:25Z", "ended_at": "2026-11-23T21:17:25Z",
        })

        cases = (
            ("unit", str(unit_checkout), "", "", True, "praxis", "spacetime", "praxis"),
            ("showrunner", str(checkout), runner.current_session, "", True, "spacetime", "spacetime", "—"),
            ("checkout only", str(self.root / "cargo-liner"), "", "", True, "cargo-liner", "", "—"),
            ("finished", str(self.root / "moved-worktree"), unit.current_session, call_id, False,
             "praxis", "spacetime", "praxis"),
            ("sessionless Verify on Mac", str(idle_checkout), "", idle_call_id, False, "idle", "idle", "—"),
            ("placement beats Verify", str(unit_checkout), "", idle_call_id, True, "praxis", "spacetime", "praxis"),
        )
        for case, source, session, verify_call, placed, owner, showrunner, shown_unit in cases:
            with self.subTest(source=case):
                placement = f"{verify_call}-step-1/attempt" if verify_call else "episode/attempt"
                mac = queue_view.mac_build_record(replace(build, gate_placement=placement, verify_call_id=verify_call))
                mac.update(launcher="terminal")
                _ = (self.root / "mac-builds.json").write_text(json.dumps({"read_at": now, "builds": [mac]}))
                step = admission_records.RunningStep(session, "verify-mac", "clippy", source, 0,
                    admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
                    pid=admission_records.PidNotRecorded(), mac_placement=placement)
                running = (step,) if placed else ()
                with (mock.patch.object(staff, "snapshot", return_value=members),
                      mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(
                          replace(reading, view=replace(reading.view, running=running))))):
                    page = memory_feed.reading()
                row, = [row for row in page["walk"] if row.get("kind") == "mac-build"]
                self.assertEqual((row["name"], row.get("showrunner"), row["unit"]),
                                 (f"{owner}: clippy", showrunner, shown_unit))
        with self.subTest(source="batched Verify calls"):
            builds = (replace(build, verify_call_id=call_id), replace(build, pid=7802, verify_call_id=idle_call_id))
            statements: list[str] = []
            with closing(index.read_only()) as database:
                database.set_trace_callback(statements.append)
                with (mock.patch.object(staff, "snapshot", return_value=members),
                      mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                      mock.patch.object(queue_view, "read_mac_builds",
                                        return_value=queue_view.MacBuildReading(now, builds)),
                      mock.patch.object(index, "read_only", return_value=database)):
                    page = memory_feed.reading()
            queries = [statement for statement in statements if statement.lstrip().startswith("SELECT")]
            self.assertEqual(len(queries), 1, queries)
            names = {row["pid"]: row["name"] for row in page["walk"] if row.get("kind") == "mac-build"}
            self.assertEqual(names, {7801: "praxis: clippy", 7802: "idle: clippy"})
        with self.subTest(source="completed Verify before and after indexing"):
            recent = replace(build, session=mirror.current_session, verify_call_id=recent_call_id)
            pending_statements: list[str] = []
            with (mock.patch.object(staff, "snapshot", return_value=members),
                  mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                  mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(now, (recent,)))):
                with closing(index.read_only()) as database, mock.patch.object(index, "read_only", return_value=database):
                    database.set_trace_callback(pending_statements.append)
                    pending, = [row for row in memory_feed.reading()["walk"] if row.get("kind") == "mac-build"]
                self.assertEqual((pending["name"], pending.get("row_owner"), pending.get("showrunner"), pending["unit"]),
                                 ("unregistered session: clippy", "unregistered session", "", "—"))
                pending_queries = [statement for statement in pending_statements if statement.lstrip().startswith("SELECT")]
                self.assertEqual(len(pending_queries), 1, pending_queries)
                with closing(sqlite3.connect(index_file)) as database, database:
                    _ = index.read_file(database, ledger_path, ledger_source, None, set())
                indexed, = [row for row in memory_feed.reading()["walk"] if row.get("kind") == "mac-build"]
            self.assertEqual((indexed["name"], indexed.get("row_owner"), indexed.get("showrunner"), indexed["unit"]),
                             ("idle: clippy", "idle", "idle", "—"))

    def test_unknown_owners_keep_their_current_names_on_every_machine(self) -> None:
        for unit, role in (("", unit_labels.OwnerRole.UNIT), ("—", unit_labels.OwnerRole.UNIT),
                           (unit_labels.OWNER_NOT_RECORDED, unit_labels.OwnerRole.UNIT),
                           (unit_labels.OWNER_NOT_RECORDED, unit_labels.OwnerRole.UNKNOWN)):
            with self.subTest(unit=unit, role=role):
                page = self.owner_machine_page(unit_labels.UnitLabels("unknown", "—", unit, role))
                self.assertEqual([row["name"] for row in page["walk"] if row.get("kind") == "mac-build"], ["unknown: nextest"])
                # A unit of "—" leaves the session name as the owner text, so each row names the session.
                session_owned = unit == "—"
                self.assertEqual([row["name"] for row in page["walk"] if row.get("kind") == "cloud"],
                                 ["unknown: nextest" if session_owned else "route-one: nextest"])
                local, = [row for row in page["walk"] if not row.get("kind")]
                self.assertEqual(local["name"], "unknown: nextest" if session_owned else "fixture: nextest")
                for row in (*page["walk"], *page["waiters"]):
                    self.assertEqual(staff_names.parts_text(row.get("name_parts", [])), row["name"])

    def test_queue_owner_from_staff_worktree_or_terminal(self) -> None:
        folder = self.root / "hana_catalyst"
        pid = 4068001
        base = with_wait_reason(captured_reading(), admission_records.ReadyForAdmission())
        waiting = replace(base.view.waiting[0], pid=pid, session_id="", session_name="",
                          step="build", folder=str(folder), project="hana")
        ordered: admission_records.RankedWaiter = {
            "pid": pid, "start_time": str(pid), "need": waiting.need, "since": waiting.since,
            "order": admission_records.NormalOrder(),
        }
        reading = replace(base, view=replace(base.view, waiting=(waiting,)), ordered=[(folder, ordered)])
        runner = staff.StaffRow(staff.StaffId("runner"), "showrunner", "hana", staff.StaffRoot(),
                               current_session=staff.StaffId("runner-session"))
        director = staff.StaffRow(staff.StaffId("director"), "unit", "startup", staff.ReportsTo(runner.id),
                                  staff.PresentWorktree("fixture", folder),
                                  current_session=staff.StaffId("director-session"))
        process = self.root / "proc" / str(pid)
        write_process(process.parent, pid)
        stat = process / "stat"
        # The feed reads no tty. Only the client stores a terminal name, so an empty stored name stays unknown.
        for members, tty, name, unit, showrunner, caller in (
            ((), 34816, "hana: build", "", "", "unregistered session"),
            ((), 0, "hana: build", "", "", "unregistered session"),
            ((runner, director), 34816, "startup: build", "startup", "hana", "startup"),
        ):
            with self.subTest(tty=tty, unit=unit):
                fields = ["S", "1", str(pid), str(pid), str(tty), *(["0"] * 14), str(pid)]
                _ = stat.write_text(f"{pid} (cargo) {' '.join(fields)}\n")
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                      mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(members))):
                    row, = memory_feed.reading()["waiters"]
                self.assertEqual(row["name"], name)
                self.assertEqual(row["unit"], unit)
                self.assertEqual(row["showrunner"], showrunner)
                self.assertEqual(row.get("caller", ""), caller)

    def test_queue_name_keeps_the_unit_from_the_staff_record(self) -> None:
        runner = staff.StaffRow(staff.StaffId("runner"), "showrunner", "hana", staff.StaffRoot(),
                               current_session=staff.StaffId("runner-session"))
        organon = staff.StaffRow(staff.StaffId("organon"), "unit", "organon", staff.ReportsTo(runner.id),
                                current_session=staff.StaffId("organon-session"))
        record = staff.StaffSnapshot((runner, organon))
        base = with_wait_reason(captured_reading(), admission_records.ReadyForAdmission())
        waiting = replace(base.view.waiting[0], session_id=organon.current_session, unit="organon-unit")
        reading = replace(base, view=replace(base.view, waiting=(waiting,)))
        labels = unit_labels.recorded_owner_labels({organon.current_session}, record)
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(unit_labels, "unit_labels_for", return_value=labels),
              mock.patch.object(staff, "snapshot", return_value=record)):
            row, = memory_feed.reading()["waiters"]
        self.assertEqual(row["name"], "organon: nextest")
        self.assertEqual(row["unit"], "organon")

        class SessionLookupSnapshot(staff.StaffSnapshot):
            @override
            def by_current_session(self, session_id: str) -> staff.StaffRow | None:
                if session_id in self.rows_by_id:
                    raise AssertionError("Use the staff ID only for a staff lookup.")
                return super().by_current_session(session_id)

        with self.subTest(source="fixed staff ID with no current session"):
            inactive = replace(organon, current_session=staff.StaffId(""))
            membership = SessionLookupSnapshot((runner, inactive))
            display = memory_feed.FeedStaff(membership)
            self.assertEqual(display.fixed_owner_labels(inactive.id), labels[organon.current_session])

    def test_cloud_page_names_use_the_owner_in_running_and_waiting_tables(self) -> None:
        director = unit_labels.make_labels("panes", unit_labels.UnderShowrunner("sdlc", "sdlc", ""),
                                          unit_labels.DirectsUnit("panes"))
        runner = unit_labels.make_labels("builds", unit_labels.RunsProduction("builds"), unit_labels.NoDirector())
        merge_staff = unit_labels.make_labels("sdlc-merge-gate", unit_labels.UnderShowrunner("sdlc", "sdlc", ""),
                                             unit_labels.DirectsUnit("sdlc-merge-gate"))
        unit_worker = unit_labels.make_labels("impl", unit_labels.UnderShowrunner("sdlc", "sdlc", ""),
                                              unit_labels.UnderDirector("panes", "panes", ""))
        runner_worker = unit_labels.make_labels("land", unit_labels.UnderShowrunner("builds", "builds", ""),
                                                unit_labels.NoDirector())
        unknown = unit_labels.UnitLabels("unknown")
        for step, owner, expected in (
            ("test-affected", director, "panes"),
            ("build", director, "panes: build"),
            ("literal{step}", director, "panes: literal{step}"),
            ("gate", runner, "builds"),
            ("gate", director, "panes"),
            ("gate", merge_staff, "merge-gate"),
            ("gate", unit_worker, "panes"),
            ("gate", runner_worker, "builds"),
            ("test-affected", unknown, "unknown"),
            ("gate", unknown, "unknown"),
            ("test-affected", unit_labels.UnitLabels("worker", "sdlc", "panes"), "panes"),
            ("gate", unit_labels.UnitLabels("worker", "sdlc", "panes"), "panes"),
            ("test-affected", unit_labels.UnitLabels("panes", "sdlc", "—", unit_labels.OwnerRole.UNIT), "sdlc"),
            ("gate", unit_labels.UnitLabels("panes", "sdlc", "—", unit_labels.OwnerRole.UNIT), "sdlc"),
        ):
            with self.subTest(step=step, owner=owner):
                page = self.cloud_owner_page(step, owner)
                running = [row for row in page["walk"] if row.get("kind") == "cloud"]
                waiting = [row for row in page["waiters"] if row.get("kind") == "cloud"]
                self.assertEqual([row["name"] for row in running], [expected])
                self.assertEqual([row["name"] for row in waiting], [expected])

        step = "test-affected"
        for owner, expected in ((director, "panes"), (None, "unregistered session")):
            with self.subTest(owner=owner, expected=expected):
                page = self.cloud_owner_page(step, owner, identity=wire.Identity("old-cloud", "", step, ""))
                self.assertEqual([row["name"] for row in page["walk"] if row.get("kind") == "cloud"], [expected])
                self.assertEqual([row["name"] for row in page["waiters"] if row.get("kind") == "cloud"], [expected])

    def test_cloud_gate_names_the_owner_after_an_unknown_caller(self) -> None:
        with isolated_staff_file(self.root / "staff.json", {}):
            runner = fixture_member("showrunner", name="sdlc")
            unit = fixture_member("unit", name="panes", parent=runner.id)
            director = unit_labels.make_labels("panes", unit_labels.UnderShowrunner("sdlc", "sdlc", ""),
                                               unit_labels.DirectsUnit("panes"))
            identity = wire.Identity(unit.current_session, "unregistered session", "test-affected", "")
            page = self.cloud_owner_page(identity.step, director, identity=identity)
            for table, pid in ((page["walk"], 700001), (page["waiters"], 700002)):
                row, = [row for row in table if row.get("kind") == "cloud"]
                self.assertEqual((row["pid"], row["name"], row.get("caller")), (pid, "panes", "panes"))
                self.assertEqual(row.get("name_parts"), [{"kind": "staff", "text": "panes"}])

    def test_unknown_cloud_gate_rows_show_only_the_owner_for_any_step_name(self) -> None:
        config = self.root / "build_steps.conf"
        original = config.read_text()
        for unit, showrunner, shown, expected in (("panes", "sdlc", "selected tests", "panes"),
                                                  ("panes", "sdlc", "—", "panes"),
                                                  ("—", "sdlc", "selected tests", "sdlc"),
                                                  ("—", "—", "—", "unregistered session")):
            with self.subTest(unit=unit, showrunner=showrunner, shown=shown):
                _ = config.write_text(original.replace("names.test-affected=test affected",
                                                        f"names.test-affected={shown}"))
                owner = unit_labels.UnitLabels("", showrunner, unit, unit_labels.OwnerRole.UNIT)
                identity = wire.Identity("old-cloud", "", "test-affected", "")
                page = self.cloud_owner_page(identity.step, owner, identity=identity)
                for table in (page["walk"], page["waiters"]):
                    row, = [row for row in table if row.get("kind") == "cloud"]
                    self.assertEqual((row["name"], row["title"]["step"]), (expected, expected))

    def test_a_cloud_row_with_no_recorded_owner_keeps_the_owner_name(self) -> None:
        director = unit_labels.make_labels("panes", unit_labels.UnderShowrunner("sdlc", "sdlc", ""),
                                          unit_labels.DirectsUnit("panes"))
        page = self.cloud_owner_page("test-affected", director, identity=wire.Identity("legacy", "", "test-affected", ""))
        for table, pid in ((page["walk"], 700001), (page["waiters"], 700002)):
            row, = [row for row in table if row.get("kind") == "cloud"]
            self.assertEqual((row["pid"], row["name"], row["title"]["step"]), (pid, "panes", "panes"))

    def test_detached_and_systemd_cloud_rows_use_the_fixed_staff_owner(self) -> None:
        with isolated_staff_file(self.root / "staff.json", {}):
            runner = fixture_member("showrunner", name="hana")
            unit = fixture_member("unit", name="panes", parent=runner.id)
            worker = fixture_member("worker", name="impl", parent=unit.id)
            current = fixture_runtime_id("cloud-owner-after-restart")
            worker = staff.update_current_session(worker.current_session, staff.native_id(current))
            for source, member, role, worker_name in (
                ("detached", worker, unit_labels.Runner.WORKER, worker.name),
                ("systemd", unit, unit_labels.Runner.UNIT_DIRECTOR, ""),
            ):
                with (self.subTest(source=source), mock.patch.dict(os.environ, {
                    "CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "", "CLAUDE_SESSION_NAME": "",
                    "BUILDLOG_UNIT": "", "BUILDLOG_OWNER_STAFF_ID": str(member.id),
                }), mock.patch.object(unit_labels, "unit_labels_for", new=UNIT_LABELS_FOR),
                      mock.patch.object(unit_labels, "newest_sessions", return_value=[])):
                    identity = admission_client.step_identity("test-affected", "/private/tree")
                    self.assertEqual(identity.session_id, member.current_session)
                    page = self.cloud_owner_page(identity.step, identity=identity)
                    for table in (page["walk"], page["waiters"]):
                        row, = [cast(memory_feed.CloudWorkRow, row) for row in table if row.get("kind") == "cloud"]
                        self.assertEqual((row["name"], row["showrunner"], row["unit"], row.get("runner"), row.get("worker")),
                                         ("panes", "hana", "panes", role, worker_name))

    def test_cloud_page_shows_the_recorded_staff_role(self) -> None:
        for name, role, worker in (("impl", unit_labels.Runner.WORKER, "impl"),
                                   ("panes", unit_labels.Runner.UNIT_DIRECTOR, "")):
            with self.subTest(role=role):
                owner = unit_labels.UnitLabels(name, "sdlc", "panes", unit_labels.OwnerRole.UNIT, role)
                page = self.cloud_owner_page("test-affected", owner)
                rows = [cast(memory_feed.CloudWorkRow, row) for row in (*page["walk"], *page["waiters"])
                        if row.get("kind") == "cloud"]
                self.assertEqual([(row["showrunner"], row["unit"], row.get("runner"), row.get("worker")) for row in rows],
                                 [("sdlc", "panes", role, worker)] * 2)
                self.assertEqual([row.get("name_parts") for row in rows],
                                 [[{"kind": "staff", "text": "panes"}]] * 2)

    def test_queue_views_keep_recorded_names_when_registry_labels_are_empty(self) -> None:
        base = cloud_reading(with_wait_reason(captured_reading(), admission_records.NeedsMemory()))
        waiter = replace(base.view.waiting[0], step="gate", session_name="local caller name")
        reading = replace(base, view=replace(base.view, waiting=(waiter,)))
        labels = {session: unit_labels.UnitLabels("") for session in (
            waiter.session_id, *(row.identity.session_id for row in base.cloud))}
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())),
              mock.patch.object(unit_labels, "unit_labels_for", return_value=labels)):
            page = memory_feed.reading()
        rows = {row["pid"]: row for row in (*page["walk"], *page["waiters"])}
        for pid, name in ((waiter.pid, waiter.session_name),
                          *((row.owner.pid, row.identity.name) for row in base.cloud)):
            with self.subTest(pid=pid):
                self.assertEqual(rows[pid]["name"], name)
                self.assertEqual(rows[pid].get("caller") or rows[pid].get("showrunner"), name)
        self.assertEqual(queue_evidence.step_labels(waiter, labels).owner_text, waiter.session_name)

    def test_cloud_without_staff_does_not_publish_the_stored_unit(self) -> None:
        base = cloud_reading(captured_reading())
        owners = ("556caf6e-713d-47c0-a8fc-5dd5e8c26ce4", "$UNIT")
        reading = replace(base, cloud=tuple(replace(row, identity=replace(row.identity, unit=unit))
            for row, unit in zip(base.cloud, owners, strict=True)))
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            page = memory_feed.reading()
        self.assertEqual([row["unit"] for row in (*page["walk"], *page["waiters"]) if row.get("kind") == "cloud"],
                         ["", ""])

    def test_cloud_rows_share_the_feed_without_memory_reservations(self) -> None:
        reading = cloud_reading(reservation_reading())
        first = reading.cloud[0]
        assert isinstance(first.progress, cloud_progress.CloudProgress)
        states: tuple[tuple[cloud_progress.CloudState, float, str], ...] = (
            ("requesting", first.progress.updated_at, "2m"),
            ("setup", first.progress.updated_at, "2m"),
            ("running", first.progress.updated_at, "2m"),
            ("uploading", first.progress.updated_at, "2m"),
            ("running", 0.0, "2m"),
            ("running", reading.explanation.now, ""),
            ("running", reading.explanation.now - 45, "45s"),
            ("running", reading.explanation.now - 10800, "3h"),
            ("running", reading.explanation.now - 172800, "2d"),
        )
        cases: list[tuple[wire.CloudRow, str, str]] = [
            (replace(first, progress=replace(first.progress, state=state, updated_at=updated_at)), state, late_age)
            for state, updated_at, late_age in states]
        cases.extend((
            (replace(first, progress=cloud_progress.NoCloudProgress("missing")), "progress missing", ""),
            (replace(first, progress=cloud_progress.NoCloudProgress("unreadable")), "progress unreadable", ""),
            (replace(first, counter=progress_profile.NoCounter("no cloud counter")), "running", "2m"),
        ))
        for cloud, state, late_age in cases:
            with self.subTest(state=state, progress=cloud.progress, counter=cloud.counter):
                current = replace(reading, cloud=(cloud, *reading.cloud[1:]))
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(current)),
                      mock.patch.object(queue_view, "cloud_push_interval", return_value=queue_view.CloudPushInterval(5)),
                      mock.patch.object(os, "cpu_count", return_value=17)):
                    page = memory_feed.reading()
                text = memory_feed.page_json(page)
                payload = cast(dict[str, object], json.loads(text))
                self.assertNotIn("cloud", payload)
                self.assertNotIn("cloud_heading", payload)
                self.assertEqual(page["cloud_slots_used"], 1)
                self.assertEqual(page["cloud_slots"], 1)
                runs = cast(list[dict[str, object]], payload["walk"])
                waits = cast(list[dict[str, object]], payload["waiters"])
                remote, = [row for row in runs if row.get("kind") == "cloud"]
                local, = [row for row in runs if row.get("kind") != "cloud"]
                waiter, = [row for row in waits if row.get("kind") == "cloud"]
                self.assertEqual(waiter["runs_on"], memory_feed.CLOUD_RUNS_ON)
                self.assertEqual(waiter.get("targets"), ["aws"])
                self.assertNotIn("AWS", "".join(str(row.get("runs_on", "")) for row in waits if row.get("kind") != "cloud"))
                self.assertEqual(remote["machine"], "aws")
                self.assertEqual(remote["vcpus"], 32 if isinstance(cloud.progress, cloud_progress.CloudProgress)
                                 else {"kind": "UnknownCpuCount"})
                self.assertEqual(remote["state"], state)
                self.assertEqual(remote["stage"], "testing" if isinstance(cloud.progress, cloud_progress.NoCloudProgress)
                                 or state == "running" else state)
                self.assertEqual(remote["pid"], 700001)
                self.assertEqual(remote["started_at"], first.started_at)
                if isinstance(cloud.counter, progress_profile.ProgressCounter):
                    self.assertEqual(remote["progress"], {"kind": "RowProgress", "phase": "testing",
                        "unit": "modules", "done": 7, "total": 12, "percent": 100 * 7 / 12})
                    self.assertIn("7 of 12 modules", str(remote["status"]))
                else:
                    self.assertEqual(remote["progress"], {"kind": "NoProgress", "reason": cloud.counter.reason})
                    self.assertNotIn("modules unknown", str(remote["status"]))
                if state == "running":
                    self.assertNotIn("running", str(remote["status"]))
                else:
                    self.assertTrue(str(remote["status"]).startswith(state), remote["status"])
                if isinstance(cloud.progress, cloud_progress.CloudProgress):
                    self.assertIn("1 failed module", str(remote["status"]))
                self.assertNotIn("no update for", str(remote["status"]))
                self.assertEqual(remote["chart_status"], "1 failed module" if isinstance(
                    cloud.progress, cloud_progress.CloudProgress) else "")
                self.assertEqual(remote["late_age"], late_age)
                self.assertEqual(remote["stale"], bool(late_age))
                self.assertEqual(local["machine"], "fixture")
                self.assertEqual(local["vcpus"], 17)
                self.assertGreater(float(str(local["reserved"])), 0)
                self.assertEqual(waiter["pid"], 700002)
                self.assertEqual(waiter["machine"], "")
                self.assertEqual(waiter["late_age"], "")
                self.assertFalse(waiter["stale"])
                self.assertEqual(waiter["since"], reading.cloud[1].since)
                self.assertEqual(waiter["progress"], {"kind": "NoProgress", "reason": "no current counter"})
                self.assertEqual(waiter["status"], waiter["reason"])
                self.assertIn("waits for a cloud slot: 1 of 1 in use", str(waiter["reason"]))
                for row in (remote, waiter):
                    for field in ("used", "counted", "reserved", "need"):
                        self.assertNotIn(field, row)

    def test_reserved_cloud_slot_counts_as_used_and_waits_in_the_queue(self) -> None:
        reading = cloud_reading(reservation_reading())
        first, waiting = reading.cloud
        reserved = replace(first, wait=wire.CloudSlotWait(1, 1, ReservedCloudSlot()),
            progress=cloud_progress.NoCloudProgress(), counter=progress_profile.NoCounter())
        for active, table in ((reserved, "waiters"), (first, "walk")):
            with self.subTest(table=table):
                reply = wire.ViewReply(replace(reading, cloud=(active, waiting)))
                decoded = wire.parse_reply(wire.encode_reply(reply))
                self.assertEqual(decoded, reply)
                assert isinstance(decoded, wire.ViewReply)
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(decoded.reading)),
                      mock.patch.object(memory_feed, "host_name", return_value="fixture")):
                    page = memory_feed.reading()
                self.assertEqual(page["cloud_slots_used"], 1)
                queued = [row for row in page["waiters"] if row.get("kind") == "cloud"]
                running = [row for row in page["walk"] if row.get("kind") == "cloud"]
                if table == "waiters":
                    before_launch = next(row for row in queued if row["pid"] == first.owner.pid)
                    self.assertEqual(before_launch["reason"], "waits for launch")
                    cloud_wait = cast(memory_feed.CloudWaitRow, before_launch)
                    self.assertEqual(cloud_wait["status"], "waits for launch")
                    self.assertEqual(cloud_wait["activity"], "waits for launch")
                    self.assertFalse(running)
                else:
                    self.assertEqual([row["pid"] for row in running], [first.owner.pid])
                    self.assertEqual([row["pid"] for row in queued], [waiting.owner.pid])

    def test_project_names_follow_the_queue_formatter_for_running_and_waiting_steps(self) -> None:
        # With no session name, the project is the owner; a folder never is.
        for raw_step, project, folder, expected in (
            ("nextest", "known-project", "/fixture", "known-project: nextest"),
            ("nextest", "", "/fixture", "unregistered session: nextest"),
            ("nextest", "", "/absolute/repository", "unregistered session: nextest"),
            ("integrate", "", "/fixture", "unregistered session: integrate"),
        ):
            with self.subTest(step=raw_step, project=project, folder=folder):
                reading = reservation_reading(project=project)
                step = replace(reading.view.running[0], step=raw_step, folder=folder, session_name="")
                explanation_step = replace(reading.explanation.running[0], step=step)
                reading = replace(reading, view=replace(reading.view, running=(step,)),
                    explanation=replace(reading.explanation, running=(explanation_step,)))
                reading = with_wait_reason(reading, admission_records.StartSpacingWait(110))
                waiter = replace(reading.view.waiting[0], step=raw_step, project=project, folder=folder,
                                 session_name="")
                reading = replace(reading, view=replace(reading.view, waiting=(waiter,)))
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                      mock.patch.object(memory_feed, "read_step_names", wraps=read_step_names) as names_read):
                    page = memory_feed.reading()
                names_read.assert_called_once_with()
                self.assertEqual(page["walk"][0]["name"],
                    queue_lines.step_text(reading.view.running[0], read_step_names()))
                self.assertEqual(page["waiters"][0]["name"],
                    queue_lines.step_text(waiter, read_step_names()))
                self.assertEqual(page["walk"][0]["name"], expected)
                self.assertEqual(page["waiters"][0]["name"], expected)
                self.assertNotIn(folder, page["walk"][0]["name"])

    def test_leftover_ages_use_the_queue_formatter_for_rows_and_group_members(self) -> None:
        for small in (False, True):
            with self.subTest(grouped=small):
                reading = captured_reading(running=tuple(leftover_step(minutes, small=small)
                    for minutes in (45, 19 * 60, 2 * 24 * 60)))
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
                    page = memory_feed.reading()
                text = memory_feed.page_json(page)
                for minutes in (45, 19 * 60, 2 * 24 * 60):
                    self.assertIn(queue_view.duration_text(minutes * 60), text)

    def test_swap_share_tracks_the_configured_policy(self) -> None:
        _ = write_config_fixture(self.root / 'build_targets.conf', '')
        for share in (20, 65):
            with self.subTest(share=share):
                _ = write_config_fixture(self.root / "build_admission.conf", f"agent_swap_share_percent={share}\n")
                policy = admission_records.read_memory_config(report=False).policy
                reading = captured_reading()
                reading = replace(reading, explanation=replace(reading.explanation, policy=policy))
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
                    page = memory_feed.reading()
                self.assertEqual(page["swap"]["reserve_share_percent"], share)

    def test_ram_blocks_cover_the_reserves_in_order_and_divide_the_total(self) -> None:
        gib = admission_records.GIB
        self.ram_fixture()
        tools = memory_feed.BuildToolRam(rust_analyzer=4 * gib, sccache=gib // 2, other=gib // 2)
        for available, covered, missing, room, shortfall in (
            (20 * gib, (4 * gib, 2 * gib, 6 * gib), (0, 0, 0), 8 * gib, 0),
            (5 * gib, (4 * gib, gib, 0), (0, gib, 6 * gib), 0, 7 * gib),
            (3 * gib, (3 * gib, 0, 0), (gib, 2 * gib, 6 * gib), 0, 9 * gib),
        ):
            with self.subTest(available=available):
                blocks = memory_feed.ram_blocks(self.fixture_room(available), tools, 100.0, 1)
                self.assertEqual((blocks["safety_covered_bytes"], blocks["swap_covered_bytes"],
                                  blocks["build_covered_bytes"]), covered)
                self.assertEqual((blocks["safety_missing_bytes"], blocks["swap_missing_bytes"],
                                  blocks["build_missing_bytes"]), missing)
                self.assertEqual((blocks["room_bytes"], blocks["shortfall_bytes"]), (room, shortfall))
                self.assertEqual(sum(missing), shortfall)
                self.assertEqual(blocks["build_tools_bytes"], 7 * gib)
                self.assertEqual(blocks["queued_builds_bytes"], gib)
                self.assertEqual(blocks["other_build_tools_bytes"], 5 * gib // 2)
                self.assertEqual(blocks["cap_bytes"], gib + 5 * gib + 2 * gib + covered[2] + room)
                self.assertEqual((blocks["agents_bytes"], blocks["desktop_bytes"]), (5 * gib, gib * 3 // 2))
                self.assertEqual(blocks["desktop_protection_bytes"], 2 * gib)
                self.assertEqual(blocks["programs"], [{"id": "chrome", "name": "Chrome", "bytes": 3 * gib}])
                self.assertEqual((blocks["smaller_program_count"], blocks["smaller_programs_bytes"]), (1, gib))
                self.assertEqual(blocks["other_programs_bytes"], 4 * gib)
                self.assertEqual((blocks["kernel_bytes"], blocks["cache_bytes"]), (6 * gib, 4 * gib))
                self.assertEqual((blocks["compressed_swap_bytes"], blocks["kernel_structures_bytes"],
                                  blocks["kernel_counters_bytes"], blocks["kernel_no_counter_bytes"]),
                                 (3 * gib, 2 * gib, gib, gib))
                shown = (blocks["queued_builds_bytes"] + blocks["build_tools_bytes"]
                         + blocks["build_covered_bytes"] + blocks["room_bytes"]
                         + blocks["safety_covered_bytes"] + gib * 3 // 2 + blocks["swap_covered_bytes"] + 5 * gib
                         + blocks["other_programs_bytes"] + 6 * gib + 4 * gib + blocks["unattributed_bytes"])
                self.assertEqual(shown, 64 * gib)
                self.assertEqual((blocks["missing"], blocks["agreement"]), ([], "agree"))

    def test_the_kernel_parts_read_zram_and_the_counters(self) -> None:
        gib = admission_records.GIB
        self.ram_fixture()
        values = memory_feed.meminfo_bytes()
        self.assertEqual(memory_feed.kernel_ram(values), memory_feed.KernelRam(3 * gib, 2 * gib, gib, gib))
        mm_stat = self.root / "sys" / "block" / "zram0" / "mm_stat"
        mm_stat.unlink()
        mm_stat.parent.rmdir()
        self.assertEqual(memory_feed.kernel_ram(values), memory_feed.KernelRam(0, 2 * gib, gib, 4 * gib))
        mm_stat.parent.mkdir()
        _ = mm_stat.write_text("9\n")
        kernel = memory_feed.kernel_ram(values)
        self.assertIsInstance(kernel.total, admission_records.ReadingUnavailable)
        self.assertEqual(kernel.no_counter, 0)
        (self.root / "proc" / "vmstat").unlink()
        self.assertIsInstance(memory_feed.kernel_ram(values).counters, admission_records.ReadingUnavailable)

    def test_ram_blocks_name_a_missing_reading_and_a_disagreement(self) -> None:
        gib = admission_records.GIB
        self.ram_fixture(meminfo=False)
        blocks = memory_feed.ram_blocks(self.fixture_room(20 * gib), memory_feed.BuildToolRam(0, 0, 0), 100.0, 6)
        self.assertIsInstance(blocks["kernel_bytes"], admission_records.ReadingUnavailable)
        self.assertIsInstance(blocks["cache_bytes"], admission_records.ReadingUnavailable)
        self.assertEqual([line.split(":")[0] for line in blocks["missing"]], ["Kernel, measured", "File and kernel cache"])
        small = replace(self.fixture_room(20 * gib), total=30 * gib)
        self.ram_fixture()
        self.assertEqual(memory_feed.ram_blocks(small, memory_feed.BuildToolRam(0, 0, 0), 100.0, 6)["agreement"], "disagree")

    def test_the_cap_and_ci_block_count_ci_swap_backed_use_and_leave_the_file_cache_to_the_cache_block(self) -> None:
        gib = admission_records.GIB

        def unowned(working_set: int, anonymous: admission_records.AnonymousRunUse | admission_records.RunUseUnavailable,
                    job_state: IdleService | NotServiceSlice, diagnostic: str = "") -> admission_records.UnownedSliceMemory:
            return admission_records.UnownedSliceMemory(working_set, anonymous=anonymous, owner="hana-ci.slice",
                                                        job_state=job_state, diagnostic=diagnostic,
                                                        pid=admission_records.PidNotRecorded())

        ci = unowned(3 * gib, admission_records.AnonymousRunUse(gib // 4), IdleService())
        build_scope = unowned(2 * gib, admission_records.AnonymousRunUse(gib), NotServiceSlice())
        absent = unowned(0, admission_records.RunUseUnavailable("not read"), IdleService(), diagnostic="CI slice absent")
        self.assertEqual(gate.ci_cap_use((ci, build_scope, absent)), gib // 4)
        # A reading without its swap-backed use counts its working set.
        unread = unowned(3 * gib, admission_records.RunUseUnavailable("stat unreadable"), IdleService())
        self.assertEqual(gate.ci_cap_use((ci, unread)), gib // 4 + 3 * gib)

    def test_the_memory_status_names_the_one_reason_a_start_waits(self) -> None:
        gib = admission_records.GIB
        explanation = captured_reading().explanation
        room = self.fixture_room(20 * gib)
        inputs = explanation.decided_from
        for code, pressure, captured in (
            ("none", inputs.pressure, room),
            ("pressure", admission_records.MemoryPressure(9.0), room),
            ("unavailable", admission_records.PressureUnavailable("fixture"), room),
            ("shortfall", inputs.pressure, self.fixture_room(5 * gib)),
            ("no_room", inputs.pressure, self.fixture_room(12 * gib)),
        ):
            with self.subTest(code=code):
                changed = replace(explanation, decided_from=replace(inputs, pressure=pressure))
                status = memory_feed.memory_status(changed, captured, 0)
                self.assertEqual(status["code"], code)
                self.assertEqual(status["check_room_bytes"], captured.room)
        waiter: admission_records.Waiter = {"pid": 999, "start_time": "999", "need": gib, "since": inputs.now,
            "session_id": "waiting", "session_name": "waiting", "unit": "", "step": "check", "folder": "/tree"}
        waiting = gate.queue_read_from(replace(inputs, ordered=[(Path("waiting"), waiter)]), admission_policy_fixture()).explanation
        head = waiting.head
        assert isinstance(head, admission_records.HeadExplanation)
        gpu_wait = replace(waiting, head=replace(head, cause=admission_records.GpuSlotWait(1, 1)))
        self.assertEqual(memory_feed.memory_status(gpu_wait, room, 0)["code"], "gpu_slot")
        # Memory outside the queue that leaves nothing free is the cause, not the GPU slot.
        for code, available in (("shortfall", 5 * gib), ("no_room", 12 * gib)):
            with self.subTest(gpu_slot=code):
                self.assertEqual(memory_feed.memory_status(gpu_wait, self.fixture_room(available), 0)["code"], code)

    def test_detect_scope_estimates_test_only_and_mixed_charges(self) -> None:
        _ = self.tool_process(101, "python -m unittest", 10, children=(102,))
        _ = self.tool_process(102, "python3 -c child", 20, parent=101, children=(103,))
        _ = self.tool_process(103, "sleep 10", 10, parent=102)
        _ = self.tool_process(104, "other", 50)
        builds = self.root / "builds.slice"
        scope = builds / "builds-detached.slice" / "detached-detect-20261117T192504-3473301-5b4c.scope"
        cases: tuple[tuple[tuple[int, ...], int], ...] = (
            ((101, 102, 103), 100),
            ((101, 102, 103, 104), 40),
            ((), 0),
        )
        for members, expected in cases:
            with self.subTest(members=members):
                write_scope(builds, anonymous=100 * 1024)
                write_scope(scope.parent, anonymous=100 * 1024)
                write_scope(scope, members=members, anonymous=100 * 1024)
                self.assertEqual(self.tool_split(), memory_feed.BuildToolRam(0, 0, (100 - expected) * 1024,
                                                                           python_tests=expected * 1024))

    def test_detached_test_scope_keeps_its_class_after_the_runner_exits(self) -> None:
        _ = self.tool_process(102, "python3 -c child", 20)
        builds = self.root / "builds.slice"
        run_id = "20261117T192504-3473301-5b4c"
        scope = builds / "builds-detached.slice" / f"detached-python-tests-{run_id}.scope"
        child_group = scope / "children"
        write_scope(builds, anonymous=100 * 1024)
        write_scope(scope.parent, anonymous=100 * 1024)
        write_scope(scope, anonymous=100 * 1024)
        write_scope(child_group, members=(102,), anonymous=70 * 1024)
        record = self.root / "detached_runs" / f"{run_id}.json"
        record.parent.mkdir()
        _ = record.write_text('{"status": "finished", "kind": "python-tests"}')
        expected = memory_feed.BuildToolRam(0, 0, 0, python_tests=100 * 1024)
        with (mock.patch.dict(os.environ, {"UNIT_RUN_DIR": str(self.root)}),
              mock.patch.object(memory_feed.ToolProcessReader, "command", side_effect=AssertionError("live command read"))):
            self.assertEqual(self.tool_split(), expected)
            record.unlink()
            self.assertEqual(self.tool_split(), expected)

    def test_detached_scope_without_test_evidence_counts_as_other_tools(self) -> None:
        builds = self.root / "builds.slice"
        detached = builds / "builds-detached.slice"
        for name, command in (
            ("run-test.scope", "python3 -c child"),
            ("detached-other-20261117T192504-3473301-5b4c.scope", "python3 -m unittest"),
        ):
            with self.subTest(name=name):
                _ = self.tool_process(102, command, 20)
                scope = detached / name
                unit = self.tool_scope_unit(scope, "/usr/bin/python3 -m unittest")
                write_scope(builds, anonymous=100 * 1024)
                write_scope(detached, anonymous=100 * 1024)
                write_scope(scope, members=(102,), anonymous=100 * 1024)
                self.assertEqual(self.tool_split(), memory_feed.BuildToolRam(0, 0, 100 * 1024))
                unit.unlink()
                _ = scope.rename(self.root / name)

    def test_detached_walk_skips_unpopulated_subtrees_without_a_memory_charge(self) -> None:
        builds = self.root / "builds.slice"
        detached = builds / "builds-detached.slice"
        scope = detached / "detached-python-tests-20261117T192504-3473301-5b4c.scope"
        empty = scope / "empty.slice"
        populated = scope / "populated.scope"
        missing = scope / "missing.scope"
        unreadable = scope / "unreadable.scope"
        retained = scope / "retained.slice"
        write_scope(detached, anonymous=100)
        write_scope(scope, members=(101,), anonymous=100)
        write_scope(empty / "nested.scope")
        write_scope(empty)
        write_scope(populated, members=(102,), anonymous=25)
        write_scope(missing, members=(103,), anonymous=15)
        write_scope(unreadable, members=(104,), anonymous=5)
        write_scope(retained / "nested.scope", anonymous=4)
        write_scope(retained, anonymous=10)
        for path in (empty, retained, retained / "nested.scope"):
            _ = (path / "cgroup.events").write_text("populated 0\nfrozen 0\n")
        (missing / "cgroup.events").unlink()
        read_text = Path.read_text

        def read_events(path: Path) -> str:
            if path == unreadable / "cgroup.events":
                raise PermissionError(path)
            return read_text(path)

        with (mock.patch.object(Path, "read_text", autospec=True, side_effect=read_events),
              mock.patch.object(memory_feed, "tool_group_children", wraps=memory_feed.tool_group_children) as children,
              mock.patch.object(memory_feed, "tool_group_members", wraps=memory_feed.tool_group_members) as members):
            shares = memory_feed.split_tool_groups(builds, set(), set(), set(), ())

        self.assertEqual(shares, {path: memory_feed.ToolGroupRam(python_tests_bytes=amount) for path, amount in (
            (scope, 45), (populated, 25), (missing, 15), (unreadable, 5), (retained, 6), (retained / "nested.scope", 4),
        )})
        for read in (children, members):
            self.assertNotIn(mock.call(empty), read.call_args_list)
            self.assertNotIn(mock.call(empty / "nested.scope"), read.call_args_list)

    def test_tool_group_split_names_both_byte_counts(self) -> None:
        builds = self.root / "builds.slice"
        detached = builds / "builds-detached.slice"
        scope = detached / "test.scope"
        _ = self.tool_process(101, "python3 -m unittest", 10)
        _ = self.tool_process(102, "other", 20)
        write_scope(detached, anonymous=30 * 1024)
        write_scope(scope, members=(101, 102), anonymous=30 * 1024)
        with (mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root / "runtime")}),
              mock.patch.object(memory_feed, "PROC", self.root / "proc")):
            shares = memory_feed.split_tool_groups(builds, set(), set(), set(), ())[scope]
        self.assertNotIsInstance(shares, tuple)
        self.assertEqual(shares.python_tests_bytes, 10 * 1024)
        self.assertEqual(shares.waiting_runs_bytes, 0)

    def test_shared_pages_in_mixed_group_count_once_for_waiting_wrappers(self) -> None:
        builds = self.root / "builds.slice"
        for pid, command, parent, children, shared in (
            (101, "bash /fixture/verify.sh test", 1, (102,), 15),
            (102, "python3 local_release_wait.py", 101, (), 15),
            (103, "other", 1, (), 0),
        ):
            process = self.tool_process(pid, command, 10 if shared else 50,
                                        parent=parent, children=children, shared_kib=shared)
            _ = (process / "cgroup").write_text("0::/builds.slice/mixed.scope\n")
        write_scope(builds, anonymous=100 * 1024)
        write_scope(builds / "mixed.scope", members=(101, 102, 103), anonymous=100 * 1024)
        self.assertEqual(self.tool_split(102), memory_feed.BuildToolRam(0, 0, 50 * 1024, waiting_runs=50 * 1024))

    def test_waiting_verify_shell_with_options_counts_as_a_wrapper(self) -> None:
        builds = self.root / "builds.slice"
        shell = self.tool_process(101, "bash -e /fixture/verify.sh test", 10, children=(102,))
        owner = self.tool_process(102, "python3 local_release_wait.py", 10, parent=101)
        for process in (shell, owner):
            _ = (process / "cgroup").write_text("0::/builds.slice/verify.scope\n")
        write_scope(builds, anonymous=20 * 1024)
        write_scope(builds / "verify.scope", members=(101, 102), anonymous=20 * 1024)
        self.assertEqual(self.tool_split(102), memory_feed.BuildToolRam(0, 0, 0, waiting_runs=20 * 1024))

    def test_waiting_tools_skip_unrelated_processes_and_cgroup_subtrees(self) -> None:
        builds = self.root / "builds.slice"
        shell = self.tool_process(101, "bash /fixture/verify.sh test", 10, children=(102,))
        owner = self.tool_process(102, "python3 local_release_wait.py", 10, parent=101)
        thread = owner / "task" / "104"
        thread.mkdir()
        _ = (thread / "children").write_text("103")
        helper = self.tool_process(103, "python3 verify_helper.py", 10, parent=102)
        _ = self.tool_process(199, "other", 20)
        for process in (shell, owner):
            _ = (process / "cgroup").write_text("0::/builds.slice/verify.scope\n")
        _ = (helper / "cgroup").write_text("0::/builds.slice/verify.scope/helper.scope\n")
        write_scope(builds, anonymous=50 * 1024)
        write_scope(builds / "verify.scope", members=(101, 102), anonymous=30 * 1024)
        write_scope(builds / "verify.scope" / "helper.scope", members=(103,), anonymous=10 * 1024)
        unrelated = builds / "unrelated.scope" / "child.scope"
        write_scope(unrelated.parent, anonymous=20 * 1024)
        write_scope(unrelated, members=(199,), anonymous=20 * 1024)
        with (mock.patch.object(gate, "process_table", wraps=gate.process_table) as table,
              mock.patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as read):
            tools = self.tool_split(102)
        table.assert_not_called()
        self.assertNotIn(mock.call(unrelated / "cgroup.procs"), read.call_args_list)
        self.assertEqual(tools, memory_feed.BuildToolRam(0, 0, 20 * 1024, waiting_runs=30 * 1024))

    def test_python_tests_and_waiting_wrappers_split_tools_without_counting_cargo_twice(self) -> None:
        gib = admission_records.GIB
        for cargo_use in (0, 2 * admission_records.GIB):
            with self.subTest(cargo_use=cargo_use), AdmissionFixture(root=self.root / str(cargo_use)) as fixture:
                python = fixture.fixture_owner(700001, "100")
                process = fixture.proc.path / str(python.pid)
                _ = process.joinpath("comm").write_text("python3\n")
                _ = process.joinpath("cmdline").write_bytes(b"python3\0-m\0unittest\0")
                proc = fixture.proc.path
                shell, waiter_pid, helper, unknown = 700010, 700011, 700012, 700013
                for pid, parent, use, command in (
                    (shell, 1, gib // 4, b"bash\0/fixture/verify.sh\0test\0"),
                    (waiter_pid, shell, gib // 4, b"python3\0local_release_wait.py\0"),
                    (helper, shell, gib // 2, b"python3\0verify_helper.py\0"),
                    (unknown, 1, gib, b"python3\0tree_watch.py\0"),
                ):
                    write_process(proc, pid, use, parent=parent)
                    process = proc / str(pid)
                    _ = (process / "cmdline").write_bytes(command)
                    _ = (process / "smaps_rollup").write_text(f"Pss_Anon: {use // 1024} kB\nPss_Shmem: 0 kB\n")
                    task = process / "task" / str(pid)
                    task.mkdir(parents=True)
                    children = {shell: f"{waiter_pid} {helper}"}
                    _ = (task / "children").write_text(children.get(pid, ""))
                python_use = 4 * gib
                builds = Path(os.environ["BUILDLOG_BUILDS_CGROUP"])
                detached = builds / "builds-detached.slice"
                write_scope(builds, current=python_use + cargo_use + 2 * gib, anonymous=python_use + cargo_use + 2 * gib)
                write_scope(detached, current=python_use + cargo_use + 2 * gib, anonymous=python_use + cargo_use + 2 * gib)
                python_scope = detached / "detached-python-tests-20261117T192504-3473301-5b4c.scope"
                write_scope(python_scope, members=(python.pid,),
                    current=python_use + cargo_use, anonymous=python_use + cargo_use)
                write_scope(detached / "verify.scope", members=(shell, waiter_pid, helper, unknown),
                            current=2 * gib, anonymous=2 * gib)
                if cargo_use:
                    cargo = fixture.fixture_owner(700002, "200")
                    sidecar = fixture.scope(cargo, folder=str((python_scope / "cargo.scope").relative_to(builds.parent)),
                        current=cargo_use, anonymous=cargo_use)
                    request = replace(fixture.request(owner=cargo, need=8 * admission_records.GIB), sidecar=str(sidecar))
                    grant = only_admitted(fixture.server.handle_request(request))
                    self.assertEqual(len(fixture.server.reservations), 1)
                    self.assertIn(grant.reservation, [record.reservation_id for record in fixture.server.reservations.values()])
                fixture.free(60 * gib - python_use - cargo_use - 2 * gib)
                _ = fixture.run_pass()
                reply, = fixture.server.handle_request(wire.ViewRequest())
                assert isinstance(reply, wire.ViewReply)
                inputs = reply.reading.explanation.decided_from
                for start_time, wrapper_use in ((str(waiter_pid), gib), ("reused pid", 0)):
                    waiter: admission_records.Waiter = {"pid": waiter_pid, "start_time": start_time,
                        "since": inputs.now, "need": 60 * gib, "step": "nextest", "folder": "/fixture"}
                    reading = gate.queue_read_from(replace(inputs, ordered=[(Path("waiter"), waiter)]),
                                                   admission_policy_fixture())
                    with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                          mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root / "runtime")}),
                          mock.patch.object(memory_feed, "PROC", proc)):
                        page = memory_feed.reading()
                    ram = page["ram"]
                    self.assertEqual((ram["python_tests_bytes"], ram["waiting_runs_bytes"], ram["other_build_tools_bytes"]),
                                     (python_use, wrapper_use, 2 * gib - wrapper_use))
                    self.assertEqual(ram["build_tools_bytes"], python_use + 2 * gib)
                    self.assertEqual(page["used"], cargo_use / gib)
                    build_rows = [row for row in page["walk"] if not row.get("ci", False)]
                    self.assertEqual(len(build_rows), int(bool(cargo_use)))
                    self.assertTrue(all(row.get("queued", False) for row in build_rows))
                room = reply.reading.explanation.room
                assert isinstance(room, admission_records.MemoryRoom)
                self.assertEqual(len(room.runs), int(bool(cargo_use)))
                self.assertEqual(room.used, cargo_use)
                self.assertEqual(room.used + room.kept, 8 * admission_records.GIB if cargo_use else 0)

    def test_tracked_run_keeps_its_row_when_detached_scopes_account_for_its_tools(self) -> None:
        gib = admission_records.GIB
        with AdmissionFixture() as fixture:
            proc = fixture.proc.path
            root = fixture.fixture_owner(700001, "100")
            run = wire.RunIdentity(root.pid, root.start_time)
            helper_pids = (700002, 700003)
            write_process(proc, root.pid, gib, start=root.start_time)
            _ = (proc / str(root.pid) / "cmdline").write_bytes(b"bash\0/fixture/verify.sh\0test\0")
            for pid in helper_pids:
                write_process(proc, pid, gib // 4, parent=root.pid)
                _ = (proc / str(pid) / "cmdline").write_bytes(b"sleep\0")
            first = fixture.fixture_owner(700004, "200")
            _ = fixture.finish_step(fixture.request(owner=first, run=run))
            fixture.clock.advance(200)
            self.assertTrue(fixture.server.run_places)

            builds = Path(os.environ["BUILDLOG_BUILDS_CGROUP"])
            detached = builds / "builds-detached.slice"
            run_slice = detached / "builds-detached-r1.slice"
            write_scope(builds, current=5 * gib, anonymous=5 * gib)
            write_scope(detached, current=5 * gib, anonymous=5 * gib)
            write_scope(run_slice, current=5 * gib, anonymous=5 * gib)
            cargo = fixture.fixture_owner(700005, "300")
            sidecar = fixture.scope(cargo, folder=str((run_slice / "cargo.scope").relative_to(fixture.root)),
                                    current=2 * gib, anonymous=2 * gib)
            _ = only_admitted(fixture.server.handle_request(replace(fixture.request(owner=cargo), sidecar=str(sidecar))))

            def page() -> tuple[memory_feed.MemoryPage, admission_records.QueueRead]:
                _ = fixture.run_pass()
                reply, = fixture.server.handle_request(wire.ViewRequest())
                decoded = wire.parse_reply(wire.encode_reply(reply))
                assert isinstance(decoded, wire.ViewReply)
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(decoded.reading)),
                      mock.patch.object(memory_feed, "PROC", proc)):
                    return memory_feed.reading(), decoded.reading

            before, baseline = page()
            original, = (row for row in before["walk"] if row["pid"] == root.pid)
            original = cast(memory_feed.RunRow, original)
            self.assertEqual((original["name"], original["used"], original["counted"]), ("verify.sh", 1.5, 0.0))

            for pid, scope_gib in zip(helper_pids, (1, 2), strict=True):
                write_scope(run_slice / f"helper-{pid}.scope", members=(pid,),
                            current=scope_gib * gib, anonymous=scope_gib * gib)
            after, reading = page()
            matching = {str(run_slice / f"helper-{pid}.scope") for pid in helper_pids}
            self.assertTrue(matching.isdisjoint(step.measured.cgroup for step in reading.view.running
                                               if isinstance(step.measured, admission_records.UnownedSliceMemory)))
            shown, = (row for row in after["walk"] if row["pid"] == root.pid)
            self.assertEqual(shown, original)
            self.assertEqual(after["walk"], before["walk"])
            self.assertEqual(reading.explanation.totals, baseline.explanation.totals)
            self.assertEqual(reading.explanation.totals.measured, 7 * gib // 2)
            ram = after["ram"]
            self.assertEqual((ram["queued_builds_bytes"], ram["build_tools_bytes"], ram["other_build_tools_bytes"]),
                             (2 * gib, 3 * gib, 3 * gib))
            self.assertEqual(after["used"], 2.0)

            other = fixture.fixture_owner(700006, "400")
            other_run = wire.RunIdentity(other.pid, other.start_time)
            for offset, (pid, scope_gib) in enumerate(zip(helper_pids, (1, 2), strict=True)):
                owner = fixture.fixture_owner(700007 + offset, str(500 + offset))
                scope = run_slice / f"helper-{pid}.scope"
                sidecar = fixture.scope(owner, folder=str(scope.relative_to(fixture.root)), members=(pid,),
                                        current=scope_gib * gib, anonymous=scope_gib * gib)
                fixture.allow_next_start()
                request = fixture.request(owner=owner, run=other_run)
                _ = only_admitted(fixture.server.handle_request(replace(request, sidecar=str(sidecar))))

            owned, reading = page()
            self.assertTrue(matching.isdisjoint(step.measured.cgroup for step in reading.view.running
                                               if isinstance(step.measured, admission_records.UnownedSliceMemory)))
            self.assertEqual({str(step.measured.anonymous_source.directory) for step in reading.view.running
                              if isinstance(step.run, LiveBuildRun) and step.run.pid == other.pid
                              and isinstance(step.measured, admission_records.MeasuredMemory)
                              and isinstance(step.measured.anonymous_source, admission_records.ScopeSource)}, matching)
            retained, = (row for row in owned["walk"] if row["pid"] == root.pid)
            self.assertEqual(retained, original)
            self.assertEqual(owned["ram"]["queued_builds_bytes"], 5 * gib)
            self.assertEqual(owned["ram"]["build_tools_bytes"], 0)

    def test_system_read_matches_main_for_nested_detached_scopes(self) -> None:
        gib = admission_records.GIB
        with AdmissionFixture() as fixture:
            proc = fixture.proc.path
            root = fixture.fixture_owner(700001, "100")
            run = wire.RunIdentity(root.pid, root.start_time)
            helpers = (700002, 700003)
            write_process(proc, root.pid, gib, start=root.start_time)
            _ = (proc / str(root.pid) / "cmdline").write_bytes(b"bash\0/fixture/verify.sh\0test\0")
            for pid in helpers:
                write_process(proc, pid, gib // 4, parent=root.pid)
            first = fixture.fixture_owner(700004, "200")
            _ = fixture.finish_step(fixture.request(owner=first, run=run))
            fixture.allow_next_start()

            builds = Path(os.environ["BUILDLOG_BUILDS_CGROUP"])
            helper = builds / "builds-detached.slice/builds-detached-r1.slice/helper.scope"
            child = helper / "cargo.scope"
            write_scope(helper, members=helpers, current=5 * gib, anonymous=5 * gib)
            cargo_owner = fixture.fixture_owner(700005, "300")
            for pid in (root.pid, *helpers, cargo_owner.pid):
                (proc / str(pid) / "cwd").symlink_to(fixture.root)
            sidecar = fixture.scope(cargo_owner, folder=str(child.relative_to(fixture.root)),
                                    current=2 * gib, anonymous=2 * gib)
            request = replace(fixture.request(owner=cargo_owner), sidecar=str(sidecar))
            _ = only_admitted(fixture.server.handle_request(request))
            record = fixture.server.reservations[request.episode]
            config = fixture.server.last_usable_configuration
            assert isinstance(config, admission_records.MemoryConfig)
            plan = admission_service.SystemReadingPlan(replace(config, ci_memory_slice=""), (record,),
                                                       tuple(fixture.server.run_places.values()), False)
            reads: Counter[str] = Counter()
            read_bytes = Path.read_bytes
            read_text = Path.read_text
            readlink = Path.readlink
            iterdir = Path.iterdir

            def read_process(path: Path) -> bytes:
                if path.parent.parent == proc and path.name in ("status", "cmdline", "environ"):
                    reads[path.name] += 1
                return read_bytes(path)

            def read_group(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
                if path.is_relative_to(builds):
                    if path.name == "cgroup.procs":
                        reads["cgroup.procs"] += 1
                    elif path == builds / "sccache.service/memory.current":
                        reads["compiler probe"] += 1
                    elif path.name in ("memory.current", "memory.stat", "memory.swap.current"):
                        reads["memory counters"] += 1
                return read_text(path, encoding=encoding, errors=errors)

            def read_folder(path: Path) -> Path:
                if path.parent.parent == proc and path.name == "cwd":
                    reads["cwd"] += 1
                return readlink(path)

            def list_groups(path: Path) -> Iterator[Path]:
                if path.is_relative_to(builds):
                    reads["cgroup listings"] += 1
                return iterdir(path)

            with (mock.patch.object(Path, "read_bytes", read_process), mock.patch.object(Path, "read_text", read_group),
                  mock.patch.object(Path, "readlink", read_folder), mock.patch.object(Path, "iterdir", list_groups)):
                evidence = admission_service.read_system(plan, fixture.readings, fixture.proc, fixture.clock)
            # The scope with no recorded caller reads its oldest process command line once for its owner name.
            self.assertEqual(dict(reads), {"status": 3, "cmdline": 2, "environ": 1, "cwd": 1,
                                           "cgroup.procs": 2, "cgroup listings": 2, "memory counters": 3,
                                           "compiler probe": 1})
            self.assertEqual(evidence.unowned, ())
            tracked, = evidence.between
            assert isinstance(tracked.measured, admission_records.MeasuredMemory)
            self.assertEqual(tracked.measured.bytes, 3 * gib // 2)
            memory = evidence.reservations[request.episode].memory
            assert isinstance(memory, admission_records.MeasuredMemory)
            self.assertEqual(memory.anonymous_source, admission_records.ScopeSource(child, frozenset({cargo_owner.pid})))

    def test_ci_scan_deducts_a_process_that_enters_a_reserved_scope_between_samples(self) -> None:
        gib = admission_records.GIB
        with AdmissionFixture() as fixture:
            ci = Path(os.environ["BUILDLOG_CI_CGROUP"])
            child = ci / "job.scope"
            write_scope(ci, current=2 * gib, anonymous=2 * gib)
            tree_owner = fixture.fixture_owner(700001, "100")
            scope_owner = fixture.fixture_owner(700002, "200")
            write_process(fixture.proc.path, tree_owner.pid, gib, start=tree_owner.start_time)
            tree_request = fixture.request(owner=tree_owner, need=2 * gib)
            _ = only_admitted(fixture.server.handle_request(tree_request))
            fixture.allow_next_start()
            sidecar = fixture.scope(scope_owner, folder=str(child.relative_to(fixture.root)))
            scope_request = replace(fixture.request(owner=scope_owner, need=2 * gib), sidecar=str(sidecar))
            _ = only_admitted(fixture.server.handle_request(scope_request))
            config = fixture.server.last_usable_configuration
            assert isinstance(config, admission_records.MemoryConfig)
            plan = admission_service.SystemReadingPlan(config, tuple(fixture.server.reservations.values()), (), False)
            read_text = Path.read_text

            def move_process(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
                if path == ci / "memory.current":
                    # The earlier reservation already measured its child.
                    write_scope(ci, current=3 * gib, anonymous=3 * gib)
                    write_scope(child, members=(scope_owner.pid, tree_owner.pid), current=2 * gib, anonymous=2 * gib)
                return read_text(path, encoding=encoding, errors=errors)

            for move in (False, True):
                with self.subTest(move=move), mock.patch.object(Path, "read_text", autospec=True,
                                                                  side_effect=move_process if move else read_text):
                    evidence = admission_service.read_system(plan, fixture.readings, fixture.proc, fixture.clock)
                child_memory = evidence.reservations[scope_request.episode].memory
                assert isinstance(child_memory, admission_records.MeasuredMemory)
                self.assertEqual(child_memory.anonymous_source,
                                 admission_records.ScopeSource(child, frozenset({scope_owner.pid})))
                self.assertEqual(evidence.scope_members[str(ci)], {scope_owner.pid, tree_owner.pid}
                                 if move else {scope_owner.pid})
                fixture.server.system_reader = FixedSystemReader(evidence)
                _ = fixture.run_pass()
                reply, = fixture.server.handle_request(wire.ViewRequest())
                assert isinstance(reply, wire.ViewReply)
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reply.reading)),
                      mock.patch.object(memory_feed, "PROC", fixture.proc.path)):
                    page = memory_feed.reading()
                self.assertEqual(page["ram"]["build_tools_bytes"], gib)

    def test_registered_and_unregistered_ci_jobs_count_once_without_margin_text(self) -> None:
        for registered, registered_use, unregistered_use, kept in (
                ((), 0, 6, 0), ((700001,), 2, 4, 6), ((700001, 700002), 6, 0, 10)):
            with self.subTest(registered=registered), AdmissionFixture() as fixture:
                fixture.configure(safety_gib=3)
                owners: list[wire.Owner] = []
                for pid, worker, used in ((700001, 700011, 2), (700002, 700012, 4)):
                    owner = fixture.fixture_owner(pid, str(pid))
                    owners.append(owner)
                    write_process(fixture.proc.path, worker)
                    _ = (fixture.proc.path / str(worker) / "comm").write_text("Runner.Worker\n")
                    write_process(fixture.proc.path, pid, used * admission_records.GIB, parent=worker)
                    _ = (fixture.proc.path / str(pid) / "comm").write_text("cargo\n")
                ci = Path(os.environ["BUILDLOG_CI_CGROUP"])
                write_scope(ci, members=(700011, 700001, 700012, 700002),
                    current=6 * admission_records.GIB, anonymous=6 * admission_records.GIB)
                for owner in owners:
                    if owner.pid in registered:
                        fixture.allow_next_start()
                        _ = only_admitted(fixture.server.handle_request(fixture.request(owner=owner)))
                fixture.free(20 * admission_records.GIB)
                _ = fixture.run_pass()
                reply, = fixture.server.handle_request(wire.ViewRequest())
                assert isinstance(reply, wire.ViewReply)
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reply.reading)):
                    page = memory_feed.reading()
                self.assertEqual(page["used"], registered_use)
                self.assertEqual(page["ram"]["build_tools_bytes"], unregistered_use * admission_records.GIB)
                self.assertEqual(page["cap"], 23)
                self.assertEqual(page["reserved"], kept)
                self.assertEqual(page["room"], 17 - kept)
                self.assertEqual(len(page["walk"]), len(registered))
                self.assertEqual(sum(row.get("queued", False) for row in page["walk"]), len(registered))
                text = memory_feed.page_json(page)
                self.assertNotIn("CI builds do not wait in the queue yet.", text)
                self.assertNotIn("CI keep-aside", text)

    def test_the_leftover_list_uses_the_queue_rule_and_keeps_all_scope_members(self) -> None:
        ended = leftover_step(45)
        memory = ended.measured
        assert isinstance(memory, admission_records.UnownedSliceMemory)
        activity = memory.activity
        assert isinstance(activity, ScopeProcesses)
        ended = replace(ended, measured=replace(memory, activity=replace(activity, count=2,
            members=(ScopeProcess(45, "python3"), ScopeProcess(46, "helper")))))
        command = self.root / "proc" / "45" / "cmdline"
        write_process(command.parent.parent, 45)
        _ = command.write_bytes(b"python3\0-u\0/fixture/check_rows.py\0")
        live = replace(ended, pid=60, measured=replace(memory,
            activity=replace(activity, run=LiveBuildRun(60, "live", 199_000))))
        compiler = replace(ended, pid=70, measured=admission_records.CompilerServiceMemory(admission_records.GIB, pid=70))
        service = replace(ended, pid=80, measured=replace(memory, job_state=IdleService()))
        reading = captured_reading(running=(ended, live, compiler, service))
        with (mock.patch.object(queue_view, "leftover_processes", wraps=queue_view.leftover_processes) as shared_rule,
              mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading))):
            page = memory_feed.reading()
        shared_rule.assert_called_once_with(reading.view.running)
        self.assertEqual(len(page["leftovers"]), 1)
        self.assertEqual(page["leftovers"][0]["members"], [
            {"pid": 45, "program": "check_rows.py"}, {"pid": 46, "program": "helper"}])
        for member in page["leftovers"][0]["members"]:
            self.assertIsInstance(member["program"], memory_feed.ProcessName)
        self.assertEqual(page["leftovers"][0]["age"], "45m")

    def test_an_unavailable_cap_keeps_rows_room_and_reason(self) -> None:
        reading = reservation_reading()
        room = reading.explanation.room
        assert isinstance(room, admission_records.MemoryRoom)
        hold = room.runs[0]
        missing_run = replace(hold.memory, use=admission_records.RunUseUnavailable("private memory.stat is missing"))
        for runs, reason in (
                (room.runs, ""),
                ((replace(hold, memory=missing_run), *room.runs[1:]),
                 f"Cap unavailable because memory use is unavailable for {missing_run.owner}: private memory.stat is missing")):
            with self.subTest(reason=reason):
                changed = replace(reading, explanation=replace(reading.explanation, room=replace(room, runs=runs)))
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(changed)):
                    page = memory_feed.reading()
                self.assertIsInstance(page["cap"], admission_records.CapUnavailable if reason else float)
                self.assertEqual(page["room"], room.room / admission_records.GIB)
                self.assertTrue(page["walk"])
                self.assertEqual(page["cap_text"], reason)

    def test_an_unavailable_run_use_keeps_its_named_reason(self) -> None:
        reading = reservation_reading()
        room = reading.explanation.room
        assert isinstance(room, admission_records.MemoryRoom)
        missing = admission_records.RunUseUnavailable("private memory.stat is missing")
        run = replace(room.runs[0], memory=replace(room.runs[0].memory, use=missing))
        room = replace(room, runs=(run,))
        reading = replace(reading, explanation=replace(reading.explanation, room=room))
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            page = memory_feed.reading()
        run_row = page["walk"][0]
        assert "used" in run_row
        self.assertEqual(run_row["used"], missing)
        self.assertIn("RunUseUnavailable", memory_feed.page_json(page))

    def test_one_report_call_supplies_top_costs(self) -> None:
        with (mock.patch.object(charts, "page_data", return_value=report_fixture()) as provider,
              mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(captured_reading()))):
            report = memory_feed.report_reading(7)
        provider.assert_called_once_with(7, n=3)
        assert isinstance(report, memory_feed.ReportSections)
        row = report.top[0]
        self.assertEqual((row["machine"], row["cause"], row["range"]), ("fixture", "Memory wait", [30 / 3600, 60 / 3600]))
        self.assertEqual(row["share"], "fixture nextest paid 75% of it.")
        self.assertEqual(row["action"], "Action: lower the memory peak of fixture nextest. It holds the most build memory: "
                                        + "12 GiB·h/day. Most runs peak at 3.0 GiB or less.")

    def test_an_unmeasured_day_sends_no_range_and_no_share(self) -> None:
        report = report_fixture()
        assert not isinstance(report.top.rows, charts.NoDataYet)
        row = replace(report.top.rows[0], share=cost_actions.NoShare.VALUE,
                      days=(charts.MeasuredCost(30), charts.CostUnavailable("1 applicable waits missing")))
        with mock.patch.object(charts, "page_data", return_value=replace(report, top=replace(report.top, rows=(row,)))):
            sections = memory_feed.report_reading(7)
        assert isinstance(sections, memory_feed.ReportSections)
        self.assertEqual((sections.top[0]["range"], sections.top[0]["share"]), ([], ""))

    def test_report_failures_keep_the_queue_reading(self) -> None:
        for failure in (charts.IndexUnavailable("private index is missing"),
                        conf.Unusable("private report configuration is invalid")):
            with self.subTest(failure=failure):
                provider = (mock.patch.object(charts, "page_data", side_effect=failure)
                            if isinstance(failure, Exception) else
                            mock.patch.object(charts, "page_data", return_value=failure))
                with (provider,
                      mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reservation_reading()))):
                    page = memory_feed.reading()
                    text = memory_feed.report_file(memory_feed.report_reading(7)).text
                self.assertTrue(page["walk"])
                self.assertIn(failure.reason if isinstance(failure, charts.IndexUnavailable) else str(failure), text)

    def test_an_empty_report_keeps_its_recent_window(self) -> None:
        with mock.patch.object(charts, "page_data", return_value=report_fixture(empty=True)):
            text = memory_feed.report_file(memory_feed.report_reading(7)).text
        self.assertIn("2026-11-05", text)
        self.assertIn("2026-11-08", text)

    def test_move_identity_uses_the_wait_owner_and_keeps_the_service_revision(self) -> None:
        base = with_wait_reason(captured_reading(), admission_records.NeedsMemory())
        step, = base.view.waiting
        step = replace(step, run=LiveBuildRun(900, "run-start", 1))
        member = admission_records.QueueMoveMember("fixture-wait")
        line = admission_records.QueueMoveLine("fixture-revision", (member,))
        row = gate.rank_waiter({"pid": step.pid, "since": step.since, "start_time": "wait-start",
                               "need": step.need, "move_id": member.row_id}, admission_records.NormalOrder())
        reading = replace(base, view=replace(base.view, waiting=(step,), move_line=line),
                          ordered=[(self.root / "fixture", row)])
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            payload = memory_feed.reading()
        rows = cast(list[dict[str, object]], payload["waiters"])
        self.assertEqual(payload.get("move_revision"), line.revision)
        self.assertEqual(rows[0].get("move"), member)
        self.assertEqual(rows[0]["pid"], 900)

        unnamed = replace(step, pid=201, step="", folder="", project="", run=NoLiveBuildRun())
        unnamed_member = admission_records.QueueMoveMember("unnamed-wait")
        unnamed_row = gate.rank_waiter({"pid": 201, "since": unnamed.since, "start_time": "unnamed-start",
            "need": unnamed.need, "move_id": unnamed_member.row_id}, admission_records.NormalOrder())
        complete = replace(line, members=(unnamed_member, *line.members))
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(replace(reading,
                               view=replace(reading.view, waiting=(unnamed, step), move_line=complete),
                               ordered=[(self.root / "unnamed", unnamed_row), *reading.ordered]))):
            named = memory_feed.reading()
        self.assertEqual(named.get("move_revision"), line.revision)
        self.assertEqual(named.get("move_line"), complete)
        shown, = named["waiters"]
        self.assertEqual(shown["name"], rows[0]["name"])
        self.assertEqual(shown.get("move"), member)
        self.assertEqual(shown.get("place"), 2)

        incomplete = replace(line, members=(*line.members, admission_records.QueueMoveMember("new-wait")))
        with mock.patch.object(queue_snapshot, "read_view_snapshot",
                               return_value=fixture_published_view(replace(reading, view=replace(reading.view, move_line=incomplete)))):
            stale = memory_feed.reading()
        self.assertNotIn("move_revision", stale)

    def test_aws_cost_feed_uses_saved_bills_and_box_time(self) -> None:
        _ = write_aws_cost_fixture(self.root)
        numeric_settings(account_fixture_path(self.root), {"cost_explorer_interval_seconds": "82800"})
        with (mock.patch.object(subprocess, "run", side_effect=AssertionError("AWS costs only read saved records")),
              mock.patch.object(subprocess, "Popen", side_effect=AssertionError("AWS costs only read saved records")),
              mock.patch.object(ledger.CostLedger, "launches", side_effect=AssertionError("the page read the whole journal"))):
            costs = aws_costs.read_saved_costs(AWS_COST_TIME)
            report = memory_feed.report_file(charts.IndexUnavailable("no index"), costs)
        self.assertEqual(cast(dict[str, object], json.loads(report.text))["aws_costs"], costs)
        self.assertEqual(costs["read_at"], AWS_COST_TIME - 43200)
        self.assertEqual(costs["next_read_at"], AWS_COST_TIME - 43200 + 82800)
        self.assertEqual(costs["records_start"], "2026-01-01")
        self.assertEqual(costs["price_day"], "2026-01-01")
        self.assertEqual(costs["today"], "2026-01-02")
        self.assertEqual(costs["limits"], {"day_usd": "20.00", "month_usd": "400.00"})
        today, billed = costs["days"]
        self.assertEqual(today["state"], "estimate")
        self.assertEqual(today["amount_usd"], "4.00")
        self.assertEqual(billed["state"], "final")
        self.assertEqual(billed["amount_usd"], "12.00")
        self.assertNotIn("estimate_before_usd", billed)
        self.assertEqual(billed["runs"], 3)
        self.assertEqual(billed["jobs"], [
            {"job": "test affected", "runs": 1, "cost_usd": "2.00", "per_run_usd": "2.00"},
            {"job": "integrate", "runs": 1, "cost_usd": "4.00", "per_run_usd": "4.00"},
            {"job": None, "runs": 1, "cost_usd": "2.00", "per_run_usd": "2.00"},
        ])
        self.assertEqual(billed["units"], [
            {"unit": "report", "runs": 1, "cost_usd": "2.00"},
            {"unit": "research", "runs": 1, "cost_usd": "4.00"},
            {"unit": None, "runs": 1, "cost_usd": "2.00"},
        ])
        self.assertEqual(billed["no_run_usd"], "4.00")
        self.assertEqual(billed["unrecorded_compute_usd"], "0.00")
        self.assertEqual(billed["runs_list"][0], {
            "id": "fixture-0", "start": AWS_COST_TIME - 43200 - 86400 + 60,
            "kind": "gate", "job": "integrate", "unit": "research", "seconds": 120, "cost_usd": "4.00",
            "region": "us-east-1", "zone": "us-east-1a", "machine": "m7a.8xlarge", "mode": "Spot",
        })
        self.assertIsNone(billed["runs_list"][1]["zone"])
        self.assertEqual(costs["kept"], {"month_usd": "53.00", "items": [
            {"name": "Hana data disk", "month_usd": "27.20"},
            {"name": "shared storage for AWS runs", "month_usd": "1.00"},
            {"name": "Other kept resources", "month_usd": "24.80"},
        ]})

    def test_aws_cost_feed_leaves_unrecorded_and_unknown_jobs_blank(self) -> None:
        for job in (GATE_JOB_NOT_RECORDED, None, StepJob("unknown"), StepJob("unrecorded")):
            with self.subTest(job=job), tempfile.TemporaryDirectory(dir=self.root) as folder:
                root = Path(folder)
                _ = write_aws_cost_fixture(root, first_job=job)
                with mock.patch.dict(os.environ, {
                    "CONF_DIR": str(root), "HOME": str(root),
                    "BUILD_TARGETS_STATE_DIR": str(root / "target-state"),
                }):
                    billed = aws_costs.read_saved_costs(AWS_COST_TIME)["days"][1]
                self.assertEqual(billed["runs_list"][0]["kind"], "gate")
                self.assertIsNone(billed["runs_list"][0]["job"])
                self.assertEqual(billed["jobs"], [
                    {"job": "test affected", "runs": 1, "cost_usd": "2.00", "per_run_usd": "2.00"},
                    {"job": None, "runs": 2, "cost_usd": "6.00", "per_run_usd": "3.00"},
                ])

    def test_aws_cost_feed_names_the_job_from_the_mode_when_the_row_has_no_gate_job(self) -> None:
        book = write_aws_cost_fixture(self.root, first_job=None)
        with (self.root / "build_steps.conf").open("a") as names:
            _ = names.write("names.test-all=test all\n")
        modes = {"fixture-0": "gate", "fixture-1": "gate", "fixture-2": "test-affected"}
        rows = [cast(dict[str, object], json.loads(line)) for line in book.launch_history_path.read_text().splitlines()]
        for row in rows:
            row["mode"] = modes[str(row["attempt"])]
            if row["attempt"] == "fixture-2":
                del row["gate_job"]
        _ = book.launch_history_path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        billed = aws_costs.read_saved_costs(AWS_COST_TIME)["days"][1]
        # fixture-1 keeps a gate_job that says the job is not recorded, so its mode does not name a job.
        self.assertEqual([(run["id"], run["job"]) for run in billed["runs_list"]],
                         [("fixture-0", "test all"), ("fixture-1", None), ("fixture-2", "test affected")])

    def test_builds_reads_all_days_when_cost_files_change_on_both_attempts(self) -> None:
        book = write_aws_cost_fixture(self.root)
        bill, = book.bill_paths()
        check = ledger.CostLedger.require_current_report_inputs
        checks = 0

        def change_bill(source: ledger.CostLedger, inputs: ledger.ReportDayInputs) -> None:
            nonlocal checks
            checks += 1
            with bill.open("a") as stream:
                _ = stream.write(" ")
            check(source, inputs)

        with mock.patch.object(ledger.CostLedger, "require_current_report_inputs", new=change_bill):
            actual = aws_costs.read_saved_costs(AWS_COST_TIME)
        self.assertEqual(checks, 2)
        self.assertEqual(actual["days"], aws_costs.read_saved_costs(AWS_COST_TIME)["days"])
        self.assertEqual(actual["days"][1]["amount_usd"], "12.00")

    def test_builds_reads_all_days_when_the_kept_report_is_unavailable(self) -> None:
        _ = write_aws_cost_fixture(self.root)
        with mock.patch.object(ledger.CostLedger, "kept_build_report",
                               side_effect=ledger.LedgerUnavailable("unavailable")) as kept:
            actual = aws_costs.read_saved_costs(AWS_COST_TIME)
        kept.assert_called_once()
        self.assertEqual(actual["days"], aws_costs.read_saved_costs(AWS_COST_TIME)["days"])

    def test_aws_cost_feed_uses_the_same_day_amount_as_the_guard(self) -> None:
        book = write_aws_cost_fixture(self.root)
        settings = aws_config.read_settings(account_fixture_path(self.root))
        state = book.priced_snapshot(AWS_COST_TIME)
        guard = ledger.gate_spend_days(state, settings, book.read_bills(), AWS_COST_TIME, reserve=True)
        daily, _ = ledger.spending_periods(tuple(charge for day in guard for charge in day.intervals),
                                           settings.accounting_zone)
        actual = aws_costs.read_saved_costs(AWS_COST_TIME)
        billed = next(row for row in actual["days"] if row["day"] == "2026-01-01")
        self.assertEqual(billed["amount_usd"], f'{daily[billed["day"]]:.2f}')
        self.assertEqual(billed["amount_usd"], "12.00")

    def test_aws_cost_feed_excludes_the_query_fee_from_the_billed_amount(self) -> None:
        book = write_aws_cost_fixture(self.root)
        bill, = book.read_bills()
        with book.transaction() as state:
            state.reconciliations.append(ledger.CostReconciliation(
                bill.at, bill.period_start, bill.period_end, bill.actual_usd, "Cost Explorer", Decimal("0.01")))
        settings = aws_config.read_settings(account_fixture_path(self.root))
        priced = book.priced_snapshot(AWS_COST_TIME)
        days = ledger.gate_spend_days(priced, settings, (bill,), AWS_COST_TIME)
        self.assertEqual(aws_costs.daily_charge_totals(days, settings.accounting_zone)[bill.day], Decimal("12.01"))
        billed = next(row for row in aws_costs.read_saved_costs(AWS_COST_TIME)["days"] if row["day"] == bill.day)
        self.assertEqual(billed["amount_usd"], "12.00")
        self.assertEqual(billed["no_run_usd"], "4.00")

    def test_aws_cost_feed_separates_compute_without_a_run_from_other_costs(self) -> None:
        book = write_aws_cost_fixture(self.root)
        bill, = book.read_bills()
        unmatched = ledger.UsageTypeCost("USE2-SpotUsage:m7a.8xlarge", Decimal("4.24"), Decimal(1), "Hrs")
        bill = replace(bill, actual_usd=bill.actual_usd + unmatched.usd, usage_types=(*bill.usage_types, unmatched))
        bill_path, = book.bill_paths()
        _ = bill_path.write_text(json.dumps(ledger.charge_record(bill)))
        billed = aws_costs.read_saved_costs(AWS_COST_TIME)["days"][1]
        self.assertEqual(billed["amount_usd"], "16.24")
        self.assertEqual(billed["unrecorded_compute_usd"], "4.24")
        self.assertEqual(billed["no_run_usd"], "4.00")

    def test_aws_cost_feed_does_not_copy_private_fields_or_unit_identifiers(self) -> None:
        joined = "research" + PRIVATE_AWS_FIELDS["instance_id"] + "report"
        book = write_aws_cost_fixture(self.root, unknown_unit=joined)
        report = memory_feed.report_file(charts.IndexUnavailable("no index"), aws_costs.read_saved_costs(AWS_COST_TIME))
        for field, value in {**PRIVATE_AWS_FIELDS, "joined unit": joined}.items():
            with self.subTest(field=field):
                self.assertIn(value, book.launch_history_path.read_text())
                self.assertNotIn(value, report.text)
                self.assertNotIn(json.dumps(field), report.text)
                self.assertEqual(aws_costs.recorded_unit(value), "")

    def test_aws_cost_feed_keeps_the_caps_when_evidence_is_missing(self) -> None:
        install_cost_settings(account_fixture_path(self.root))
        actual = aws_costs.read_saved_costs(AWS_COST_TIME)
        self.assertEqual(actual, {**aws_costs.empty_costs(AWS_COST_TIME), "limits": {
            "day_usd": "20.00", "month_usd": "400.00"}})

        book = write_aws_cost_fixture(self.root)
        book.path.unlink()
        actual = aws_costs.read_saved_costs(AWS_COST_TIME + 86400)
        self.assertIsNone(actual["kept"])
        self.assertIsNone(actual["read_at"])
        self.assertEqual([(row["day"], row["state"], row["amount_usd"]) for row in actual["days"]], [
            ("2026-01-03", "none", None), ("2026-01-02", "none", None), ("2026-01-01", "final", "12.00"),
        ])

    def test_aws_cost_feed_counts_zero_and_subcent_aws_bills(self) -> None:
        instant = int(datetime(2026, 1, 4, 12, tzinfo=UTC).timestamp())
        book = write_aws_cost_fixture(self.root, instant=instant)
        bill, = book.read_bills()
        for day, value in (("2026-01-01", Decimal(0)), ("2026-01-02", Decimal("0.00004"))):
            start, end = ledger.period_bounds(date.fromisoformat(day), ZoneInfo("UTC"))
            earlier = replace(bill, day=day, at=end, period_start=start, period_end=end, actual_usd=value,
                              usage_types=(), provisional=True)
            _ = (book.directory / "charges" / (day + ".json")).write_text(json.dumps(ledger.charge_record(earlier)))
        actual = aws_costs.read_saved_costs(instant)
        self.assertEqual([(row["day"], row["state"], row["amount_usd"]) for row in actual["days"]], [
            ("2026-01-04", "estimate", "4.00"), ("2026-01-03", "final", "12.00"),
            ("2026-01-02", "billed", "0.00"), ("2026-01-01", "billed", "0.00"),
        ])

    def test_aws_cost_feed_splits_open_box_time_at_utc_midnight(self) -> None:
        midnight = int(datetime(2026, 1, 5, tzinfo=UTC).timestamp())
        instant = midnight + 1800
        book = write_aws_cost_fixture(self.root, instant=midnight - 1800)
        with book.transaction() as state:
            state.gate_reservations.append(ledger.GateReservation(
                "crossing-midnight", midnight - 1800, midnight + 3600, Decimal(8), Decimal(0),
                state=ledger.GateRunning("i-fixture"), instance_type="m7a.8xlarge", region="us-east-1"))
        actual = aws_costs.read_saved_costs(instant)
        today, yesterday = actual["days"][:2]
        for row in (today, yesterday):
            self.assertEqual(row["state"], "estimate")
            self.assertEqual(row["amount_usd"], "8.00")
            self.assertEqual(row["no_run_usd"], "4.00")
            self.assertEqual(row["runs_list"], [
                {"id": "crossing-midnight", "start": midnight - 1800, "kind": "gate", "job": None, "unit": None,
                 "seconds": 1800, "cost_usd": "4.00",
                 "region": "us-east-1", "zone": None, "machine": "m7a.8xlarge", "mode": "Spot"}
            ])

    def test_aws_cost_feed_names_the_user_zone_and_the_failed_read(self) -> None:
        book = write_aws_cost_fixture(self.root)
        read_at = int(datetime(2026, 1, 2, tzinfo=UTC).timestamp())

        def refused(at: int, code: str, operation: str) -> dict[str, object]:
            return {"time": at, "attempt": f"refused-{at}", "result": "fallback", "error_code": code,
                    "reason": f"aws: [ERROR]: An error occurred ({code}) when calling the {operation} "
                              + "operation: The security token included in the request is invalid."}

        with book.launch_history_path.open("a") as history:
            for row in (refused(read_at - 60, "Throttling", "GetCostAndUsage"),
                        refused(read_at + 60, "UnrecognizedClientException", "GetCostAndUsage"),
                        refused(read_at + 120, "Blocked", "RunInstances")):
                _ = history.write(json.dumps(row) + "\n")
        with mock.patch.dict(os.environ, {"USER_ZONE": "America/Los_Angeles"}):
            actual = aws_costs.read_saved_costs(AWS_COST_TIME)
        self.assertEqual((actual["zone"], actual["read_at"], actual["read_error"]),
                         ("America/Los_Angeles", read_at, "AWS refuses the key"))
        self.assertEqual(aws_costs.read_error([refused(read_at + 60, "Throttling", "GetCostAndUsage")], read_at),
                         "AWS refuses the read (Throttling)")
        self.assertIsNone(aws_costs.read_error([refused(read_at - 60, "Throttling", "GetCostAndUsage")], read_at))

    def test_aws_cost_feed_keeps_bill_days_in_utc(self) -> None:
        instant = int(datetime(2026, 2, 1, 2, tzinfo=UTC).timestamp())
        _ = write_aws_cost_fixture(self.root, instant=instant)
        text_setting(account_fixture_path(self.root), "accounting_zone", "America/New_York")
        actual = aws_costs.read_saved_costs(instant)
        self.assertEqual([(row["day"], row["state"], row["amount_usd"]) for row in actual["days"]], [
            ("2026-02-01", "estimate", "4.00"), ("2026-01-31", "final", "12.00"),
        ])

    def test_the_json_boundary_preserves_named_missing_states(self) -> None:
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(captured_reading())):
            payload = memory_feed.reading()
        payload["cap"] = admission_records.CapUnavailable(())
        page = cast(dict[str, object], json.loads(memory_feed.page_json(payload)))
        self.assertEqual(page["cap"], {"kind": "CapUnavailable", "runs": []})
        self.assertIn("PressureNotRecorded", json.dumps(page["psi"]))
