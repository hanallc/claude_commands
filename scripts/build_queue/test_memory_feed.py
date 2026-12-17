"""Check feed configuration and publication with private queue readings."""
from __future__ import annotations

from scripts.build_queue import admission_state
from scripts.build_targets import execution_transport
from scripts.copies import remote_copy_records
from scripts.production import list_destination
from scripts.production import list_records
from scripts.review_links.browser_test_support import Chrome, assert_status_states, chrome_page_dom, shared_chrome
from scripts.build_queue import admission_alerts
from scripts.build_queue import admission_records, admission_service, execution_identity, limits_view, placement, queue_evidence, queue_wait
from scripts.build_queue.remote_use import BoxCpu, CpuNotReported, NOT_READ, PidNotReported, RemoteUse, UnknownUse
from scripts.build_queue import snapshot_codec as codec
from scripts.build_queue.test_queue_view import with_converted_executions

import ctypes
import functools
import gc
import weakref
import json
import io
from html import unescape
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from http.client import HTTPConnection
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from typing import IO, ClassVar, Literal, TypedDict, cast, override
from unittest import mock
from zoneinfo import ZoneInfo

from scripts.accounts import outage_alerts
from scripts.aws_target import gpu_trial_records
from scripts.aws_target import aws_cli, config as aws_config, gate_dispatch, ledger
from scripts.aws_target.daily_limit import OUTSIDE_DAILY_LIMIT_FLAG
from scripts.aws_target.ledger_test_support import account_fixture_path, install_cost_settings, numeric_settings, text_setting
from scripts.build_hold import build_hold
from scripts.build_hold.build_hold_test_support import fixture_hold_words
from scripts.build_hold.owning_session import NoOwningSession
from scripts.buildlog import aws_costs, charts, cost_actions, costs, index, machine_facts, memory, parse, store
from scripts.buildlog.mac_idle_test_support import UNRECORDED_WORDS, write_idle_alert, write_idle_config, write_live_mac_state
from scripts.build_queue import admission_client, admission_protocol as wire, cloud_progress, memory_feed, person_actions, step_estimator, progress_profile, queue_lines, queue_view, queue_snapshot, target_availability
from scripts.build_queue.admission_wire import ReservedCloudSlot
from scripts.build_queue import kill_action, memory_trace, rustc_cpu, scheduled_runs
from scripts.build_queue.memory_files import PAGE_NAME, PAGE_SOURCE
from scripts.build_queue.test_program_memory_feed import TRACE_POLICY
from scripts.build_queue.test_scheduled_runs import READ_AT, SYNC, TimerFixture
from scripts.build_queue.test_queue_view import cloud_reading
from scripts.build_queue.queue_wait import NoNamedStep, recorded_step
from scripts.build_queue.test_target_availability import MAC, NATEDEV, snapshot
from scripts.build_targets import build_targets, target_config, targets
from scripts.build_queue.queue_view import refresh_mac_builds
from scripts.build_queue.admission_test_support import (
    AdmissionFixture, FixedSystemReader, NOW as ADMISSION_NOW, only_admitted, publish_fixture_view, wait_reply,
)
from scripts.build_queue.queue_fixture import ci_step, fixture_reservation, write_process, write_scope
from scripts.build_queue.scope_activity import (RunningServiceJob, IdleService, LiveBuildRun, NoLiveBuildRun, NotServiceSlice,
                                                ScopeProcess, ScopeProcesses)
from scripts.herdr import pane_reader
from scripts.herdr.place import HerdrPlace
from scripts.lint import test_memory_admit as memory_tests
from scripts.lint.memory_test_support import write_pressure_reading
from scripts.mac_test import mac_cpu
from scripts.lib import atomic_file, build_folders, conf, process_start, test_hang_guard, waits
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lib.build_copies_test_support import write_private_build_roots
from scripts.lib.process_group import run_process_group, send_process_group, stop_process_group
from scripts.lib.socket_test_support import browser_socket_environment
from scripts.review_links import console_theme, page_frame, review_link, test_page_frame, test_serve
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, HAND_MADE, GateJobNotRecorded, StepJob
from scripts.lib.proc_text import read_proc_text
from scripts.lib.build_steps import OTHER_COMMAND, RECORDED_STEP_NAMES, RECORDED_VERBS, StepNames, command_job, live_process_arguments, read_step_names
from scripts.message import sessions, unit_labels
from scripts.production import hold_words, land_queue, land_runs, merge_bisect, merge_checkpoint, merge_group_record, record_store, staff, the_list
from scripts.production.staff_test_support import duty_holder_fixture, fixture_member, fixture_runtime_id, isolated_staff_file
from scripts.production.gate import SuiteMode
from scripts.review_links import item_links, staff_names
from scripts.lint import memory_admit as gate
from scripts.lint.memory_test_support import admission_policy_fixture, write_config_fixture
from scripts.mac_test.claim_state import WHOLE_MAC, RepositoryScope
from scripts.message.session_send_test_support import forbid_real_sender


def setUpModule() -> None:
    forbid_real_sender()


class _MergeFeedRows(TypedDict):
    walk: list[dict[str, object]]
    waiters: list[dict[str, object]]


REQUEST_TOKEN_DUMP = memory_feed.request_token_dump
STEVIE_OUTPUT = memory_feed.stevie_output
STEVE_JOURNAL = memory_feed.steve_journal
SCHEDULE_REFRESH = scheduled_runs.ScheduledRuns.refresh
FIXTURE_GUEST_REPORT_SECONDS = 2
FIXTURE_GUEST_START_LIMIT = execution_transport.MAC_LINUX_TRANSFER_ALLOWANCE_SECONDS + FIXTURE_GUEST_REPORT_SECONDS
FIXTURE_GUEST_CPU_NOT_REPORTED = CpuNotReported()
UNIT_LABELS_FOR = unit_labels.unit_labels_for
STEVIE = Path("/fixture/bin/stevie")
FIXTURE_MACHINE = "fixture"


def needs_all_page_proof_views(repo: Path) -> bool:
    """Use all views when the checkout lease shows nightly work."""
    try:
        lease = cast(object, json.loads(build_folders.lease_path(repo).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return False
    return isinstance(lease, dict) and cast(dict[str, object], lease).get("work") == "test-nightly"


@functools.cache
def node_executable() -> str:
    """Find node once for the module. Each glob of /nix/store costs about 15 ms of CPU."""
    return shutil.which("node") or str(next(Path("/nix/store").glob("*nodejs*/bin/node")))


class FeedStopped(Exception):
    """The fixture stops the feed after its recorded cycles."""


AWS_COST_TIME = int(datetime(2026, 1, 2, 12, tzinfo=UTC).timestamp())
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


def captured_reading(*, running: tuple[admission_records.RunningStep, ...] = (),
                     host: admission_records.HostMemory | None = None) -> admission_records.QueueRead:
    host = host or admission_records.HostMemory(30 * admission_records.GIB, 60 * admission_records.GIB)
    inputs = admission_records.QueueInputs([], running, (), host,
        admission_records.NO_PRESSURE_HOLD, admission_records.ReadyToStart(), 200_000)
    return gate.queue_read_from(inputs, admission_policy_fixture())


def with_queue_priority(reading: admission_records.QueueRead, units: tuple[str, ...] = ("research",)
                        ) -> admission_records.QueueRead:
    """Add a private user priority to the reading."""
    priority = admission_records.QueuePriority(tuple({"kind": "UnitPriorityEntry", "unit": unit, "why": "the user's bump",
        "set_at": reading.explanation.now, "set_by": "fixture-user"} for unit in units))
    return replace(reading, explanation=replace(reading.explanation, priority=priority))


def queued_reading(reading: admission_records.QueueRead, units: tuple[str, ...]) -> admission_records.QueueRead:
    """Supply an ordered queue with repeated units and an older normal step."""
    waiting = tuple(admission_records.WaitingStep(200 + index, f"wait-{index}", unit, "nextest",
        f"/fixture/{unit}", 100 - index * 10, admission_records.GIB, admission_records.NeedsMemory(), unit=unit)
        for index, unit in enumerate(("research", "research", "cables", "normal")))
    current = replace(reading, view=replace(reading.view, waiting=waiting))
    return with_queue_priority(current, units) if units else current


def report_fixture(*, empty: bool = False) -> charts.PageData:
    end = datetime(2026, 11, 8, tzinfo=UTC)
    rows = charts.NoDataYet.VALUE if empty else (charts.TopCost("fixture", "Memory wait",
        charts.MeasuredCost(120), charts.WindowDiffers(charts.MeasuredCost(240)),
        (charts.MeasuredCost(30), charts.MeasuredCost(60), charts.MeasuredCost(30)),
        cost_actions.LargestShare(costs.StepKind("fixture", "nextest"), 0.75),
        cost_actions.LowerMemoryPeak(costs.StepKind("fixture", "nextest"), 12.4, 3 << 30)),)
    return charts.PageData(charts.TopCosts(end - timedelta(days=3), end, 3, rows))


def reservation_reading(*, project: str = "fixture-project") -> admission_records.QueueRead:
    reservation = memory_tests.ProgressKeepAsideTests.reservation("nextest")
    memory = admission_records.MeasuredMemory(2 * admission_records.GIB, anonymous=admission_records.AnonymousRunUse(admission_records.GIB))
    inputs = memory_tests.ProgressKeepAsideTests.inputs((reservation,), (memory,))
    inputs = replace(inputs, running=(replace(inputs.running[0], project=project),))
    return gate.queue_read_from(inputs, admission_policy_fixture())


def with_wait_reason(reading: admission_records.QueueRead, reason: admission_records.WaitReason) -> admission_records.QueueRead:
    waiter = admission_records.WaitingStep(200, "fixture", "fixture", "nextest", "/fixture", 10,
                              admission_records.GIB, reason, project="fixture-project")
    return replace(reading, view=replace(reading.view, waiting=(waiter,)))


@dataclass(frozen=True)
class GatePlacementWaiter(admission_records.WaitingStep):
    placement_candidates: tuple[placement.CandidateEligibility, ...] = ()


@dataclass(frozen=True)
class GatePlacementStep(admission_records.RunningStep):
    placement_candidates: tuple[placement.CandidateEligibility, ...] = ()


def gate_candidates(guest: placement.HostEligibility) -> tuple[placement.CandidateEligibility, ...]:
    scope = RepositoryScope("claude_commands")
    return (
        placement.CandidateEligibility(placement.PlacementDestination("local", "natedev", "natedev", scope),
                                       placement.AllowedHost()),
        placement.CandidateEligibility(placement.PlacementDestination("mac", "mac-linux", "guest", scope), guest),
        placement.CandidateEligibility(placement.PlacementDestination("scaler", "hana-gpu", "aws", scope),
                                       placement.AllowedHost()),
    )


def leftover_step(minutes: int, *, small: bool = False, members: tuple[ScopeProcess, ...] = ()) -> admission_records.RunningStep:
    started_at = 200_000 - minutes * 60
    activity = ScopeProcesses(len(members) or 1, "fixture", "fixture", "/fixture", "python3", started_at,
                              True, NoLiveBuildRun(), members=members)
    memory = admission_records.UnownedSliceMemory(admission_records.GIB // 4 if small else admission_records.GIB,
        owner=f"leftover-{minutes}", activity=activity, pid=minutes)
    return admission_records.RunningStep("fixture", "fixture", f"leftover-{minutes}", "/fixture", 0,
                            memory, pid=minutes, started_at=started_at)


def fixture_published_view(reading: admission_records.QueueRead) -> queue_snapshot.PublishedView:
    return queue_snapshot.PublishedView(reading.explanation.now, reading.explanation.now, reading)


def write_outside_queue_fixture(root: Path, *, siblings: tuple[int, ...] = ()) -> staff.StaffSnapshot:
    """Write process trees and staff for a private CPU time reading."""
    write_session_retries_fixture(root)
    _ = write_config_fixture(root / "test_times.conf",
        "[direct_test]\n# whole: 1..\ndirect_test.time_limit_seconds=120\n")
    runner = staff.StaffRow(staff.StaffId("builds"), "showrunner", "builds", staff.StaffRoot(),
                            current_session=staff.StaffId(fixture_runtime_id("runner-session")))
    director = staff.StaffRow(staff.StaffId("queue"), "unit", "queue", staff.ReportsTo(runner.id),
                              current_session=staff.StaffId("director-session"))
    worker = staff.StaffRow(staff.StaffId("test-worker"), "worker", "test", staff.ReportsTo(director.id),
                            current_session=staff.StaffId(fixture_runtime_id("worker-session")))
    scope = Path("user/app.slice/app-agents.slice/run-p8100.scope")
    ticks = os.sysconf("SC_CLK_TCK")
    for pid, state, parent, argv, cpu in (
        (8100, "S", 1, "/bin/bash\0--login\0--norc", (200, 0, 0, 0)),
        (8101, "S", 8100, f"/bin/codex\0resume\0{worker.current_session}", (200, 0, 0, 0)),
        (8102, "S", 8101, "/bin/python3\0/fixture/scripts/production/gate.py\0--affected", (41, 17, 23, 7)),
        (8103, "Z", 8105, "", (35, 13, 0, 0)),
        (8104, "S", 8101, "/bin/rustc", (80, 40, 0, 0)),
        (8105, "S", 8102, "/bin/python3", (44, 4, 0, 0)),
        (8107, "S", 8101, "/bin/pytest", (19, 0, 0, 0)),
        *((pid, "S", 8101, "/bin/pytest", (121, 0, 0, 0)) for pid in siblings),
    ):
        process = root / "proc" / str(pid)
        write_process(process.parent, pid, parent=parent)
        started = "8106" if pid == 8103 else str(pid)
        fields = [state, str(parent), *(["0"] * 9), *(str(value * ticks) for value in cpu), *(["0"] * 4), started]
        _ = (process / "stat").write_text(f"{pid} (fixture ) command) {' '.join(fields)}\n")
        _ = (process / "cmdline").write_text(argv + "\0")
        _ = (process / "cgroup").write_text(f"0::/{scope}\n")
        _ = (process / "environ").write_text("")
    _ = (root / "proc/8102/environ").write_text("BUILDLOG_OWNER_STAFF_ID=builds\0")
    write_scope(root / "cgroup" / scope, members=(8100, 8101, 8102, 8104, 8105, 8107, *siblings))
    write_scope(root / "cgroup/user/builds.slice")
    return staff.StaffSnapshot((runner, director, worker))


def set_outside_cpu(root: Path, pid: int, cpu: tuple[int, int, int, int], *, parent: int | None = None) -> None:
    stat = root / "proc" / str(pid) / "stat"
    prefix, fields = stat.read_text().rsplit(") ", 1)
    values = fields.split()
    if parent is not None:
        values[1] = str(parent)
    ticks = os.sysconf("SC_CLK_TCK")
    values[11:15] = [str(value * ticks) for value in cpu]
    _ = stat.write_text(f"{prefix}) {' '.join(values)}\n")


def set_outside_launcher(root: Path) -> None:
    _ = (root / "proc/8100/cmdline").write_text("/bin/python3\0/fixture/scripts/lib/relaunch.py\0run\0")
    set_outside_cpu(root, 8100, (9000, 0, 50000, 0))
    set_outside_cpu(root, 8102, (41, 17, 23, 7), parent=8101)


def write_outside_detached_fixture(root: Path) -> Path:
    scope = root / "cgroup/user/builds.slice/builds-detached.slice/detached-fixture.scope"
    proc = root / "proc"
    pid = 8112
    write_process(proc, 8111)
    _ = (proc / "8111/cmdline").write_text(f"/bin/codex\0resume\0{fixture_runtime_id('runner-session')}\0")
    _ = (proc / "8111/environ").write_text("")
    write_process(proc, pid, parent=8111)
    _ = (proc / str(pid) / "cmdline").write_text("/bin/python3\0/fixture/verify_cache_test.py\0")
    _ = (proc / str(pid) / "cgroup").write_text(f"0::/{scope.relative_to(root / 'cgroup')}\n")
    _ = (proc / str(pid) / "environ").write_text("BUILDLOG_OWNER_STAFF_ID=builds\0")
    runner = 8113
    write_process(proc, runner, parent=pid)
    _ = (proc / str(runner) / "cmdline").write_text("/bin/python3\0-m\0unittest\0test_verify_cache\0")
    _ = (proc / str(runner) / "cgroup").write_text(f"0::/{scope.relative_to(root / 'cgroup')}\n")
    write_scope(scope, members=(pid, runner))
    _ = (scope / "cpu.stat").write_text("usage_usec 151500000\n")
    return scope


def outside_queue_fixture_groups(root: Path) -> dict[str, str]:
    return {"BUILDLOG_USER_CGROUP": str(root / "cgroup/user"),
            "BUILDLOG_BUILDS_CGROUP": str(root / "cgroup/user/builds.slice"),
            "HERDR_PROC": str(root / "proc")}


class MemoryFeedTests(unittest.TestCase):
    root: Path = Path()
    output: Path = Path()
    configuration: Path = Path()

    @functools.cached_property
    def merge_archive(self) -> memory_feed.MergeArchive:
        return memory_feed.MergeArchive()

    def test_outside_queue_counts_only_the_live_command_below_the_launcher(self) -> None:
        owners = memory_feed.FeedStaff(write_outside_queue_fixture(self.root))
        set_outside_launcher(self.root)
        set_outside_cpu(self.root, 8103, (11000, 0, 0, 0))
        set_outside_cpu(self.root, 8105, (44, 4, 6000, 0))
        set_outside_cpu(self.root, 8101, (22000, 0, 0, 0))
        scope = self.root / "cgroup/user/app.slice/app-agents.slice/run-p8100.scope"
        write_scope(scope, members=(8100, 8101, 8102, 8103, 8104, 8105, 8107))
        inputs = captured_reading().explanation.decided_from
        with mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)):
            for script in ("relaunch.py", "start_session.py"):
                with self.subTest(script=script):
                    _ = (self.root / "proc/8100/cmdline").write_text(f"/bin/python3\0/fixture/{script}\0")
                    row, = memory_feed.outside_queue_processes(inputs, owners)
                    self.assertEqual((row["pid"], row["command"], row["cpu_seconds"]), (8102, "gate.py", 136.0))

    def test_outside_queue_is_empty_for_a_launcher_and_its_agent(self) -> None:
        owners = memory_feed.FeedStaff(write_outside_queue_fixture(self.root))
        set_outside_launcher(self.root)
        scope = self.root / "cgroup/user/app.slice/app-agents.slice/run-p8100.scope"
        write_scope(scope, members=(8100, 8101))
        with mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)):
            self.assertEqual(memory_feed.outside_queue_processes(captured_reading().explanation.decided_from, owners), [])

    def outside_verify_fixture(self, *, detached: bool = False) -> tuple[staff.StaffSnapshot, admission_records.RunningStep]:
        members = write_outside_queue_fixture(self.root)
        user = self.root / "cgroup/user"
        agent = user / "app.slice/app-agents.slice/run-p8100.scope"
        scope = agent
        if detached:
            scope = (user / "builds.slice/builds-detached.slice/builds-detached-20261125T10310726128505358.slice"
                     / "detached-detect-20261125T103107-2612850-5358.scope")
            write_scope(agent, members=(8100, 8101))
            write_scope(scope, members=(8102, 8105))
            _ = (scope / "cpu.stat").write_text("usage_usec 151500000\n")
        else:
            write_scope(agent, members=(8100, 8101, 8102, 8105))
        proc = self.root / "proc"
        _ = (proc / "8102/cmdline").write_text("/bin/bash\0/fixture/verify.sh\0test\0hana\0")
        _ = (proc / "8105/cmdline").write_text("/bin/python3\0/fixture/scripts/mac_test/offload.py\0run\0")
        for pid in (8102, 8105):
            _ = (proc / str(pid) / "cgroup").write_text(f"0::/{scope.relative_to(self.root / 'cgroup')}\n")
        step = leftover_step(0)
        return members, replace(step, step="between steps", pid=8102, run=LiveBuildRun(8102, "8102", step.started_at))

    def test_outside_queue_excludes_a_detached_verify_between_steps(self) -> None:
        members, step = self.outside_verify_fixture(detached=True)
        self.assertFalse(gate.running_has_reservation(step))
        inputs = captured_reading(running=(step,)).explanation.decided_from
        with mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)):
            self.assertEqual(memory_feed.outside_queue_processes(inputs, memory_feed.FeedStaff(members), for_table=True), [])

    def test_outside_queue_excludes_an_agent_verify_between_steps(self) -> None:
        members, step = self.outside_verify_fixture()
        reading = captured_reading(running=(step,))
        with (mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)),
              mock.patch.object(admission_client, "view", return_value=reading),
              mock.patch.object(staff, "snapshot", return_value=members),
              mock.patch.object(memory_feed, "host_name", return_value="natedev"),
              mock.patch.object(kill_action, "outside_stop_route", return_value=kill_action.OutsideCommandTree())):
            self.assertEqual(memory_feed.live_outside_kill_targets(), {})
            self.assertEqual(memory_feed.outside_queue_processes(memory_feed.outside_queue_inputs(reading),
                             memory_feed.FeedStaff(members), for_table=True), [])

    def test_outside_queue_keeps_a_reused_pid_from_a_running_record(self) -> None:
        members, step = self.outside_verify_fixture()
        stale = replace(step, run=LiveBuildRun(8102, "8100", 0), started_at=0)
        inputs = captured_reading(running=(stale,)).explanation.decided_from
        with mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)):
            rows = memory_feed.outside_queue_processes(inputs, memory_feed.FeedStaff(members), for_table=True)
        self.assertEqual([(row["pid"], row["command"]) for row in rows], [(8102, "verify.sh")])

    def test_outside_queue_keeps_a_running_pid_without_a_recorded_start(self) -> None:
        members, step = self.outside_verify_fixture()
        _ = (self.root / "proc/stat").write_text("btime 190000\n")
        inputs = captured_reading(running=(replace(step, run=NoLiveBuildRun()),)).explanation.decided_from
        with mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)):
            rows = memory_feed.outside_queue_processes(inputs, memory_feed.FeedStaff(members), for_table=True)
        self.assertEqual([(row["pid"], row["command"]) for row in rows], [(8102, "verify.sh")])

    def test_outside_cpu_limit_counts_cpu_reaped_by_a_live_child(self) -> None:
        owners = memory_feed.FeedStaff(write_outside_queue_fixture(self.root))
        set_outside_launcher(self.root)
        set_outside_cpu(self.root, 8102, (60, 0, 0, 0), parent=8101)
        set_outside_cpu(self.root, 8105, (30, 0, 40, 0))
        (self.root / "proc/8103/stat").unlink()
        inputs = captured_reading().explanation.decided_from
        with mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)):
            row, = memory_feed.outside_queue_processes(inputs, owners, for_table=True)
            self.assertEqual((row["pid"], row["cpu_seconds"]), (8102, 90.0))
            set_outside_cpu(self.root, 8105, (30, 0, 30, 0))
            self.assertEqual(memory_feed.outside_queue_processes(inputs, owners, for_table=True), [])

    def test_outside_cpu_limit_counts_unreaped_zombie_cpu(self) -> None:
        owners = memory_feed.FeedStaff(write_outside_queue_fixture(self.root))
        set_outside_launcher(self.root)
        set_outside_cpu(self.root, 8102, (60, 0, 0, 0))
        set_outside_cpu(self.root, 8105, (30, 0, 0, 0))
        set_outside_cpu(self.root, 8103, (40, 0, 0, 0))
        inputs = captured_reading().explanation.decided_from
        cpu = memory_feed.OutsideCpuReadings()
        with mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)):
            row, = memory_feed.outside_queue_processes(inputs, owners, cpu, sampled_at=10.0, for_table=True)
            self.assertEqual((row["pid"], row["cpu_seconds"], row["current_cpu"]), (8102, 90.0, None))
            (self.root / "proc/8103/stat").unlink()
            set_outside_cpu(self.root, 8105, (30, 0, 40, 0))
            row, = memory_feed.outside_queue_processes(inputs, owners, cpu, sampled_at=14.0, for_table=True)
            self.assertEqual((row["pid"], row["cpu_seconds"], row["current_cpu"]), (8102, 90.0, 0.0))

    def test_outside_cpu_limit_counts_live_cpu_outside_the_scope(self) -> None:
        owners = memory_feed.FeedStaff(write_outside_queue_fixture(self.root))
        set_outside_launcher(self.root)
        set_outside_cpu(self.root, 8102, (90, 0, 0, 0))
        set_outside_cpu(self.root, 8105, (40, 0, 0, 0))
        (self.root / "proc/8103/stat").unlink()
        _ = (self.root / "proc/8105/cgroup").write_text("0::/user/app.slice/other.scope\n")
        scope = self.root / "cgroup/user/app.slice/app-agents.slice/run-p8100.scope"
        write_scope(scope, members=(8100, 8101, 8102, 8104, 8107))
        inputs = captured_reading().explanation.decided_from
        with mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)):
            row, = memory_feed.outside_queue_processes(inputs, owners, for_table=True)
            self.assertEqual((row["pid"], row["cpu_seconds"]), (8102, 130.0))

    def test_outside_queue_counts_a_child_in_a_second_agent_scope_once(self) -> None:
        owners = memory_feed.FeedStaff(write_outside_queue_fixture(self.root))
        set_outside_launcher(self.root)
        set_outside_cpu(self.root, 8102, (90, 0, 0, 0))
        set_outside_cpu(self.root, 8105, (130, 0, 0, 0))
        (self.root / "proc/8103/stat").unlink()
        agents = self.root / "cgroup/user/app.slice/app-agents.slice"
        write_scope(agents / "run-p8100.scope", members=(8100, 8101, 8102, 8104, 8107))
        second = agents / "earlier.scope"
        write_scope(second, members=(8105,))
        _ = (self.root / "proc/8105/cgroup").write_text(f"0::/{second.relative_to(self.root / 'cgroup')}\n")
        inputs = captured_reading().explanation.decided_from
        with mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)):
            rows = memory_feed.outside_queue_processes(inputs, owners, for_table=True)
        self.assertEqual([(row["pid"], row["cpu_seconds"]) for row in rows], [(8102, 220.0)])

    def test_outside_queue_shows_current_cpu_for_agent_and_detached_commands(self) -> None:
        owners = memory_feed.FeedStaff(write_outside_queue_fixture(self.root))
        set_outside_launcher(self.root)
        detached = write_outside_detached_fixture(self.root)
        inputs = captured_reading().explanation.decided_from
        cpu = memory_feed.OutsideCpuReadings()
        with (mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)),
              mock.patch.object(time, "monotonic", return_value=10.0) as now,
              mock.patch.object(time, "clock_gettime", return_value=400.0)):
            first = memory_feed.outside_queue_processes(inputs, owners, cpu)
            self.assertEqual({row["pid"]: row["current_cpu"] for row in first}, {8102: None, 8112: None})
            test = next(row for row in first if row["pid"] == 8102)
            self.assertEqual(test["age_seconds"], 400 - 8102 / os.sysconf("SC_CLK_TCK"))
            set_outside_cpu(self.root, 8102, (43, 18, 73, 7), parent=8101)
            _ = (detached / "cpu.stat").write_text("usage_usec 152500000\n")
            now.return_value = 14.0
            second = memory_feed.outside_queue_processes(inputs, owners, cpu)
            self.assertEqual({row["pid"]: (row["current_cpu"], row["cpu_seconds"]) for row in second},
                             {8102: (75.0, 189.0), 8112: (25.0, 152.5)})
            (self.root / "proc/8102/stat").unlink()
            now.return_value = 18.0
            self.assertEqual([row["pid"] for row in memory_feed.outside_queue_processes(inputs, owners, cpu)], [8112])
            self.assertFalse(any(pid == 8102 for pid, _ in cpu.samples))

    def test_outside_queue_table_excludes_published_waiters_and_reservations(self) -> None:
        commands = (
            ("/bin/ugrep\0fixture", False),
            ("/fixture/loop.sh", False),
            ("/bin/python3\0-m\0unittest", True),
            ("/bin/cargo\0--config\0fixture.toml\0test", True),
            ("/bin/cargo-tile-real\0test", True),
            ("/bin/python3\0/fixture/gate.py\0--promote-only\0--merge-branch\0fixture", False),
            ("/bin/node\0--test", True),
            ("/bin/cargo\0nextest\0list", False),
            ("/bin/cargo-nextest\0nextest\0list", False),
            ("/bin/cargo-nextest\0nextest\0run", True),
            ("/bin/python3\0-X\0dev\0-m\0unittest", True),
            ("/bin/node\0--require\0./fixture.cjs\0--import\0./fixture.mjs\0--test", True),
            ("/bin/node\0--require\0./fixture.cjs\0script.js\0--test", False),
        )
        extra = tuple(range(8200, 8200 + len(commands)))
        members = write_outside_queue_fixture(self.root, siblings=extra)
        set_outside_launcher(self.root)
        for pid, (command, _) in zip(extra, commands, strict=True):
            _ = (self.root / f"proc/{pid}/cmdline").write_text(command + "\0")
        scope = self.root / "cgroup/user/app.slice/app-agents.slice/run-p8100.scope"
        original_members = (8100, 8101, 8102, 8104, 8105, 8107)
        write_scope(scope, members=original_members)
        reading = captured_reading()
        waiter: admission_records.Waiter = {"pid": 8105, "start_time": "8105", "need": 1, "since": 100}
        ranked = gate.rank_waiter(waiter, admission_records.NormalOrder())
        waiting = replace(reading, ordered=[(Path("/fixture-wait"), ranked)])
        reservation = fixture_reservation(8105, admission_records.GIB)
        occupancy = admission_records.LocalAdmissionOccupancy((reservation,), {})
        admitted = replace(reading, explanation=replace(reading.explanation, local_occupancy=occupancy))
        route = kill_action.OutsideCommandTree()
        with (mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)),
              mock.patch.object(staff, "snapshot", return_value=members),
              mock.patch.object(kill_action, "outside_stop_route", return_value=route) as resolve_stop,
              mock.patch.object(memory_feed, "host_name", return_value="natedev"),
              mock.patch.object(admission_client, "view", return_value=reading) as live,
              mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading))
              as snapshot):
            row, = memory_feed.reading()["outside_queue"]
            self.assertEqual(row["pid"], 8102)
            reference = row.get("kill_ref", "")
            (target,) = memory_feed.live_outside_kill_targets().values()
            self.assertEqual((target.candidate.reference, target.recipient_name), (reference, "test"))
            self.assertEqual(target.route, route)
            resolve_stop.assert_called_once_with(target.candidate, target.recipient)
            resolve_stop.return_value = kill_action.NoStopRoute()
            self.assertEqual(memory_feed.live_outside_kill_targets(), {})
            resolve_stop.return_value = route
            for current in (waiting, admitted):
                snapshot.return_value = fixture_published_view(current)
                live.return_value = current
                self.assertEqual(memory_feed.reading()["outside_queue"], [])
                self.assertEqual(memory_feed.live_outside_kill_targets(), {})
            write_scope(scope, members=(*original_members, *extra))
            expected = [pid for pid, (_, is_test) in zip(extra, commands, strict=True) if is_test]
            self.assertEqual([row["pid"] for row in memory_feed.reading()["outside_queue"]], expected)
            test_targets = memory_feed.live_outside_kill_targets().values()
            self.assertEqual({target.candidate.row_pid: target.route for target in test_targets},
                             dict.fromkeys(expected, route))

    def test_outside_queue_reads_each_shared_ancestor_session_once(self) -> None:
        siblings = tuple(range(8200, 8212))
        owners = memory_feed.FeedStaff(write_outside_queue_fixture(self.root, siblings=siblings))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root))))
        _ = (self.root / "proc/8100/cmdline").write_text(
            f"/bin/codex\0resume\0{fixture_runtime_id('worker-session')}\0")
        _ = (self.root / "proc/8101/cmdline").write_text(
            "/bin/codex\0resume\0" + "aaaaa000-aaaa-4aaa-aaaa-aaaaaaaaaaaa\0")

        inputs = captured_reading().explanation.decided_from
        with mock.patch.object(memory_feed.OutsideQueueScan, "read_native_session", autospec=True,
                               side_effect=memory_feed.OutsideQueueScan.read_native_session) as read_session:
            rows = memory_feed.outside_queue_processes(inputs, owners)

        self.assertEqual([(row["pid"], row["owner"]) for row in rows if row["pid"] in siblings],
                         [(pid, "test") for pid in siblings])
        self.assertEqual([event.args[1] for event in read_session.call_args_list], [8101, 8100])

    def test_outside_queue_shares_one_herdr_host_scan_for_three_codex_agents(self) -> None:
        fixture = write_outside_queue_fixture(self.root, siblings=(8200, 8201, 8202, 8203))
        runner, director, worker = fixture.rows
        director = replace(director, current_session=staff.StaffId(fixture_runtime_id("director-session")))
        owners = memory_feed.FeedStaff(replace(fixture, rows=(runner, director, worker)))
        proc = self.root / "proc"
        config = self.root / "config"
        sockets = proc / "net/unix"
        sockets.parent.mkdir()
        _ = sockets.write_text(f"0: 00000002 00000000 00010000 0001 01 100 {config}/herdr/herdr.sock\n"
                               + f"0: 00000002 00000000 00010000 0001 01 101 {config}/herdr/sessions/unrelated/herdr.sock\n")
        write_process(proc, 8090)
        descriptors = proc / "8090/fd"
        descriptors.mkdir()
        (descriptors / "3").symlink_to("socket:[100]")
        write_process(proc, 8091)
        descriptors = proc / "8091/fd"
        descriptors.mkdir()
        (descriptors / "3").symlink_to("socket:[101]")
        write_process(proc, 8092, parent=8091)
        _ = (proc / "8092/cmdline").write_text("/bin/codex\0")
        _ = (proc / "8092/environ").write_text("HERDR_PANE_ID=w2:p1\0")
        write_process(proc, 8093, parent=1)
        for pid in (8091, 8093):
            _ = (proc / str(pid) / "cgroup").write_text("0::/user.slice/session-7.scope\n")
        write_process(proc, 8094, parent=1)
        _ = (proc / "8094/cmdline").write_text(f"/bin/codex\0resume\0{worker.current_session}\0")
        _ = (proc / "8094/environ").write_text("")
        set_outside_cpu(self.root, 8100, (200, 0, 0, 0), parent=8090)
        set_outside_cpu(self.root, 8200, (121, 0, 0, 0), parent=8104)
        set_outside_cpu(self.root, 8201, (121, 0, 0, 0), parent=8107)
        set_outside_cpu(self.root, 8202, (119, 0, 0, 0), parent=8092)
        set_outside_cpu(self.root, 8203, (121, 0, 0, 0), parent=8094)
        panes: dict[str, dict[str, object]] = {}
        foreground: dict[str, dict[str, object]] = {}
        for pid, member in ((8101, worker), (8104, director), (8107, runner)):
            pane = f"w1:p{pid}"
            argv = ["/bin/codex", "resume", member.current_session]
            _ = (proc / str(pid) / "cmdline").write_text("\0".join(argv) + "\0")
            _ = (proc / str(pid) / "environ").write_text(f"HERDR_PANE_ID={pane}\0")
            panes[pane] = {"pane_id": pane, "workspace_id": "w1", "session_id": member.current_session}
            foreground[pane] = {"pid": pid, "argv": argv}

        foreground_reads: list[str] = []
        pane_reads: list[str] = []

        def result(client: pane_reader.HerdrReader, *arguments: str) -> dict[str, object]:
            if arguments == ("pane", "list"):
                pane_reads.append(client.session)
                if client.session == "unrelated":
                    return {"panes": [{"pane_id": "w2:p1", "workspace_id": "w2"}]}
                return {"panes": list(panes.values())}
            if arguments[:2] == ("pane", "get"):
                return {"pane": panes[arguments[-1]]}
            self.assertEqual(arguments[:3], ("pane", "process-info", "--pane"))
            pane = arguments[-1]
            foreground_reads.append(pane)
            return {"process_info": {"foreground_processes": [foreground[pane]]}}

        socket_reads: list[Path] = []
        read_text = Path.read_text

        def count_host_reads(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            if path == sockets:
                socket_reads.append(path)
            return read_text(path, encoding=encoding, errors=errors)

        inputs = captured_reading().explanation.decided_from
        environment = {**outside_queue_fixture_groups(self.root), "XDG_CONFIG_HOME": str(config)}
        with (mock.patch.dict(os.environ, environment),
              mock.patch.object(sessions, "process_start", side_effect=str),
              mock.patch.object(pane_reader.HerdrReader, "result", new=result),
              mock.patch.object(Path, "read_text", new=count_host_reads)):
            rows = memory_feed.outside_queue_processes(inputs, owners, for_table=True)
            self.assertEqual({row["pid"]: row["owner"] for row in rows},
                             {8102: "test", 8200: "queue", 8201: "builds", 8203: "test"})
            self.assertEqual(socket_reads, [sockets])
            self.assertEqual(pane_reads, ["default"])
            self.assertCountEqual(foreground_reads, panes)

            foreground["w1:p8104"]["pid"] = 8107
            rows = memory_feed.outside_queue_processes(inputs, owners, for_table=True)
            self.assertEqual({row["pid"] for row in rows if "kill_ref" in row}, {8102, 8201, 8203})
            self.assertEqual(socket_reads, [sockets, sockets])
            self.assertEqual(pane_reads, ["default", "default"])

    def test_outside_kill_uses_the_nearest_registered_agent_for_each_row(self) -> None:
        members = write_outside_queue_fixture(self.root, siblings=(8200, 8201))
        set_outside_launcher(self.root)
        _ = (self.root / "proc/8104/cmdline").write_text("/bin/claude\0")
        registry = self.root / "sessions"
        registry.mkdir(exist_ok=True)
        _ = (registry / "8104.json").write_text(json.dumps(dict(
            pid=8104, procStart="8104", sessionId="director-session", name="queue",
            messagingSocketPath="", updatedAt=1)))
        set_outside_cpu(self.root, 8200, (121, 0, 0, 0), parent=8104)
        set_outside_cpu(self.root, 8201, (122, 0, 0, 0), parent=1)
        _ = (self.root / "proc/8201/environ").write_text("CODEX_THREAD_ID=worker-session\0")
        reading = captured_reading()
        with (mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)),
              mock.patch.object(staff, "snapshot", return_value=members),
              mock.patch.object(memory_feed, "host_name", return_value="natedev"),
              mock.patch.object(admission_client, "view", return_value=reading),
              mock.patch.object(kill_action, "outside_stop_route", return_value=kill_action.OutsideCommandTree())):
            targets = memory_feed.live_outside_kill_targets()
            self.assertEqual({target.candidate.row_pid: target.recipient for target in targets.values()},
                             {8102: staff.StaffId("test-worker"), 8200: staff.StaffId("queue")})
            rows = memory_feed.outside_queue_processes(reading.explanation.decided_from,
                                                       memory_feed.FeedStaff(members), for_table=True)
            orphan = next(row for row in rows if row["pid"] == 8201)
            self.assertNotIn("kill_ref", orphan)

    def test_outside_kill_resolves_the_nested_codex_by_pid(self) -> None:
        fixture = write_outside_queue_fixture(self.root)
        inner, outer = fixture.rows[-1], fixture.rows[1]
        inner_session = staff.StaffId("aaaaa000-aaaa-4aaa-aaaa-aaaaaaaaaaaa")
        fixture = replace(fixture, rows=(*fixture.rows[:-1], replace(inner, current_session=inner_session)))
        _ = (self.root / "proc/8100/cmdline").write_text("/bin/codex\0")
        for pid in (8100, 8101):
            _ = (self.root / f"proc/{pid}/environ").write_text(f"CODEX_THREAD_ID={outer.current_session}\0")
        inner_command = self.root / "proc/8101/cmdline"
        _ = inner_command.write_text(f"/bin/codex\0resume\0{inner_session}\0")
        reading = captured_reading()
        with (mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)),
              mock.patch.object(staff, "snapshot", return_value=fixture),
              mock.patch.object(memory_feed, "host_name", return_value="natedev"),
              mock.patch.object(admission_client, "view", return_value=reading),
              mock.patch.object(kill_action, "outside_stop_route", return_value=kill_action.OutsideCommandTree())):
            target, = memory_feed.live_outside_kill_targets().values()
            self.assertEqual(target.recipient, inner.id)
            _ = inner_command.write_text("/bin/codex\0")
            set_outside_cpu(self.root, 8101, (200, 0, 0, 0), parent=1)
            (self.root / "proc/8100/stat").unlink()
            self.assertEqual(memory_feed.live_outside_kill_targets(), {})

    def test_outside_kill_refuses_a_codex_launch_that_disagrees_with_the_pane(self) -> None:
        members = write_outside_queue_fixture(self.root)
        runner, _, worker = members.rows
        reading = captured_reading()
        pane = {"session_id": runner.current_session}
        evidence = {"pane": pane, "process_info": {"foreground_processes": [
            {"pid": 8101, "argv": ["/bin/codex", "resume", worker.current_session]}]}}
        with (mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)),
              mock.patch.object(sessions, "process_start", return_value="8101"),
              mock.patch.object(pane_reader, "process_placement", return_value=HerdrPlace("agents", "w1:p1")),
              mock.patch.object(pane_reader.HerdrReader, "result", return_value=evidence),
              mock.patch.object(staff, "snapshot", return_value=members),
              mock.patch.object(memory_feed, "host_name", return_value="natedev"),
              mock.patch.object(admission_client, "view", return_value=reading),
              mock.patch.object(kill_action, "outside_stop_route", return_value=kill_action.OutsideCommandTree())):
            self.assertEqual(memory_feed.live_outside_kill_targets(), {})
            inputs = reading.explanation.decided_from
            owners = memory_feed.FeedStaff(members)
            scan = memory_feed.OutsideQueueScan(inputs, memory_feed.outside_process_table(), owners,
                                                self.root / "cgroup/user/builds.slice", for_table=True)
            self.assertIsInstance(scan.codex_session(8101), memory_feed.OutsideIdentityUnreadable)
            rows = memory_feed.outside_queue_processes(inputs, owners, for_table=True)
            row, = rows
            self.assertEqual(row["pid"], 8102)
            self.assertNotIn("kill_ref", row)
            pane["session_id"] = worker.current_session
            target, = memory_feed.live_outside_kill_targets().values()
            self.assertEqual(target.recipient, worker.id)

    def test_outside_kill_caches_an_unreadable_codex_environment(self) -> None:
        members = write_outside_queue_fixture(self.root)
        inputs = captured_reading().explanation.decided_from
        with (mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)),
              mock.patch.object(pane_reader, "process_environment", side_effect=PermissionError) as read,
              mock.patch.object(pane_reader, "herdr_places", wraps=pane_reader.herdr_places) as places):
            scan = memory_feed.OutsideQueueScan(inputs, memory_feed.outside_process_table(),
                memory_feed.FeedStaff(members), self.root / "cgroup/user/builds.slice", for_table=True)
            scan.herdr_pids.add(8101)
            self.assertIsInstance(scan.codex_environment(8101), memory_feed.OutsideEnvironmentUnreadable)
            self.assertEqual(scan.herdr_places.placements, {})
            self.assertIsInstance(scan.codex_session(8101), memory_feed.OutsideIdentityUnreadable)
            read.assert_called_once_with(8101)
            places.assert_called_once_with(set())

    def test_outside_kill_checks_the_agent_above_a_codex_thread_host(self) -> None:
        members = write_outside_queue_fixture(self.root, siblings=(8200,))
        host = self.root / "proc/8104/cmdline"
        _ = host.write_text("/bin/codex\0app-server\0")
        set_outside_cpu(self.root, 8200, (125, 0, 0, 0), parent=8104)
        inputs = captured_reading().explanation.decided_from
        owners = memory_feed.FeedStaff(members)
        with mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)):
            rows = memory_feed.outside_queue_processes(inputs, owners, for_table=True)
            hosted_command = next(row for row in rows if row["pid"] == 8200)
            self.assertEqual(hosted_command["owner"], "test")
            self.assertIn("kill_ref", hosted_command)
            _ = host.write_text("/bin/codex\0")
            rows = memory_feed.outside_queue_processes(inputs, owners, for_table=True)
            unproved_command = next(row for row in rows if row["pid"] == 8200)
            self.assertNotIn("kill_ref", unproved_command)

    def test_an_outside_row_below_a_test_run_shares_the_test_run_kill(self) -> None:
        members = write_outside_queue_fixture(self.root, siblings=(8200,))
        inputs = captured_reading().explanation.decided_from
        run = kill_action.GateRunCandidate(8102, "8102", "runner-session", "test affected")
        target = kill_action.GateKillTarget(run, kill_action.GateChild(9102, "9102"), staff.StaffId("builds"),
                                            "builds, a showrunner", "builds", "showrunner")
        owners = memory_feed.FeedStaff(members)
        with (mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)),
              mock.patch.object(kill_action, "gate_targets", return_value={run.reference: target}) as targets):
            rows = {row["pid"]: row for row in memory_feed.outside_queue_processes(inputs, owners, for_table=True)}
            self.assertEqual(rows[8102].get("kill_ref"), run.reference)
            self.assertEqual(rows[8200].get("kill_ref"),
                             kill_action.OutsideKillCandidate(8200, "8200", rows[8200]["command"]).reference)
            targets.assert_called_once()
            stale = kill_action.GateRunCandidate(8102, "1", "runner-session", "test affected")
            targets.return_value = {stale.reference: replace(target, candidate=stale)}
            rows = {row["pid"]: row for row in memory_feed.outside_queue_processes(inputs, owners, for_table=True)}
            self.assertEqual(rows[8102].get("kill_ref"),
                             kill_action.OutsideKillCandidate(8102, "8102", rows[8102]["command"]).reference)

    def test_outside_detached_kill_requires_a_registered_agent_ancestor(self) -> None:
        members = write_outside_queue_fixture(self.root)
        _ = write_outside_detached_fixture(self.root)
        inputs = captured_reading().explanation.decided_from
        with mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)):
            owners = memory_feed.FeedStaff(members)
            rows = memory_feed.outside_queue_processes(inputs, owners, for_table=True)
            detached = next(row for row in rows if row["pid"] == 8112)
            self.assertEqual(detached["owner"], "builds")
            self.assertIn("kill_ref", detached)
            write_process(self.root / "proc", 8112, parent=1)
            rows = memory_feed.outside_queue_processes(inputs, owners, for_table=True)
            detached = next(row for row in rows if row["pid"] == 8112)
            self.assertEqual(detached["owner"], "")
            self.assertNotIn("kill_ref", detached)
            before_exit = memory_feed.outside_process_table()
            runner_stat = self.root / "proc/8113/stat"
            process, fields = runner_stat.read_text().rsplit(") ", 1)
            _ = runner_stat.write_text(f"{process}) Z{fields[1:]}")
            with mock.patch.object(memory_feed, "outside_process_table", return_value=before_exit):
                rows = memory_feed.outside_queue_processes(inputs, owners, for_table=True)
            self.assertEqual([row["pid"] for row in rows], [8102])

    def test_outside_queue_scans_a_child_after_its_parent_leaves_the_scope(self) -> None:
        owners = memory_feed.FeedStaff(write_outside_queue_fixture(self.root, siblings=(8200,)))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root))))
        # The membership file still lists the parent, but the parent's cgroup has changed.
        _ = (self.root / "proc/8101/cgroup").write_text("0::/user/app.slice/other.scope\n")

        rows = memory_feed.outside_queue_processes(captured_reading().explanation.decided_from, owners)

        self.assertEqual([(row["pid"], row["command"], row["cpu_seconds"]) for row in rows],
                         [(8102, "gate.py", 136.0), (8200, "pytest", 121.0)])

    def test_outside_queue_marks_a_login_shell_that_execs_a_script(self) -> None:
        owners = memory_feed.FeedStaff(write_outside_queue_fixture(self.root))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root))))
        inputs = captured_reading().explanation.decided_from
        process = self.root / "proc/8102"
        stat = process / "stat"
        _ = stat.write_bytes(stat.read_bytes().replace(b"(fixture ) command)", b"(bash)", 1))
        cmdline = process / "cmdline"
        _ = cmdline.write_text("/bin/bash\0--login\0--norc\0")
        self.assertEqual(memory_feed.outside_queue_processes(inputs, owners), [])

        _ = cmdline.write_text("/bin/bash\0-c\0wait\0")
        self.assertEqual(memory_feed.outside_queue_processes(inputs, owners), [])

        _ = cmdline.write_text("/bin/bash\0/fixture/long-build.sh\0")
        rows = memory_feed.outside_queue_processes(inputs, owners)
        row, = rows
        self.assertEqual((row["pid"], row["unit"], row["owner"], row["command"], row["cpu_seconds"]),
                         (8102, "queue", "test", "long-build.sh", 136.0))

    def test_cpu_time_marks_only_unadmitted_command_trees_over_the_limit(self) -> None:
        staff_members = write_outside_queue_fixture(self.root)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root))))
        _ = self.enterContext(mock.patch.object(time, "clock_gettime", return_value=400.0))
        reading = captured_reading()
        with (mock.patch.object(staff, "snapshot", return_value=staff_members),
              mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading))):
            page = memory_feed.reading()
        row, = page["outside_queue"]
        self.assertEqual((row["pid"], row["unit"], row["owner"], row["command"], row["cpu_seconds"]),
                         (8102, "queue", "test", "gate.py", 136.0))
        inputs = reading.explanation.decided_from
        owners = memory_feed.FeedStaff(staff_members)
        cmdline = self.root / "proc/8102/cmdline"
        original_command = cmdline.read_text()
        _ = cmdline.write_text("/bin/python3\0/fixture/agent_exec.py\0")
        self.assertEqual([(row["command"], row["owner"]) for row in memory_feed.outside_queue_processes(inputs, owners)],
                         [("agent_exec.py", "test")])
        _ = cmdline.write_text(original_command)

        user = self.root / "cgroup/user"
        scope = user / "builds.slice/build-fixture.scope"
        write_scope(scope)
        child_group = self.root / "proc/8105/cgroup"
        agent_path = child_group.read_text()
        _ = child_group.write_text(f"0::/{scope.relative_to(self.root / 'cgroup')}\n")
        self.assertEqual(memory_feed.outside_queue_processes(inputs, owners), [])
        config = self.root / "test_times.conf"
        _ = config.write_text("# whole: 1..\ndirect_test.time_limit_seconds=80\n")
        rows = memory_feed.outside_queue_processes(inputs, owners)
        self.assertEqual([(row["pid"], row["cpu_seconds"]) for row in rows], [(8104, 120.0), (8102, 88.0)])
        _ = child_group.write_text(agent_path)
        _ = config.write_text("# whole: 1..\ndirect_test.time_limit_seconds=120\n")

        write_scope(user / "app.slice/app-agents.slice/run-p8100.scope", members=(8100, 8101, 8104, 8107))
        run_slice = user / "builds.slice/builds-detached.slice/builds-detached-20261117T19250434733015b4c.slice"
        detached = run_slice / "detached-python-tests-20261117T192504-3473301-5b4c.scope"
        write_scope(detached, members=(8102, 8105))
        for pid in (8102, 8103, 8105):
            _ = (self.root / f"proc/{pid}/cgroup").write_text(f"0::/{detached.relative_to(self.root / 'cgroup')}\n")
        cpu_stat = detached / "cpu.stat"
        _ = cpu_stat.write_text("user_usec 90000000\nusage_usec 151500000\n")
        byte_reads: Counter[Path] = Counter()
        read_bytes = Path.read_bytes
        text_reads: Counter[Path] = Counter()
        read_text = Path.read_text

        def count_bytes(path: Path) -> bytes:
            byte_reads[path] += 1
            return read_bytes(path)

        def count_text(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            text_reads[path] += 1
            return read_text(path, encoding=encoding, errors=errors)

        with (mock.patch.object(Path, "read_bytes", new=count_bytes),
              mock.patch.object(Path, "read_text", new=count_text)):
            outside = memory_feed.outside_queue_processes(inputs, owners)
            self.assertEqual(text_reads[cpu_stat], 1)
            self.assertEqual(memory_feed.outside_queue_processes(inputs, owners), outside)
            self.assertEqual(text_reads[cpu_stat], 2)
        self.assertEqual([(row["pid"], row["owner"], row["cpu_seconds"]) for row in outside], [(8102, "test", 151.5)])
        self.assertEqual(byte_reads[self.root / "proc/8102/environ"], 0)
        self.assertEqual(byte_reads[cmdline], 2)
        self.assertEqual(byte_reads[self.root / "proc/8105/cmdline"], 2)
        self.assertEqual(byte_reads[self.root / "proc/8107/cmdline"], 2)
        self.assertEqual(byte_reads[self.root / "proc/8107/environ"], 0)
        self.assertEqual(byte_reads[self.root / "proc/8101/environ"], 2)
        self.assertEqual(byte_reads[self.root / "proc/8102/stat"], 4)

        reservation = fixture_reservation(8105, admission_records.GIB)
        self.assertEqual(memory_feed.outside_queue_processes(replace(inputs, reservations=(reservation,)), owners), [])
        reservation["start_time"] = "old-start"
        self.assertEqual(memory_feed.outside_queue_processes(replace(inputs, reservations=(reservation,)), owners), outside)

        use = admission_records.AnonymousRunUse(0)
        for old_source in (admission_records.ScopeSource(scope, frozenset({8102})),
                           admission_records.ProcessSource((admission_records.ProcessAnonymousUse(8102, use),))):
            with self.subTest(source=old_source):
                memory = admission_records.MeasuredMemory(0, anonymous_source=old_source)
                step = admission_records.RunningStep("", "", "check", "/fixture", 0, memory, pid=8106)
                self.assertEqual(memory_feed.outside_queue_processes(replace(inputs, running=(step,)), owners), outside)

        write_scope(detached, members=(8102,))
        write_scope(scope, members=(8105,))
        _ = (self.root / "proc/8105/cgroup").write_text(f"0::/{scope.relative_to(self.root / 'cgroup')}\n")
        self.assertEqual(memory_feed.outside_queue_processes(inputs, owners), outside)

        with mock.patch.object(conf, "read", wraps=conf.read) as read:
            self.assertEqual(memory_feed.direct_test_time_limit_seconds(), 120.0)
            read.assert_not_called()
            _ = config.write_text("[direct_test]\n")
            errors = io.StringIO()
            with redirect_stderr(errors):
                self.assertEqual(memory_feed.outside_queue_processes(inputs, owners), [])
                self.assertEqual(memory_feed.outside_queue_processes(inputs, owners), [])
            read.assert_called_once_with(config)
            self.assertEqual(len(errors.getvalue().splitlines()), 1)
            self.assertIn("direct_test.time_limit_seconds missing", errors.getvalue())
        _ = config.write_text("# whole: 1..\ndirect_test.time_limit_seconds=130\n")
        self.assertEqual(memory_feed.outside_queue_processes(inputs, owners), outside)

        environ = self.root / "proc/8102/environ"
        _ = environ.write_text("BUILDLOG_OWNER_STAFF_ID=test-worker\0")
        byte_reads.clear()
        with mock.patch.object(Path, "read_bytes", new=count_bytes):
            rows = memory_feed.outside_queue_processes(inputs, owners)
            self.assertEqual(memory_feed.outside_queue_processes(inputs, owners), rows)
        self.assertEqual([(row["pid"], row["command"], row["owner"]) for row in rows],
                         [(8102, "gate.py", "test")])
        self.assertEqual(byte_reads[cmdline], 2)
        self.assertEqual(byte_reads[environ], 0)

        queued = run_slice / "cargo.scope"
        write_scope(queued, members=(8105,))
        _ = (queued / "cpu.stat").write_text(cpu_stat.read_text())
        _ = child_group.write_text(f"0::/{queued.relative_to(self.root / 'cgroup')}\n")
        source = admission_records.ScopeSource(queued, frozenset({8105}))
        memory = admission_records.MeasuredMemory(0, anonymous_source=source)
        step = admission_records.RunningStep("", "", "check", "/fixture", 0, memory, pid=8105)
        admitted = replace(inputs, running=(step,))
        self.assertEqual(memory_feed.outside_queue_processes(admitted, owners), rows)
        self.assertEqual(memory_feed.outside_queue_processes(admitted, owners, for_table=True), [])

        dust_pid = 8108
        proc = self.root / "proc"
        write_process(proc, dust_pid, name="dust")
        _ = (proc / str(dust_pid) / "cmdline").write_text("/bin/dust\0")
        for name in ("run-r0001.scope", "detached-other-20261117T192504-3473301-5b4d.scope"):
            with self.subTest(sibling=name):
                sibling = run_slice / name
                write_scope(sibling, members=(dust_pid,))
                _ = (sibling / "cpu.stat").write_text(cpu_stat.read_text())
                _ = (proc / str(dust_pid) / "cgroup").write_text(f"0::/{sibling.relative_to(self.root / 'cgroup')}\n")
                self.assertEqual(memory_feed.outside_queue_processes(replace(inputs, running=(step,)), owners), rows)

    def test_each_reading_shares_current_staff_role_names_with_the_page(self) -> None:
        runner = staff.StaffRow(staff.StaffId("fixture-runner"), "showrunner", "fixture-runner", staff.StaffRoot(),
                                current_session=staff.StaffId("fixture-runner"))
        owner = unit_labels.make_labels("fixture-runner", unit_labels.RunsProduction("fixture-runner"), unit_labels.NoDirector())
        settings = self.root / "statusline.conf"
        _ = settings.write_text("role.showrunner=#123456\n")
        with mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((runner,))):
            page = self.owner_machine_page(owner)
            _ = settings.write_text("role.showrunner=#abcdef\n")
            refreshed = self.owner_machine_page(owner)
        self.assertIn('data-color-text="role.showrunner"', page.get("staff_names", {}).get(runner.name, ""))
        self.assertNotIn("nate", page.get("staff_names", {}))
        self.assertEqual(page.get("role_labels"), {"showrunner": {
            "opening": '<span class="staff-name" data-color-text="role.showrunner" style="color:#123456">',
            "css": "#123456"}})
        assert "role_labels" in refreshed
        self.assertEqual(refreshed["role_labels"]["showrunner"]["css"], "#abcdef")

    def test_feed_reads_the_staff_record_once_across_destinations(self) -> None:
        reading = cloud_reading(with_wait_reason(reservation_reading(), admission_records.NeedsMemory()))
        build = queue_view.MacBuild(90082, "/fixture/hana", reading.explanation.now - 45, "cargo check", "hana")
        with (mock.patch.object(staff, "is_owner", return_value=True),
              mock.patch.object(staff, "_load", return_value=staff.StaffSnapshot(())) as load,
              mock.patch.object(unit_labels, "unit_labels_for", new=UNIT_LABELS_FOR),
              mock.patch.object(unit_labels, "newest_sessions", return_value=[]),
              mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(
                  reading.explanation.now, (build,)))):
            page = memory_feed.reading()
        self.assertGreaterEqual(len(page["walk"]) + len(page["waiters"]), 5)
        load.assert_called_once_with()

    def test_the_token_pool_names_its_memory_pause(self) -> None:
        gib = admission_records.GIB
        pool = memory_feed.token_pool(13 * gib, STEVIE)
        self.assertEqual(pool, {"kind": "TokenPool", "total": 31, "free": 4, "memory_floor_bytes": 12 * gib, "paused": False})
        paused = memory_feed.token_pool(11 * gib, STEVIE)
        self.assertTrue(paused.get("paused"))
        for output, error in (("12288\n4\n", None), ("12288\nfour\n31\n", None), ("", ValueError("stevie exited 1: no device"))):
            with self.subTest(output=output, error=error), mock.patch.object(memory_feed, "stevie_output",
                    side_effect=error, return_value=output):
                unavailable = memory_feed.token_pool(11 * gib, STEVIE)
                self.assertEqual(unavailable["kind"], "TokenPoolUnavailable")

    def test_stevie_runs_from_the_configured_path_without_a_search(self) -> None:
        program = self.root / "programs" / "stevie"
        program.parent.mkdir()
        _ = program.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        program.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(self.root / "empty")}):
            self.assertEqual(STEVIE_OUTPUT(program).split(), ["-a", "-t", "-j"])
            with self.assertRaisesRegex(ValueError, "stevie did not answer"):
                _ = STEVIE_OUTPUT(self.root / "missing" / "stevie")

    def test_token_commands_use_configured_waits(self) -> None:
        _ = (self.root / "waits.conf").write_text(
            "# range: 5e-324..\nstevie_pool.seconds=0.75\n# whole: 1..\nsize.fast.seconds=7\n")
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess((), 0, "", "")) as run:
            _ = STEVIE_OUTPUT(STEVIE)
            _ = REQUEST_TOKEN_DUMP()
            _ = STEVE_JOURNAL(20)
        self.assertEqual([cast(float, call.kwargs["timeout"]) for call in run.call_args_list], [0.75, 7, 7])

    def test_token_command_timeouts_keep_the_feed_reasons(self) -> None:
        reload_timeout = subprocess.TimeoutExpired(memory_feed.STEVE_DUMP_COMMAND, 8)
        with mock.patch.object(subprocess, "run", side_effect=reload_timeout):
            self.assertEqual(REQUEST_TOKEN_DUMP(), f"systemctl reload steve did not finish: {reload_timeout}")

        journal_timeout = subprocess.TimeoutExpired("journalctl", 8)
        with (mock.patch.object(subprocess, "run", side_effect=journal_timeout),
              mock.patch.object(memory_feed, "steve_journal", STEVE_JOURNAL)):
            self.assertEqual(memory_feed.newest_token_holders(10),
                             memory_feed.TokenHoldersUnknown(f"unreadable steve journal · {journal_timeout}"))

        pool_timeout = subprocess.TimeoutExpired(str(STEVIE), 0.5)
        # The gate shifts the committed wait, so the reason names the value it reads.
        pool_seconds = waits.read(waits.OwnWait.STEVIE_POOL).seconds
        pool_reason = f"Waited {pool_seconds:g} seconds for the Stevie token pool (waits.conf stevie_pool.seconds)."
        with (mock.patch.object(subprocess, "run", side_effect=pool_timeout),
              mock.patch.object(memory_feed, "stevie_output", STEVIE_OUTPUT)):
            self.assertEqual(memory_feed.token_pool(0, STEVIE), {
                "kind": "TokenPoolUnavailable",
                "reason": pool_reason,
            })

    def test_the_newest_steve_dump_gives_the_tokens_of_each_process(self) -> None:
        journal = textwrap.dedent("""\
            1763270000.000000 natedev steve[1304]: steve: currently 20 tokens available out of 31
            1763270000.000001 natedev steve[1304]:   PID 50 (cargo build) holds 9 tokens:
            1763270010.000000 natedev steve[1304]: steve: currently 26 tokens available out of 31
            1763270010.000001 natedev steve[1304]:   PID 60 (cargo nextest run (x)) holds 3 tokens:
            1763270010.000002 natedev steve[1304]:     job 0x2b running for 1.5s
            1763270010.000003 natedev steve[1304]:   PID 61 holds 2 tokens:
            1763270010.000004 natedev steve[1304]:   1 processes waiting for a job token (in order):
            1763270010.000005 natedev steve[1304]:     PID 62 is performing a blocking read
            1763270011.000000 natedev steve[1304]: Warning: PID 63 (build-script-main) returned incorrect token value 0x2b
            1763270011.000001 natedev steve[1304]:   PID 64 holds 7 tokens:
            """)
        self.assertEqual(memory_feed.token_holders(journal), memory_feed.TokenHolders({60: 3, 61: 2}))
        self.assertIsInstance(memory_feed.token_holders("1763270011.0 natedev steve[1304]: Device closed by PID 5\n"),
                              memory_feed.TokenHoldersUnknown)

    def test_an_incomplete_steve_dump_gives_way_to_the_complete_one_before_it(self) -> None:
        complete = textwrap.dedent("""\
            1763270000.000000 natedev steve[1304]: steve: currently 25 tokens available out of 31
            1763270000.000001 natedev steve[1304]:   PID 50 (cargo build) holds 6 tokens:
            """)
        cut = "1763270010.000000 natedev steve[1304]: steve: currently 26 tokens available out of 31\n"
        self.assertEqual(memory_feed.token_holders(complete + cut), memory_feed.TokenHolders({50: 6}))
        self.assertEqual(memory_feed.token_holders(cut + "1763270010.000001 natedev steve[1304]:   PID 60 holds 3 tokens:\n"),
                         memory_feed.TokenHoldersUnknown("incomplete steve token dumps"))
        self.assertEqual(memory_feed.token_holders("1763270000.0 natedev steve[1304]: steve: currently 31 tokens available out of 31\n"),
                         memory_feed.TokenHolders({}))

    def test_tokens_go_to_the_nearest_running_step_above_each_holder(self) -> None:
        proc = self.root / "proc"
        for pid, parent in ((300, 200), (200, 100), (100, 1), (400, 1)):
            (proc / str(pid)).mkdir()
            _ = (proc / str(pid) / "stat").write_text(f"{pid} (rustc (x) y) S {parent} 0 0\n")
        holders = memory_feed.TokenHolders({300: 2, 200: 1, 400: 5, 999: 4})
        self.assertEqual(memory_feed.tokens_by_run(holders, {100, 200}), {200: 3})

    def test_local_running_rows_carry_their_tokens_only_when_counts_are_known(self) -> None:
        reading = reservation_reading()
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            unknown = memory_feed.reading()

        def rows(page: memory_feed.MemoryPage) -> list[dict[str, object]]:
            return [cast(dict[str, object], cast(object, row)) for row in page["walk"]]

        def local(row: dict[str, object]) -> bool:
            return row.get("machine") == "fixture" and not row.get("ci") and isinstance(row.get("pid"), int)

        pids = [row["pid"] for row in rows(unknown) if local(row)]
        self.assertTrue(pids)
        self.assertTrue(all("tokens" not in row for row in rows(unknown)))
        self.assertEqual(unknown["token_counts"], memory_feed.NO_TOKEN_DUMP_YET.reason)
        self.assertEqual(unknown["tokens"], {"kind": "TokenPool", "total": 31, "free": 4,
                                             "memory_floor_bytes": 12 * admission_records.GIB,
                                             "paused": unknown["available"] < 12})
        pid = pids[0]
        assert isinstance(pid, int)
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            known = memory_feed.reading(holders=memory_feed.TokenHolders({pid: 6}))
        self.assertEqual(known["token_counts"], "")
        self.assertEqual({row["pid"]: row["tokens"] for row in rows(known) if local(row) and "tokens" in row}, {pid: 6})
        self.assertTrue(all("tokens" not in row for row in rows(known) if local(row) and row["pid"] != pid))
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            idle = memory_feed.reading(holders=memory_feed.TokenHolders({pid: 0}))
        self.assertEqual({row["pid"]: row["tokens"] for row in rows(idle) if "tokens" in row}, {pid: 0})
        self.assertTrue(all("tokens" not in row for row in rows(known) if not local(row)))

    def test_program_memory_main_publishes_a_single_reservation(self) -> None:
        now = 10 * 86_400
        started = now - 8
        store = memory_trace.TraceStore(self.root / "buildlog" / "admission" / "memory_traces", TRACE_POLICY)
        writer = store.start(memory_trace.TraceHeader("live-trace", "a" * 64, (now - 6) * 1000, 2000, 10))
        _ = writer.append(memory_trace.CompileSample(2000, 7, memory_trace.CargoProgress(1, 2), "hana"))
        reservation: admission_records.Reservation = {
            **fixture_reservation(101, 10, step="nextest"), "repo": "hana", "reservation_id": "live-trace",
            "scoped": True, "admitted_at": datetime.fromtimestamp(started, UTC).isoformat(),
        }
        memory = admission_records.MeasuredMemory(8, anonymous=admission_records.AnonymousRunUse(8))
        step = admission_records.RunningStep("", "fixture", "nextest", "/fixture", 10, memory,
            pid=101, run=LiveBuildRun(101, "live-trace", started), started_at=started)
        inputs = admission_records.QueueInputs([], (step,), (reservation,),
            admission_records.HostMemory(30 * admission_records.GIB, 60 * admission_records.GIB),
            admission_records.NO_PRESSURE_HOLD, admission_records.ReadyToStart(), now)
        queue = gate.queue_read_from(inputs, admission_policy_fixture())
        with (mock.patch.object(memory_trace, "read_policy", return_value=TRACE_POLICY),
              mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(queue))):
            self.assertEqual(memory_feed.main(["--once"]), 0)
        page = cast(memory_feed.MemoryPage, json.loads((self.output / "memory.json").read_text()))
        row = next(cast(memory_feed.RunRow, row) for row in page["walk"] if row["pid"] == 101)
        view = row.get("program_memory")
        assert view is not None
        self.assertEqual(view["compile_reserve"], {"bytes": 10, "source": "live"})
        self.assertEqual(view["live"]["compile"]["peak"], [2000, 7])

    def test_the_feed_shows_why_token_counts_are_unknown_when_steve_refuses_a_dump(self) -> None:
        reading = reservation_reading()
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            self.assertEqual(memory_feed.main(["--once"]), 0)
        page = cast(dict[str, object], json.loads((self.output / "memory.json").read_text()))
        self.assertEqual(page["token_counts"], "Job type reload is not applicable for unit steve.service.")

    def test_a_denied_token_dump_gives_a_plain_reason(self) -> None:
        denied = subprocess.CompletedProcess(memory_feed.STEVE_DUMP_COMMAND, 1, "",
                                             "Failed to reload steve.service: Access denied.\nSee system logs for details.")
        failed = subprocess.CompletedProcess(memory_feed.STEVE_DUMP_COMMAND, 1, "", "Unit steve.service not loaded.\nMore text.")
        for result, expected in ((denied, memory_feed.STEVE_DUMP_DENIED_REASON),
                                 (failed, "systemctl reload steve exited 1: Unit steve.service not loaded."),
                                 (subprocess.CompletedProcess(memory_feed.STEVE_DUMP_COMMAND, 0, "", ""), "")):
            with self.subTest(expected=expected), mock.patch.object(subprocess, "run", return_value=result):
                self.assertEqual(REQUEST_TOKEN_DUMP(), expected)

    def test_running_rows_keep_the_natedev_and_mac_run_folders(self) -> None:
        local_home = self.root / "local-home"
        mac_home = self.root / "remote-home"
        local_folder = str(local_home / "build/hana/unit/2")
        mac_folder = str(mac_home / "build/hana/unit/3")
        reading = with_wait_reason(reservation_reading(), admission_records.ReadyForAdmission())
        step = replace(reading.view.running[0], folder=local_folder)
        reading = replace(reading, view=replace(reading.view, running=(step,)),
            explanation=replace(reading.explanation, running=(replace(reading.explanation.running[0], step=step),)))
        build = queue_view.MacBuild(710001, mac_folder, reading.explanation.now - 30, "cargo nextest run", "hana")
        for home in (str(mac_home), ""):
            with self.subTest(mac_home=home):
                mac = queue_view.MacBuildReading(reading.explanation.now, (build,), home=home)
                with (mock.patch.dict(os.environ, {"HOME": str(local_home)}),
                      mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                      mock.patch.object(memory_feed, "host_name", return_value="natedev"),
                      mock.patch.object(queue_view, "read_mac_builds", return_value=mac)):
                    page = memory_feed.reading()
                for machine, folder, folder_home in (("natedev", local_folder, str(local_home)),
                                                     ("mac", mac_folder, home)):
                    row, = [row for row in page["walk"] if row.get("machine") == machine]
                    self.assertEqual(row.get("run_folder"), memory_feed.RecordedRunFolder(folder, folder_home))
                    self.assertEqual(staff_names.parts_text(row.get("name_parts", [])), row["name"])
                self.assertTrue(page["waiters"])
                for waiter in page["waiters"]:
                    self.assertEqual(staff_names.parts_text(waiter.get("name_parts", [])), waiter["name"])
                    self.assertNotIn("run_folder", waiter)

    def test_mac_reading_collects_and_preserves_the_remote_home(self) -> None:
        mac_home = str(self.root / "remote-home")
        script = queue_view.mac_build_script().replace("print(json.dumps(read_reading()))",
            "read_processes = lambda: {}\n"
            + "read_gate_records = lambda: {}\n"
            + "read_captures = lambda processes: {}\n"
            + "read_builds = lambda *args: []\n"
            + "unplaced_runs = lambda *args: []\n"
            + "print(json.dumps(read_reading()))")
        result = subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                                env={**os.environ, "HOME": mac_home}, timeout=5, check=True)
        data = cast(dict[str, object], json.loads(result.stdout.removesuffix("rc=0\n")))
        self.assertEqual(data["home"], mac_home)
        _ = (self.root / "mac_test.conf").write_text("host=private-mac\n# range: 5e-324..\nconnect_timeout_s=2\n")
        with mock.patch.object(subprocess, "run", return_value=result) as remote:
            refresh_mac_builds()
            remote.assert_called_once()
            self.assertEqual(queue_view.read_mac_builds().home, mac_home)
            remote.side_effect = OSError("Mac is unavailable")
            refresh_mac_builds()
        reading = queue_view.read_mac_builds()
        self.assertEqual(reading.home, mac_home)
        self.assertEqual(reading.error, "Mac reading unavailable")

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_private_build_roots(self.root / "build_folders.conf", self.root, FIXTURE_MACHINE)
        _ = write_config_fixture(self.root / "copies.conf", f"remote_registry={self.root / 'remote-mirrors'}\n")
        self.output = self.root / "page"
        self.configuration = self.root / "memory_feed.conf"
        _ = write_config_fixture(self.root / "build_admission.conf",
                                 f"query_timeout_seconds={FIXTURE_GUEST_REPORT_SECONDS}\n")
        _ = write_config_fixture(self.root / "build_steps.conf",
            "changes.integrate={branch} branch\n"
            + "names.integrate=integrate\nnames.test-affected=test affected\nnames.test=test\n"
            + "names.gate=gate\n")
        _ = write_config_fixture(self.root / "review_links.conf")
        self.configure()
        self.configure_console()
        _ = (self.root / "mac-builds.json").write_text(json.dumps({"read_at": ADMISSION_NOW, "builds": [], "error": ""}))
        proc = self.root / "proc"
        proc.mkdir()
        _ = (proc / "meminfo").write_text("SwapTotal: 8388608 kB\nSwapFree: 8388608 kB\n")
        _ = (self.root / "buildlog.conf").write_text("# whole: 1..\ntop_cost_recent_days=3\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CONF_DIR": str(self.root),
            "BUILDLOG_DIR": str(self.root / "buildlog"),
            "GATE_STATE_DIR": str(self.root / "gate-state"),
            "BUILD_TARGETS_STATE_DIR": str(self.root / "target-state"),
            "HOME": str(self.root),
            "SHOWRUNNER_STATE_DIR": str(self.root / "list-state"),
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
            "STAFF_FILE": str(self.root / "staff.json"),
            "USER_ZONE": "UTC",
            "MAC_IDLE_STATE_DIR": str(self.root / "mac-idle"),
            "MAC_TEST_STATE_DIR": str(self.root / "mac-state"),
            "MACHINE_FACTS_FILE": str(self.root / "machine-facts.json"),
            "BUILDLOG_USER_CGROUP": str(self.root / "user"),
            "BUILDLOG_BUILDS_CGROUP": str(self.root / "user/builds.slice"),
        })))
        _ = self.enterContext(mock.patch.object(memory_trace, "read_policy", return_value=memory_trace.TracesOff("fixture")))
        _ = self.enterContext(mock.patch.object(unit_labels, "unit_labels_for", return_value={}))
        _ = self.enterContext(mock.patch.object(memory_feed, "host_name", return_value=FIXTURE_MACHINE))
        _ = self.enterContext(mock.patch.object(memory_feed, "PROC", self.root / "proc"))
        _ = self.enterContext(mock.patch.object(memory_feed, "SYS_BLOCK", self.root / "sys" / "block"))
        # The live jobserver and its journal stay out of the tests: 12 GiB floor, 4 free of 31 tokens.
        _ = self.enterContext(mock.patch.object(memory_feed, "stevie_output", return_value="12288\n4\n31\n"))
        _ = self.enterContext(mock.patch.object(memory_feed, "request_token_dump",
            return_value="Job type reload is not applicable for unit steve.service."))
        _ = self.enterContext(mock.patch.object(memory_feed, "steve_journal", return_value=""))
        _ = self.enterContext(mock.patch.object(memory_feed, "CGROUP", self.root / "cgroup"))
        _ = self.enterContext(mock.patch.object(charts, "page_data", return_value=report_fixture()))
        _ = self.enterContext(mock.patch.object(queue_view, "mac_reading_path", return_value=self.root / "mac-builds.json"))
        _ = self.enterContext(mock.patch.object(queue_view, "refresh_mac_builds"))
        _ = self.enterContext(mock.patch.object(target_availability, "read_snapshots", return_value=()))
        _ = self.enterContext(mock.patch.object(scheduled_runs.ScheduledRuns, "refresh",
                                               return_value={"read_at": READ_AT.timestamp(), "zone": "UTC", "jobs": []}))
        _ = self.enterContext(mock.patch.object(scheduled_runs, "start_refresh",
                                               side_effect=self.finished_schedule_refresh))

    @staticmethod
    def finished_schedule_refresh(reader: scheduled_runs.ScheduledRuns,
                                  now: datetime) -> Future[scheduled_runs.Timeline]:
        future: Future[scheduled_runs.Timeline] = Future()
        future.set_result(reader.refresh(now))
        return future

    def test_unplaced_mac_runs_appear_on_the_page_and_send_one_message(self) -> None:
        from scripts.buildlog import mac_idle

        baseline = captured_reading()
        for label in ("placement episode/attempt", "user", "hana-ci", "unplaced"):
            with self.subTest(label=label):
                build = queue_view.MacBuild(710001, "/Mac/hana", baseline.explanation.now - 30,
                    "cargo build -p hana", "hana", gate_label=queue_view.parse_gate_label(label),
                    gate_placement=label.removeprefix("placement ") if label.startswith("placement ") else "")
                unplaced = (queue_view.UnplacedMacRun(build.pid, build.started_at, build.command),) if label == "unplaced" else ()
                reading = queue_view.MacBuildReading(baseline.explanation.now, (build,), unplaced_runs=unplaced)
                notified: set[tuple[int, float]] = set()
                with (mock.patch.object(mac_idle, "notify_build_queue", return_value=True) as send,
                      mock.patch.object(queue_view, "read_mac_builds", return_value=reading),
                      mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(baseline)),
                      mock.patch.object(memory_feed, "mac_build_units", return_value={})):
                    page = memory_feed.reading()
                    memory_feed.notify_unplaced_mac_runs(reading, notified)
                    memory_feed.notify_unplaced_mac_runs(reading, notified)
                    self.assertEqual(send.call_count, 1 if label == "unplaced" else 0)
                    row = next(row for row in page["walk"] if row["pid"] == build.pid)
                    if label.startswith("placement "):
                        self.assertNotIn("placement", row["name"])
                        self.assertEqual(cast(memory_feed.MacBuildRow, row)["gate_label"], label)
                    else:
                        self.assertIn(label, row["name"])
                    if label == "unplaced":
                        self.assertIn("pid 710001", str(send.call_args))
                        self.assertIn("Mac unplaced run: pid 710001", page["mac_idle_alert"])
                        first_key = cast(mac_idle.OutageMessage, send.call_args.kwargs["identity"]).key
                        next_run = queue_view.UnplacedMacRun(build.pid, build.started_at + 0.00001, build.command)
                        memory_feed.notify_unplaced_mac_runs(replace(reading, unplaced_runs=(next_run,)), notified)
                        self.assertEqual(send.call_count, 2)
                        self.assertNotEqual(first_key, cast(mac_idle.OutageMessage, send.call_args.kwargs["identity"]).key)
                        newer = (queue_view.UnplacedMacRun(710002, build.started_at, "rustc source.rs"),
                                 queue_view.UnplacedMacRun(710003, build.started_at, "cargo nextest run"))
                        memory_feed.notify_unplaced_mac_runs(replace(reading, unplaced_runs=newer), notified)
                        self.assertEqual(send.call_count, 3)
                        self.assertIn("pid 710002", cast(str, send.call_args.args[0]))
                        self.assertIn("pid 710003", cast(str, send.call_args.args[0]))
                        memory_feed.notify_unplaced_mac_runs(replace(reading, unplaced_runs=newer), notified)
                        self.assertEqual(send.call_count, 3)

    def test_mac_script_sources_report_each_program_once(self) -> None:
        alert_holder = duty_holder_fixture(staff.Duty.BUILD_QUEUE_ALERTS)
        build = queue_view.MacBuild(410, "/Mac/hana", 100, "cargo build --api-key fixture-key", "hana")
        record = queue_view.mac_build_record(build)
        nightly = queue_view.mac_build_from_record({**record, "script_source": {
            "program": "/bin/nightly", "parent_pid": 309, "parent_command": "/bin/zsh nightly.sh 'X-Api-Key: fixture-key'"}})
        retry = replace(nightly, pid=411, started_at=200)
        other = queue_view.mac_build_from_record({**record, "pid": 412, "script_source": {
            "program": "/bin/check", "parent_pid": 310, "parent_command": "/bin/check"}})
        reading = queue_view.MacBuildReading(250, (nightly, retry, other))

        def inline_thread(*, target: Callable[[admission_state.SourceAlert], None],
                          args: tuple[admission_state.SourceAlert], name: str, daemon: bool) -> mock.Mock:
            self.assertEqual(name, "admission-source-refusal")
            self.assertTrue(daemon)
            return mock.Mock(start=lambda: target(*args))

        with (staff.supplied_snapshot(staff.StaffSnapshot((alert_holder,))),
              mock.patch("scripts.accounts.outage_alerts._path", return_value=self.root / "alert-ledger.json"),
              mock.patch.object(admission_alerts, "threading", mock.Mock(Thread=inline_thread)),
              mock.patch.object(admission_alerts, "send_admission_alert", return_value=True) as send):
            memory_feed.notify_mac_script_sources(reading)
            memory_feed.notify_mac_script_sources(replace(reading, read_at=300))
            self.assertEqual(send.call_count, 2)
            messages = [cast(str, call.args[1]) for call in send.call_args_list]
            self.assertEqual([call.args[0] for call in send.call_args_list], [f"staff:{alert_holder.id}"] * 2)
            self.assertIn("Machine: mac.", messages[0])
            self.assertIn("Command: cargo.\nProcess: 410 cargo. Parent: 309 zsh.", messages[0])
            self.assertNotIn("fixture-key", messages[0])
            self.assertIn("Parent: 310 check.", messages[1])
            self.assertEqual(outage_alerts.clear_prefix(
                admission_alerts.SourceLocation("hana", "/Mac/hana").alert_prefix, time.time() + 1), 2)

    def configure(self, *, seconds: float = 0.125) -> None:
        _ = write_config_fixture(self.configuration,
                                 f"output_folder={self.output}\n# range: 5e-324..\ninterval_seconds={seconds}\n"
                                 + "history_days=7\nswap_rows=6\nreport_refresh_seconds=300\n"
                                 + "other_rows=6\ntoken_dump_seconds=10\nstevie_program=/run/current-system/sw/bin/stevie\n")

    def configure_console(self, age_limit: int = 15) -> None:
        settings = {"round_trip_limit": 1, "render_limit": 1, "reading_delay": 1, "builds.age_limit": age_limit}
        _ = (self.root / "console.conf").write_text("".join(
            f"# range: 0.001..86400\nstatus.{key}_seconds={value}\n" for key, value in settings.items()))

    def expected_page(self, seconds: float = 0.125) -> str:
        page = memory_feed.page_document(seconds)
        self.assertIn(console_theme.TOKENS, page)
        self.assertIn(f"const SECONDS = {json.dumps(seconds)};", page)
        self.assertIn(f"const buildLimitIcons = {json.dumps(memory_feed.build_limit_icons())};", page)
        self.assertNotRegex(page, r"__[A-Z_]+__")
        return page

    def test_page_sections_open_from_heading_buttons(self) -> None:
        page = self.expected_page()
        # The user, 11-22: the swap, Top 3 costs and leftover process sections are icon buttons at the top right;
        # each button has a tooltip and opens its section in a dialog.
        sections = (("builds-swap", "Swap and memory pressure", "memory-stick",
                     ("pressure-reason", "gauges", "gf-some", "gl-some", "gv-some", "limit-some", "gf-full", "gl-full",
                      "gv-full", "limit-full", "swap-sum", "gf-swap", "gv-swap", "swap-reserve", "swaprows")),
                    ("builds-costs", "Top 3 costs", "chart-bar-decreasing", ("report-top", "cost-window", "top-costs")),
                    ("builds-leftovers", "Leftover processes", "ghost", ("leftover-rows",)))
        actions = page[page.index('<div class="page-heading-actions" data-page-actions>'):page.index("</div>", page.index("data-page-actions>"))]
        self.assertEqual(re.findall(r'<button [^>]*>', actions), [
            f'<button type="button" class="page-action" data-page-action="{action}" aria-label="{label}" '
            + f'title="{label}" aria-haspopup="dialog" aria-controls="{action}-dialog">'
            for action, label, _icon, _ids in sections])
        self.assertEqual(re.findall(r'class="lucide lucide-([a-z-]+)"', actions), [icon for _action, _label, icon, _ids in sections])
        main = page[page.index("<main"):page.index("</main>")]
        positions = [main.index(f'id="{element}"') for element in ("pill", "build-limits", "targets", "barwrap")]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(page.count(page_frame.CONSOLE_DIALOG_ASSETS), 1)
        for action, label, _icon, ids in sections:
            start = page.index(f'<dialog id="{action}-dialog" aria-labelledby="{action}-title" data-console-dialog>')
            dialog = page[start:page.index("</dialog>", start)]
            self.assertIn(f'<h2 id="{action}-title">', dialog)
            self.assertIn(label, dialog)
            for element in ids:
                self.assertIn(f'id="{element}"', dialog)
                self.assertNotIn(f'id="{element}"', main)
        for removed in ('id="swap"', 'id="report-charts"', 'id="leftovers"', 'href="#swap"'):
            self.assertNotIn(removed, page)
        self.assertIn('id="pill" data-tip="pill" aria-haspopup="dialog" aria-controls="builds-swap-dialog"', main)
        start = page.index("function renderLeftovers(")
        end = page.index("\n}\n", start) + len("\n}\n")
        render = page[start:end]
        javascript = render + """
const elements = {};
const $ = id => (elements[id] ??= {innerHTML: ""});
const shownReading = () => ({leftoverReadings: new Map()});
renderLeftovers({leftovers: []});
process.stdout.write($("leftover-rows").innerHTML);
"""
        executable = node_executable()
        result = subprocess.run([executable, "-e", javascript], text=True, capture_output=True,
            timeout=test_hang_guard.TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "No leftover processes.")

    def test_build_limits_card_is_above_memory_card_in_chrome(self) -> None:
        chrome = shutil.which("google-chrome")
        if chrome is None:
            self.skipTest("Chrome is required for the Builds page layout check.")
        background = limits_view.Background(frozenset(), limits_view.Metric("money", None, None, "USD"))
        with mock.patch.object(queue_snapshot, "read_view_snapshot",
                               return_value=fixture_published_view(reservation_reading())):
            reading = memory_feed.page_json(memory_feed.reading(limit_source=lambda _: background))
        probe = """
<output id="result"></output>
<script>
render(__READING__);
const limits = document.getElementById("build-limits").getBoundingClientRect();
const memory = document.getElementById("barwrap").closest(".card").getBoundingClientRect();
document.getElementById("result").textContent =
  limits.height > 0 && memory.height > 0 && limits.bottom <= memory.top;
</script>
""".replace("__READING__", reading)
        page = self.root / PAGE_NAME
        _ = page.write_text(self.expected_page(0).replace("</body>", probe + "</body>"))
        result = chrome_page_dom(chrome, page.as_uri(), (1440, 900))
        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout.partition('<output id="result">')[2].partition("</output>")[0]
        self.assertEqual(output, "true")

    def test_converted_rows_show_their_hosts_without_charging_remote_memory_locally(self) -> None:
        baseline = reservation_reading()
        reading = with_converted_executions(baseline)
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            page = memory_feed.reading()
        remote = [row for row in page["walk"] if "used" in row and "counted" in row and "reserved" in row and row.get("machine") in
                  ("fixture-mac", "fixture-ssh", "uncertain-mac")]
        self.assertEqual(len(remote), 3)
        self.assertEqual({row.get("machine") for row in remote}, {"fixture-mac", "fixture-ssh", "uncertain-mac"})
        self.assertTrue(all(row["counted"] == 0 and row["reserved"] == 0 for row in remote))
        self.assertTrue(all(isinstance(row["used"], admission_records.RunUseUnavailable) for row in remote))
        uncertain, = [row for row in remote if row.get("machine") == "uncertain-mac"]
        self.assertIsInstance(uncertain["pid"], admission_records.PidNotRecorded)
        self.assertEqual(uncertain["state"], "uncertain")
        self.assertEqual(reading.explanation.room, baseline.explanation.room)

    def gate_wait_page(self, guest: placement.HostEligibility) -> memory_feed.MemoryPage:
        return self.placement_wait_page("/fixture/claude_commands", gate_candidates(guest))

    def placement_wait_page(self, folder: str,
                            candidates: tuple[placement.CandidateEligibility, ...], *,
                            selection: placement.GateTargets | None = None,
                            remote: tuple[str, ...] = ()) -> memory_feed.MemoryPage:
        base = captured_reading()
        waiter = GatePlacementWaiter(8100, "gate-session", "fixture gate", "gate", folder,
            base.explanation.now - 30, admission_records.GIB, admission_records.NeedsMemory(),
            job=StepJob("gate"), placement_candidates=candidates, gate_targets=selection, placement_targets=remote)
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(replace(base, view=replace(base.view, waiting=(waiter,))))):
            return memory_feed.reading()

    def machine_wait_pages(self, *, unnamed_mac_wait: bool = False
                           ) -> tuple[memory_feed.MemoryPage, memory_feed.MemoryPage, memory_feed.MemoryPage]:
        base = captured_reading()
        now = base.explanation.now
        local, guest, aws = gate_candidates(placement.AllowedHost())
        mac = replace(guest, destination=replace(guest.destination, target="mac", host="mac"),
                      eligibility=placement.TemporaryExclusion("busy"))
        aws = replace(aws, destination=replace(aws.destination, target="aws"),
                      eligibility=placement.TemporaryExclusion("cloud slots full"))
        main = GatePlacementWaiter(8100, "gate-session", "fixture gate", "gate", "/fixture/claude_commands",
            now - 30, admission_records.GIB, admission_records.NeedsMemory(), job=StepJob("gate"),
            placement_candidates=(local, mac, guest, aws))
        shared = replace(main, pid=8101, session_id="shared-gate", since=now - 120, placement_candidates=(local, mac))
        waits = (shared, *(admission_records.WaitingStep(8102 + index, f"mac-{index}", "fixture", "build",
                    "/fixture/claude_commands", now - 90 + index * 30, admission_records.GIB,
                    admission_records.StartSpacingWait(110), route=target_config.PinnedTarget("mac"))
                   for index in range(2)), main)
        if unnamed_mac_wait:
            unnamed = replace(waits[1], pid=8104, step="", folder="/", route=target_config.MAC_ONLY)
            waits = (*waits[:-1], unnamed, main)
        excluded_guest = replace(guest, eligibility=placement.FixedExclusion("repo"))
        after = (*waits[1:-1], replace(main, reason=admission_records.StartSpacingWait(110),
                                      placement_candidates=(local, mac, excluded_guest, aws)))
        no_targets = tuple(replace(candidate, eligibility=placement.FixedExclusion("repo"))
                           for candidate in main.placement_candidates)
        with mock.patch.object(memory_feed, "host_name", return_value="natedev"):
            pages: list[memory_feed.MemoryPage] = []
            for queue in (waits, after, (*after[:-1], replace(main, placement_candidates=no_targets))):
                reading = replace(base, view=replace(base.view, waiting=queue))
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
                    pages.append(memory_feed.reading())
        before_page, after_page, empty_target_page = pages
        return before_page, after_page, empty_target_page

    def test_waiting_places_and_reasons_follow_each_target(self) -> None:
        before, after, empty_targets = self.machine_wait_pages()
        original, = [row for row in before["waiters"] if row["pid"] == 8100]
        empty, = [row for row in empty_targets["waiters"] if row["pid"] == 8100]
        self.assertTrue(original.get("key"))
        self.assertEqual(original.get("key"), empty.get("key"))
        unsupported = "the target does not support this repository"
        cases: tuple[tuple[memory_feed.MemoryPage, list[tuple[str, int, str]], str], ...] = (
            (before, [("natedev", 2, "memory"), ("mac", 4, "the target is busy"), ("mac-linux", 1, "—"),
                      ("aws", 1, "AWS slot")], "aws: cloud slots full"),
            (after, [("natedev", 1, "its turn"), ("mac", 3, "the target is busy"), ("aws", 1, "AWS slot")],
             f"mac-linux: {unsupported} · aws: cloud slots full"),
            (empty_targets, [], f"natedev: {unsupported} · mac-linux: {unsupported} · aws: {unsupported}"),
        )
        for page, expected, because in cases:
            main = next(row for row in page["waiters"] if row["pid"] == 8100)
            self.assertEqual(main.get("targets"), [machine for machine, _, _ in expected])
            self.assertEqual(main["machine_waits"],
                             [memory_feed.MachineWait(machine=machine, place=place, reason=reason)
                              for machine, place, reason in expected])
            self.assertEqual(main.get("because"), because)
        native = next(row for row in before["waiters"] if row["pid"] == 8102)
        self.assertEqual(native["machine_waits"], [memory_feed.MachineWait(machine="mac", place=2, reason="its turn")])
        with mock.patch.object(target_availability.MacRoutes, "holds", return_value="") as holds:
            with_unnamed, _, _ = self.machine_wait_pages(unnamed_mac_wait=True)
        self.assertNotIn(mock.call("/"), holds.call_args_list)
        self.assertNotIn(8104, [row["pid"] for row in with_unnamed["waiters"]])
        main = next(row for row in with_unnamed["waiters"] if row["pid"] == 8100)
        self.assertIn(memory_feed.MachineWait(machine="mac", place=5, reason="the target is busy"), main["machine_waits"])
        move_before, move_confirmed = self.machine_move_pages()
        self.assertGreater(move_confirmed["read_at"], move_before["read_at"])
        for page, pids in ((move_before, [200, 201]), (move_confirmed, [201, 200])):
            with self.subTest(move_revision=page.get("move_revision")):
                rows = page["waiters"]
                self.assertEqual([row["pid"] for row in rows], pids)
                self.assertEqual([row["machine_waits"] for row in rows],
                                 [[memory_feed.MachineWait(machine="natedev", place=place, reason="memory")]
                                  for place in (1, 2)])
                self.assertEqual([row.get("place") for row in rows], [1, 2])

    def test_a_memory_wait_reason_shows_the_need_in_gib(self) -> None:
        # List 2698: the row said "needs 17712046080.0 GiB" because the need went in as bytes.
        base = with_wait_reason(captured_reading(), admission_records.NeedsMemory())
        first, = base.view.waiting
        first = replace(first, need=int(16.5 * admission_records.GIB))
        reading = replace(base, view=replace(base.view, waiting=(first,)))
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            page = memory_feed.reading()
        row, = [row for row in page["waiters"] if row.get("pid") == first.pid]
        self.assertRegex(str(row.get("reason")), r"^natedev: needs \d+\.\d GiB of memory; \d+\.\d GiB is free$")
        self.assertIn(f"needs {row.get('need', 0.0):.1f} GiB of memory", str(row.get("reason")))

    def machine_move_pages(self) -> tuple[memory_feed.MemoryPage, memory_feed.MemoryPage]:
        base = with_wait_reason(captured_reading(), admission_records.NeedsMemory())
        first, = base.view.waiting
        first = replace(first, route=target_config.PinnedTarget("natedev"))
        second = replace(first, pid=first.pid + 1, session_id="second")
        pages: list[memory_feed.MemoryPage] = []
        for index, steps in enumerate(((first, second), (second, first))):
            members = tuple(admission_records.QueueMoveMember(str(step.pid)) for step in steps)
            line = admission_records.QueueMoveLine(f"fixture-{index}", members)
            ordered = [(self.root / str(step.pid), gate.rank_waiter({
                "pid": step.pid, "since": step.since, "start_time": "wait-start", "need": step.need,
                "move_id": member.row_id}, admission_records.NormalOrder()))
                for step, member in zip(steps, members, strict=True)]
            reading = replace(base, view=replace(base.view, waiting=steps, move_line=line), ordered=ordered,
                              explanation=replace(base.explanation, now=base.explanation.now + index))
            with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
                pages.append(memory_feed.reading())
        before, confirmed = pages
        return before, confirmed

    def aws_slot_wait_page(self, *, reserve_first: bool, include_placement: bool = False) -> memory_feed.MemoryPage:
        base = cloud_reading(captured_reading())
        running, first = base.cloud
        second = replace(first, owner=wire.Owner(700003, "300"), since=first.since - 30)
        if reserve_first:
            running = replace(running, wait=wire.CloudSlotWait(1, 1, ReservedCloudSlot()))
        if include_placement:
            _, _, aws = gate_candidates(placement.AllowedHost())
            aws = replace(aws, destination=replace(aws.destination, target="aws"),
                          eligibility=placement.TemporaryExclusion("cloud slots full"))
            now = base.explanation.now
            before = GatePlacementWaiter(8100, "gate-before", "fixture gate", "gate", "/fixture/claude_commands",
                now - 300, admission_records.GIB, admission_records.ReadyForAdmission(), job=StepJob("gate"),
                placement_candidates=(aws,), placement_targets=("aws",))
            after = replace(before, pid=8101, session_id="gate-after", since=now - 5)
            base = replace(base, view=replace(base.view, waiting=(before, after)))
        reading = replace(base, cloud=(running, first, second))
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            return memory_feed.reading()

    def test_aws_slot_places_follow_the_published_cloud_order(self) -> None:
        slots: list[tuple[int, int | ReservedCloudSlot, str]] = [(700002, 1, "AWS slot"), (700003, 2, "AWS slot")]
        with_launch = [(700001, ReservedCloudSlot(), "launch"), *slots]
        cases = ((False, False, slots), (True, False, with_launch),
                 (True, True, [(8100, 1, "AWS slot"), *with_launch, (8101, 2, "AWS slot")]))
        for reserve_first, include_placement, waits in cases:
            with self.subTest(reserve_first=reserve_first, include_placement=include_placement):
                rows = self.aws_slot_wait_page(reserve_first=reserve_first, include_placement=include_placement)["waiters"]
                self.assertEqual([row["pid"] for row in rows], [pid for pid, _, _ in waits])
                self.assertEqual([row["machine_waits"] for row in rows],
                                 [[memory_feed.MachineWait(machine="aws", place=place, reason=reason)]
                                  for _, place, reason in waits])

    def test_gate_reasons_show_for_local_defaults_and_remote_waits(self) -> None:
        local, guest, _scaler = gate_candidates(placement.TemporaryExclusion("busy"))
        local_only = placement.GateTargets(("natedev",), (("mac-linux", "off"), ("aws", "off")))
        defaults = placement.GateTargets(("natedev", "mac-linux"), (("aws", "off"),))
        remote = placement.GateTargets(("mac-linux",), (("natedev", "off"), ("aws", "off")))
        cases = (
            (local_only, (local,), (), "mac-linux: the target is off · aws: the target is off"),
            (defaults, (local, replace(guest, eligibility=placement.AllowedHost())), (), "aws: the target is off"),
            (remote, (guest,), ("mac-linux",),
             "natedev: the target is off · mac-linux: the target is busy · aws: the target is off"),
            (None, (local,), (),
             "mac-linux: the queue did not record a reason · aws: the queue did not record a reason"),
        )
        for selection, candidates, remote_names, because in cases:
            with self.subTest(selection=selection):
                page = self.placement_wait_page("/fixture/claude_commands", candidates,
                                                selection=selection, remote=remote_names)
                row, = page["waiters"]
                self.assertEqual(row.get("because"), because)
                if remote_names:
                    self.assertEqual(row.get("targets"), list(remote_names))
                    self.assertEqual(row["reason"], "waiting for mac-linux")
                payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                waiting = cast(list[dict[str, object]], payload["waiters"])
                waiting[0]["head_room"] = {"unavailable": True}
                tips, _table = self.render_assignment_table(payload)
                self.assertIn(because, "\n".join(tips["waiters"][0]))

    def test_a_missing_aws_lane_keeps_its_setting_in_the_hover_details(self) -> None:
        local, _, aws = gate_candidates(placement.AllowedHost())
        missing = target_config.MissingLane("lanes.claude-aws.claude_commands")
        for reason in (missing.reason(), f"/fixture/build_targets.conf: {missing.key}='<missing>': key is missing"):
            with self.subTest(reason=reason):
                excluded = replace(aws, eligibility=placement.FixedExclusion(reason))
                page = self.placement_wait_page("/fixture/claude_commands", (local, excluded))
                payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                tips, _ = self.render_assignment_table(payload)
                hover = "\n".join(tips["waiters"][0])
                self.assertIn(f"AWS: no lane set\nDetails\n{missing.key} in build_targets.conf", hover)

    def test_mac_only_wait_row_names_the_run_that_holds_cleanup(self) -> None:
        reason = "held by submitting-session hana run (cleanup)"
        candidate = placement.CandidateEligibility(
            placement.PlacementDestination("mac", "mac", "fixture-mac", RepositoryScope("hana")),
            placement.TemporaryExclusion(reason))
        page = self.placement_wait_page("/fixture/hana", (candidate,), remote=("mac",))
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        tips, table = self.render_assignment_table(payload)
        expected = f"mac: {reason}"
        # nate, 12-16 (L2918): the row shows the machine as its icon, not its name in words.
        self.assertIn(f'<span class="wait-note" data-candidate-reasons="">[mac] {reason}</span>', icons_as_names(table))
        self.assertIn(expected, "\n".join(tips["waiters"][0]))

    def test_waiting_gate_note_and_hover_explain_the_daily_spending_limit(self) -> None:
        local, guest, scaler = gate_candidates(placement.TemporaryExclusion("busy"))
        aws = replace(scaler, destination=replace(scaler.destination, target="claude-aws"),
                      eligibility=placement.TemporaryExclusion("daily_limit"))
        page = self.placement_wait_page("/fixture/claude_commands", (local, guest, aws))
        row, = page["waiters"]
        self.assertIn("claude-aws: the daily spending limit is reached", row.get("candidate_reasons", ""))
        self.assertIn("aws: the daily spending limit is reached", row.get("because", ""))

    def test_running_gate_reasons_use_saved_eligibility_and_the_actual_machine(self) -> None:
        local, guest, scaler = gate_candidates(placement.AllowedHost())
        aws = replace(scaler, destination=replace(scaler.destination, target="claude-aws"),
                      eligibility=placement.TemporaryExclusion("daily_limit"))
        guest = replace(guest, eligibility=placement.TemporaryExclusion("busy"))
        selection = placement.GateTargets(("natedev", "mac-linux", "claude-aws"), ())
        base = reservation_reading(project="claude_commands")
        step = replace(base.view.running[0], step="gate", job=StepJob("test-all"),
            placement_candidates=(local, guest, aws), gate_targets=selection)
        entry = replace(base.explanation.running[0], step=step)
        base = replace(base, view=replace(base.view, running=(step,)),
            explanation=replace(base.explanation, running=(entry,)))
        reading = cloud_reading(base)
        aws_only = placement.GateTargets(("claude-aws",), (("natedev", "off"), ("mac-linux", "off")))
        reading = replace(reading, cloud=tuple(replace(row, identity=replace(row.identity, gate_targets=aws_only))
                                               for row in reading.cloud))
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(memory_feed, "host_name", return_value="natedev")):
            page = memory_feed.reading()
        assert isinstance(step.run, LiveBuildRun)
        row = next(row for row in page["walk"] if row["pid"] == step.run.pid)
        self.assertEqual(row.get("because"), "mac-linux: the target is busy · aws: the daily spending limit is reached")
        cloud_rows = [row for row in (*page["walk"], *page["waiters"]) if row.get("kind") == "cloud"]
        self.assertEqual(len(cloud_rows), 2)
        for cloud in cloud_rows:
            self.assertEqual(cloud.get("because"), "natedev: the target is off · mac-linux: the target is off")
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        tips, table = self.render_assignment_table(payload)
        cells = dict(cast(list[tuple[str, str]],
            re.findall(r'<tr[^>]*data-tip="row:([^"]+)"[^>]*>(.*?)</tr>', table, flags=re.S)))
        self.assertEqual(machine_icons(cells[str(row.get("key"))]), [("run", "natedev")])
        self.assertIn(str(row.get("because")), "\n".join(tips["walk"][page["walk"].index(row)]))

    def test_a_fixed_guest_exclusion_is_not_a_target_and_the_route_fit_names_the_targets(self) -> None:
        row, = self.placement_wait_page("/fixture/hana", gate_candidates(placement.FixedExclusion("repo")))["waiters"]
        route_fit, = self.placement_wait_page("/fixture/hana", ())["waiters"]
        self.assertNotIn("mac-linux", row.get("targets", []))
        self.assertNotIn("mac-linux", row.get("runs_on", ""))
        # The queue's own candidates name the machines; the route fit keeps only the reason (L2918).
        self.assertEqual((row.get("runs_on"), row.get("targets"), row.get("because")),
                         ("natedev or hana-gpu", ["natedev", "hana-gpu"], route_fit.get("because")))

    def test_an_allowed_guest_is_a_target_and_a_fixed_exclusion_is_not(self) -> None:
        candidates = tuple(replace(candidate, eligibility=placement.FixedExclusion("offload_exclude"))
                           if candidate.destination.target == "hana-gpu" else candidate
                           for candidate in gate_candidates(placement.AllowedHost()))
        row, = self.placement_wait_page("/fixture/claude_commands", candidates)["waiters"]
        self.assertEqual(row.get("targets"), ["natedev", "mac-linux"])
        self.assertEqual(row.get("runs_on"), "natedev or mac-linux")

    def test_gate_wait_row_lists_every_named_machine_once(self) -> None:
        page = self.gate_wait_page(placement.AllowedHost())
        row, = page["waiters"]
        self.assertEqual(row.get("targets"), ["natedev", "mac-linux", "hana-gpu"])
        self.assertEqual(row.get("runs_on"), "natedev or mac-linux or hana-gpu")
        self.assertEqual(row.get("because"), "")
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        _tips, table = self.render_assignment_table(payload)
        self.assertEqual(table.count(f'data-tip="wait:{row.get("key")}" tabindex="0"'), 1)
        rows = dict(cast(list[tuple[str, str]], re.findall(r'<tr[^>]*data-tip="wait:([^"]+)"[^>]*>(.*?)</tr>', table, flags=re.S)))
        self.assertEqual(machine_icons(rows[str(row.get("key"))]), [("dim", "natedev"), ("dim", "mac-linux"), ("dim", "hana-gpu")])

    def test_gate_wait_row_shows_the_recorded_mac_linux_exclusion(self) -> None:
        for guest in (placement.TemporaryExclusion("backoff until 15:30 EST"),
                      placement.EvidenceNeeded("unreadable record"),
                      placement.TemporaryExclusion("the Mac does not answer")):
            with self.subTest(guest=guest):
                row, = self.gate_wait_page(guest)["waiters"]
                self.assertEqual(row.get("because"), f"mac-linux: {guest.reason}")
                self.assertEqual(row.get("targets"), ["natedev", "mac-linux", "hana-gpu"])
        page = self.gate_wait_page(placement.TemporaryExclusion("backoff until 15:30 EST"))
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        tips, _table = self.render_assignment_table(payload)
        self.assertIn("mac-linux: backoff until 15:30 EST", "\n".join(tips["waiters"][0]))
        waiters = cast(list[dict[str, object]], payload["waiters"])
        waiters[0]["head_room"] = {"unavailable": True}
        unavailable_tips, _table = self.render_assignment_table(payload)
        self.assertIn("mac-linux: backoff until 15:30 EST", "\n".join(unavailable_tips["waiters"][0]))

    def test_gate_wait_row_gives_one_reason_for_each_refused_target(self) -> None:
        aws = placement.TemporaryExclusion("daily_limit")
        for guest, because in ((placement.TemporaryExclusion("busy"),
                                "mac-linux: the target is busy · aws: the daily spending limit is reached"),
                               (placement.AllowedHost(), "aws: the daily spending limit is reached")):
            with self.subTest(guest=guest):
                candidates = tuple(replace(candidate, eligibility=aws) if candidate.destination.target == "hana-gpu"
                                   else candidate for candidate in gate_candidates(guest))
                row, = self.placement_wait_page("/fixture/claude_commands", candidates)["waiters"]
                self.assertEqual(row.get("because"), because)
                self.assertEqual(row.get("targets"), ["natedev", "mac-linux", "hana-gpu"])

    def test_native_mac_gate_row_keeps_named_targets_and_guest_exclusion(self) -> None:
        base = captured_reading()
        now = base.explanation.now
        scope = RepositoryScope("claude_commands")
        native = placement.CandidateEligibility(placement.PlacementDestination("mac", "mac", "mac", scope),
                                               placement.AllowedHost())
        step = GatePlacementStep("gate-session", "fixture gate", "gate", "/Mac/claude_commands", 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=8200, started_at=now - 30, assignment_host="mac", mac_placement="episode/native-attempt",
            job=StepJob("gate"), placement_candidates=(native, *gate_candidates(placement.TemporaryExclusion("not answering"))))
        reading = replace(base, view=replace(base.view, running=(step,)))
        build = queue_view.MacBuild(8202, step.folder, step.started_at, "gate", "claude_commands",
            gate_label=queue_view.MacGateLabel.PLACEMENT, gate_placement=step.mac_placement)
        other = replace(build, pid=8203, gate_placement="episode/other-attempt")
        mac = queue_view.MacBuildReading(now, (build, other))
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(queue_view, "read_mac_builds", return_value=mac),
              mock.patch.object(memory_feed, "mac_build_units", return_value={})):
            page = memory_feed.reading()
        row = next(row for row in page["walk"] if row["pid"] == build.pid)
        self.assertEqual(row.get("targets"), ["mac", "natedev", "mac-linux", "hana-gpu"])
        self.assertEqual(row.get("because"), "mac-linux: not answering")
        unrelated = next(row for row in page["walk"] if row["pid"] == other.pid)
        self.assertNotIn("targets", unrelated)
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        tips, table = self.render_assignment_table(payload)
        text = "\n".join(tips["walk"][page["walk"].index(row)])
        self.assertIn("mac-linux: not answering", text)
        self.assertIn("Targets  mac or natedev or mac-linux or hana-gpu", text)
        rows = dict(cast(list[tuple[str, str]], re.findall(r'<tr[^>]*data-tip="row:([^"]+)"[^>]*>(.*?)</tr>', table, flags=re.S)))
        self.assertEqual(machine_icons(rows[str(row.get("key"))]), [("run", "mac")])

    def test_consumed_guest_gate_uses_the_recorded_job_and_owner(self) -> None:
        now = 200_000.0
        step = GatePlacementStep("gate-session", "phases", "gate", "/fixture/claude_commands", 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=admission_records.PidNotRecorded(), started_at=now - 30, unit="phases",
            assignment_host="guest", assignment_target="mac-linux", job=StepJob("test-affected"),
            placement_candidates=gate_candidates(placement.AllowedHost()))
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(captured_reading(running=(step,)))):
            page = memory_feed.reading()
        (row,) = (cast(memory_feed.RunRow, row) for row in page["walk"] if row.get("guest_unconfirmed"))
        self.assertEqual(row["title"], {"unit": "phases", "step": "test affected"})
        self.assertEqual((row.get("caller"), row.get("machine"), row["state"]),
                         ("phases", "mac-linux", "running"))

    def test_a_test_run_row_gets_kill_through_its_copies_run(self) -> None:
        # List 1010: the service names the copies.py run of a test run; Kill stops that run.
        now = 200_000.0
        step = GatePlacementStep("gate-session", "phases", "gate", "/fixture/claude_commands", 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=admission_records.PidNotRecorded(), started_at=now - 30, unit="phases",
            assignment_host="guest", assignment_target="mac-linux", job=StepJob("test-affected"),
            placement_candidates=gate_candidates(placement.AllowedHost()),
            owner_run=LiveBuildRun(4242, "77", 0.0))
        run = kill_action.GateRunCandidate(4242, "77", "gate-session", "test affected")

        def target(candidate: kill_action.GateRunCandidate, *_: object) -> kill_action.GateKillTarget:
            self.assertEqual(candidate, run)
            return kill_action.GateKillTarget(candidate, kill_action.GateChild(4243, "78"), staff.StaffId("phases-id"),
                                              "phases, a unit director", "phases", "unit director")

        def no_route(*_: object) -> kill_action.NoStopRoute:
            return kill_action.NoStopRoute()

        routes: tuple[tuple[Callable[..., object], str | None], ...] = ((target, run.reference), (no_route, None))
        for route, expected in routes:
            with (self.subTest(expected=expected),
                  mock.patch.object(queue_snapshot, "read_view_snapshot",
                                    return_value=fixture_published_view(captured_reading(running=(step,)))),
                  mock.patch.object(memory_feed, "host_name", return_value="natedev"),
                  mock.patch.object(gate, "process_table", return_value={}),
                  mock.patch.object(kill_action, "gate_target", side_effect=route)):
                page = memory_feed.reading()
            (row,) = (cast(memory_feed.RunRow, row) for row in page["walk"] if row.get("guest_unconfirmed"))
            self.assertEqual(row.get("kill_ref"), expected)

    def test_a_natedev_test_run_row_gets_kill_through_its_copies_run(self) -> None:
        # List 1010 row c: a test run on natedev stops through its copies.py run, as a guest test run does.
        reservation = memory_tests.ProgressKeepAsideTests.reservation("gate")
        memory = admission_records.MeasuredMemory(2 * admission_records.GIB,
                                                  anonymous=admission_records.AnonymousRunUse(admission_records.GIB))
        inputs = memory_tests.ProgressKeepAsideTests.inputs((reservation,), (memory,))
        inputs = replace(inputs, running=(replace(inputs.running[0], session_id="gate-session",
            job=StepJob("test-affected"), owner_run=LiveBuildRun(4242, "77", 0.0)),))
        reading = gate.queue_read_from(inputs, admission_policy_fixture())
        run = kill_action.GateRunCandidate(4242, "77", "gate-session", "test affected")

        def target(candidate: kill_action.GateRunCandidate, *_: object) -> kill_action.GateKillTarget:
            self.assertEqual(candidate, run)
            return kill_action.GateKillTarget(candidate, kill_action.GateChild(4243, "78"), staff.StaffId("phases-id"),
                                              "phases, a unit director", "phases", "unit director")

        def no_route(*_: object) -> kill_action.NoStopRoute:
            return kill_action.NoStopRoute()

        routes: tuple[tuple[str, Callable[..., object], str | None], ...] = (
            ("natedev", target, run.reference), ("natedev", no_route, None), ("mac", target, None))
        for machine, route, expected in routes:
            with (self.subTest(machine=machine, expected=expected),
                  mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                  mock.patch.object(memory_feed, "host_name", return_value=machine),
                  mock.patch.object(gate, "process_table", return_value={}),
                  mock.patch.object(kill_action, "gate_target", side_effect=route)):
                page = memory_feed.reading()
            row, = [row for row in page["walk"] if not row.get("between_steps")]
            self.assertEqual(row.get("kill_ref"), expected)

    def test_guest_gate_progress_comes_from_the_placement_sidecar(self) -> None:
        from scripts.build_queue.placement_test_support import (
            PlacementFixture, assignment_for, consume_guest_permission, guest_gate, mac_linux_and_natedev_request,
            publish_candidate,
        )

        for sidecar_state in ("empty", "missing file", "written counter"):
            with self.subTest(sidecar=sidecar_state):
                readings: list[queue_snapshot.PublishedView] = []
                with PlacementFixture() as fixture:
                    request = mac_linux_and_natedev_request(fixture, natedev=False)
                    assert isinstance(request.local, wire.LocalAdmissionContext)
                    sidecar = fixture.root / "gate.cgroup"
                    request = replace(request, identity=replace(request.identity, step="gate",
                        unit="phases", job=StepJob("test-affected")), local=replace(request.local,
                        sidecar="" if sidecar_state == "empty" else str(sidecar)))
                    if sidecar_state == "written counter":
                        progress_profile.publish_counter(sidecar, progress_profile.ProgressCounter("modules", 7, 12))
                    _ = publish_candidate(fixture, request)
                    assignment = assignment_for(fixture, request)
                    granted, = consume_guest_permission(fixture, assignment, guest_gate(fixture, assignment))
                    assert isinstance(granted, wire.FirstAuthorization), granted
                    execution = execution_identity.ObservedExecution(execution_identity.ProcessExecution(
                        assignment.destination.host, "host-generation-a", 700001, "guest-start"))
                    for confirmed in (False, True):
                        if confirmed:
                            _ = fixture.server.handle_request(
                                wire.ExecutionReport("guest-running", assignment, granted.claim, execution))
                        _ = fixture.run_pass()
                        readings.append(queue_snapshot.read_view_snapshot(fixture.state_dir))

                for confirmed, reading in zip((False, True), readings, strict=True):
                    with self.subTest(confirmed=confirmed):
                        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=reading):
                            page = memory_feed.reading()
                        row, = [row for row in page["walk"] if row.get("machine") == "mac-linux"]
                        self.assertEqual(bool(row.get("guest_run")), confirmed)
                        self.assertEqual(bool(row.get("guest_unconfirmed")), not confirmed)
                        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                        tips, table = self.render_assignment_table(payload)
                        if sidecar_state == "written counter":
                            self.assertEqual(row.get("progress", {}).get("phase"), "testing")
                            # List 1093: a running row colors its Stage and Done cells by the stage and the share done.
                            self.assertIn('<td class="place" data-stage="testing">testing</td><td class="done" data-stage="testing"'
                                          + ' style="--done-mix:70.8%">58.3%</td>', table)
                            self.assertIn("Testing  7 of 12 modules", "\n".join(tips["walk"][page["walk"].index(row)]))
                        else:
                            self.assertIn('<td class="place">—</td><td class="done">—</td>', table)

    def test_kept_place_feed_keeps_its_number_and_formats_times_in_the_user_zone(self) -> None:
        reading = queued_reading(reservation_reading(), ())
        waiting = reading.view.waiting
        reading = replace(reading, view=replace(reading.view, waiting=(replace(waiting[0], took_place="failed"), *waiting[1:])))
        failed_at = datetime(2026, 11, 24, 6, 7, tzinfo=UTC).timestamp()
        kept = admission_records.HeldPlace("queue", "fixture", "lint", 85, failed_at, failed_at + 1800,
            "4242-99", ("natedev", "mac"), 1, "failed", failed_step="lint", position=2)
        reading = replace(reading, held_places=(kept,))
        publish_fixture_view(self.root / "buildlog" / "admission", reading, failed_at)
        with mock.patch.object(memory_feed, "user_zone", return_value=ZoneInfo("America/Los_Angeles")):
            page = memory_feed.reading()
        row, = page["held_places"]
        self.assertEqual((row["unit"], row["position"], row["targets"]), ("queue", 2, ("natedev", "mac")))
        self.assertEqual((row["failed_step"], row["failed_at"], row["kept_until"]), ("lint", "22:07 PST", "22:37 PST"))
        self.assertEqual([row.get("place") for row in page["waiters"]], [1, 3, 4, 5])
        self.assertEqual(page["waiters"][0].get("order_note"), "Took the place of its failed run.")
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        for kinds, badge in (({}, ""), ({"hana-gpu": "cpu"}, ' data-badge="🌸"')):
            with self.subTest(next_kind=kinds):
                held = {**row, "targets": ["hana-gpu"], "target_machine_kinds": kinds}
                _tips, table = self.render_assignment_table({**payload, "held_places": [held]})
                cell = table.split(f'data-tip="held:{row["key"]}" tabindex="0"', 1)[1].split("</tr>", 1)[0]
                self.assertEqual(machine_icons(cell), [("dim", "hana-gpu")])
                self.assertIn(f'data-machine="hana-gpu"{badge} role="img"', cell)
                self.assertIn('<use href="#machine-cloud">', cell)

    def test_failed_run_replacement_shows_the_full_wait_and_its_parts(self) -> None:
        base = queued_reading(reservation_reading(), ())
        now = base.explanation.now
        first, second = base.view.waiting[:2]
        retry = replace(first, since=now - 32 * 60, took_place="failed")
        ordinary = replace(second, since=retry.since)
        earlier = now - 77 * 60
        ordered: list[tuple[Path, admission_records.RankedWaiter]] = [
            (Path(f"/fixture/wait-{step.pid}"), {"pid": step.pid, "start_time": str(step.pid), "need": step.need,
                "since": step.since, "order_since": earlier, "order": admission_records.NormalOrder()})
            for step in (retry, ordinary)
        ]
        reading = replace(base, view=replace(base.view, waiting=(retry, ordinary)), ordered=ordered)
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            page = memory_feed.reading()
        retry_row, ordinary_row = page["waiters"]
        self.assertEqual(retry_row.get("failed_run_since"), earlier)
        self.assertNotIn("failed_run_since", ordinary_row)
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        tips, table = self.render_assignment_table(payload)
        for row, duration in ((retry_row, "1h 17m"), (ordinary_row, "32m")):
            key = memory_feed.step_key(row)
            cells = table.split(f'data-tip="wait:{key}" tabindex="0"', 1)[1].split("</tr>", 1)[0]
            self.assertIn(f'<td class="duration">{duration}</td>', cells)
        retry_tip, ordinary_tip = tips["waiters"]
        self.assertTrue(retry_tip[0].endswith("waiting 1h 17m"), retry_tip)
        self.assertIn("Failed run wait  45m\nNew run wait  32m", retry_tip[1])
        self.assertTrue(ordinary_tip[0].endswith("waiting 32m"), ordinary_tip)
        self.assertNotIn("Failed run wait", ordinary_tip[1])
        self.assertNotIn("New run wait", ordinary_tip[1])

    def test_kept_place_feed_names_the_verify_and_step_of_its_run(self) -> None:
        # List 834: a kept place fills the Verify and Step cells as a run row does.
        names = read_step_names()
        cases = (("verify-lint", "mend", ("lint", "mend")),
                 ("test-affected", "test-affected", ("", "test affected")),
                 ("verify-test", "", ("test", "")))
        for job, failed_step, expected in cases:
            with self.subTest(job=job):
                kept = admission_records.HeldPlace("queue", "fixture", job, 85, 90, 1890,
                    "4242-99", ("natedev",), 1, "failed", failed_step=failed_step, position=1)
                row = memory_feed.held_place_row(kept, UTC, names)
                self.assertEqual((row["verify"], row["step"]), expected)

    def test_kept_place_of_a_gate_run_names_its_job_and_never_gate(self) -> None:
        # List 834: nate saw "gate" as the step of a kept place. A run row shows its job, such as "test all".
        names = read_step_names()
        for job, shown in (("test-all", "test all"), ("test-modules", "test named"), ("test-affected", "test affected")):
            for failed_step in ("gate", "test-affected"):
                with self.subTest(job=job, failed_step=failed_step):
                    kept = admission_records.HeldPlace("linus", "claude_commands", job, 85, 90, 1890,
                        "4242-99", ("natedev",), 1, "failed", failed_step=failed_step, position=1)
                    row = memory_feed.held_place_row(kept, UTC, names)
                    self.assertEqual((row["verify"], row["step"], row["failed_step"]), ("", shown, shown))
        # A gate run that saved no job shows no step, never the program name.
        kept = admission_records.HeldPlace("linus", "claude_commands", "", 85, 90, 1890,
            "4242-99", ("natedev",), 1, "failed", failed_step="gate", position=1)
        row = memory_feed.held_place_row(kept, UTC, names)
        self.assertEqual((row["step"], row["failed_step"]), ("", ""))
        kept = admission_records.HeldPlace("linus", "claude_commands", "verify-lint", 85, 90, 1890,
            "4242-99", ("natedev",), 1, "failed", failed_step="mend", position=1)
        self.assertEqual(memory_feed.held_place_row(kept, UTC, names)["failed_step"], "mend")

    def test_kept_place_follows_a_ci_job_that_started_before_it(self) -> None:
        from scripts.build_queue import build_queue

        with AdmissionFixture(private=True) as fixture:
            fixture.free(0)
            fixture.hold_starts()
            now = fixture.clock.now()
            ci = replace(fixture.service_request(), job_start=admission_records.JobStart(now - 30))
            fixture.server.held_places = (admission_records.HeldPlace("queue", "fixture", "test-all", now - 20,
                now, now + 100, "4242-99", ("natedev",), 1, "failed"),)
            _ = fixture.server.handle_request(ci)
            published = queue_snapshot.read_view_snapshot(fixture.state_dir)
            ordered, = published.reading.ordered
            self.assertEqual(gate.waiter_order(ordered[1])[1], now - 30)
            self.assertEqual(ordered[1]["since"], now)

        publish_fixture_view(self.root / "buildlog" / "admission", published.reading, published.written_at)
        page = memory_feed.reading()
        kept, = page["held_places"]
        ci_row, = page["waiters"]
        self.assertEqual((ci_row["since"], ci_row.get("order_since")), (now, now - 30))
        self.assertEqual((ci_row.get("place"), kept["position"]), (1, 2))
        self.assertEqual([(number, step.pid) for number, step in build_queue.waiting_positions(published.reading).items()],
                         [(1, ci.owner.pid)])

    def test_queue_timeout_keeps_the_last_guest_row_in_running(self) -> None:
        now = 200_000.0
        step = GatePlacementStep("gate-session", "phases", "gate", "/fixture/claude_commands", 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=admission_records.PidNotRecorded(), started_at=now - 30, unit="phases",
            assignment_host="guest", assignment_target="mac-linux", job=StepJob("test-affected"))
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", side_effect=[
                  fixture_published_view(captured_reading(running=(step,))), wire.AdmissionUnavailable("queue read timed out")]),
              mock.patch.object(time, "sleep", side_effect=[None, FeedStopped]),
              self.assertRaises(FeedStopped)):
            _ = memory_feed.main([])
        payload = cast(dict[str, object], json.loads((self.output / "memory.json").read_text()))
        self.assertIs(payload["ok"], True)
        self.assertEqual(payload["read_error"], "queue read timed out")
        rows = cast(list[dict[str, object]], payload["walk"])
        row, = [row for row in rows if row.get("guest_unconfirmed")]
        _tips, table = self.render_assignment_table(payload)
        self.assertEqual(table.count(f'data-tip="row:{row["key"]}" tabindex="0"'), 1)

    def guest_gate_page(self, *, unconfirmed_age: float = FIXTURE_GUEST_START_LIMIT,
                        memory_age: float | None = None, memory_attempt: str = "guest-attempt",
                        vcpus: int | None = None, unit: str = "", what: str = "",
                        owner: unit_labels.UnitLabels | None = None,
                        cleanup_pid: int | None = None,
                        cpu: BoxCpu | CpuNotReported = FIXTURE_GUEST_CPU_NOT_REPORTED) -> memory_feed.MemoryPage:
        base = captured_reading()
        now = base.explanation.now
        memory = admission_records.GuestMemoryUnavailable() if memory_age is None else admission_records.ConfirmedGuestMemory(
            attempt=memory_attempt, resident_bytes=admission_records.GIB * 3 // 2, read_at=now - memory_age, cpu=cpu)
        confirmed = admission_records.ConfirmedGuest("guest-attempt", memory,
            vcpus if vcpus is not None else admission_records.GuestCpuCountUnavailable())
        guest = GatePlacementStep("gate-session", "fixture gate", "gate", "/fixture/claude_commands", 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=8200, started_at=now - 30, assignment_host="guest-ssh-name", assignment_target="mac-linux",
            mac_placement="episode/placement-attempt", unit=unit, what=what,
            job=StepJob("gate"), confirmed_guest=confirmed,
            execution=execution_identity.ObservedExecution(execution_identity.GuestExecution(
                "mac-linux", "guest-attempt", "/home/gate-runner/build/claude/guest/8", "/home/gate-runner")),
            counter=progress_profile.ProgressCounter("modules", 7, 12),
            placement_candidates=gate_candidates(placement.AllowedHost()))
        # The queue names no Mac placement for an unconfirmed guest attempt.
        pending = replace(guest, pid=8201, started_at=now - unconfirmed_age, mac_placement="",
                          confirmed_guest=None,
                          execution=execution_identity.ExecutionEvidenceUnavailable("guest has no start record", now))
        running = tuple(replace(step, execution=execution_identity.ExecutionEvidenceUnavailable("cleanup unconfirmed", now))
                        if step.pid == cleanup_pid else step for step in (guest, pending))
        explained = tuple(admission_records.ExplainedRunningStep(step, admission_records.AdmissionTimeNotRecorded(),
            0, 0, 0, owner=str(step.pid)) for step in running)
        reading = replace(base, view=replace(base.view, running=running),
                          explanation=replace(base.explanation, running=explained))
        native = queue_view.MacBuild(8202, "/Mac/claude_commands", now - 30, "gate", "claude_commands",
            gate_label=queue_view.MacGateLabel.PLACEMENT, gate_placement=guest.mac_placement)
        mac = queue_view.MacBuildReading(now, (native,))
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(queue_view, "read_mac_builds", return_value=mac),
              mock.patch.object(unit_labels, "unit_labels_for",
                                return_value={guest.session_id: owner} if owner is not None else {}),
              mock.patch.object(memory_feed, "mac_build_units", return_value={}),
              mock.patch.object(time, "time", return_value=now)):
            return memory_feed.reading()

    def unitless_gpu_and_scaler_pages(self) -> tuple[memory_feed.MemoryPage, memory_feed.MemoryPage]:
        # Run 10 from the Dec 2 21:46 EST view. Omit the approval text from the Verify call.
        now = 1796265980.1695676
        memory = admission_records.RemoteMemoryUnavailable("remote memory is unavailable")
        gpu_destination = placement.PlacementDestination("ssh", "hana-gpu", "hana-gpu",
            RepositoryScope("hana", "https://github.com/hanallc/hana"), slot=1)
        gpu = admission_records.RunningStep("51505394-82db-43d3-a528-136f4ee38d7a", "builds", "nextest",
            "/home/natepiano/worktrees/hana/chana/gpu", 0, memory,
            pid=admission_records.PidNotRecorded(), project="hana", started_at=1796263642.4159706,
            assignment_host="hana-gpu", placement_candidates=(
                placement.CandidateEligibility(gpu_destination, placement.AllowedHost()),),
            execution=execution_identity.ExecutionEvidenceUnavailable("execution evidence is unavailable", 1796265980.176653),
            remote_use=NOT_READ, route=admission_records.DIRECT_CARGO, job=GATE_JOB_NOT_RECORDED,
            verify=admission_records.VerifyCall("test",
                "verify test hana_mimesis_tools --test shader_variants --target hana-gpu", 1, 1),
            owner_run=LiveBuildRun(3360211, "156495709", 0.0))

        # The Dec 2 18:02 EST view records the Linus showrunner with an empty unit.
        scaler = placement.PlacementDestination("scaler", "claude-aws", "claude-aws", WHOLE_MAC)
        linus = admission_records.RunningStep("96b016bf-87cf-4a19-af7a-77425852c2e2", "linus", "gate",
            "/session/natedev/copies-source/source", 0, memory,
            pid=admission_records.PidNotRecorded(), started_at=1796252513.3196673,
            assignment_host="claude-aws", assignment_target="claude-aws", placement_candidates=(
                placement.CandidateEligibility(scaler, placement.AllowedHost()),),
            gate_targets=placement.GateTargets(("claude-aws", "mac-linux", "natedev"), ()),
            execution=execution_identity.ExecutionEvidenceUnavailable("execution evidence is unavailable", 1796252532.6684144),
            remote_use=RemoteUse(16, UnknownUse(), PidNotReported(), 1796252530.0055342, "eu-south-2"),
            route=target_config.ANY_ELIGIBLE_TARGET, job=StepJob("test-all"), what="test all",
            owner_run=LiveBuildRun(1666484, "155285787", 0.0))

        base = captured_reading()
        explained = (
            admission_records.ExplainedRunningStep(linus, admission_records.AdmissionTimeNotRecorded(),
                0, 0, 0, owner="('claude-aws', '9')"),
            admission_records.ExplainedRunningStep(gpu, admission_records.AdmissionTimeNotRecorded(),
                0, 0, 0, owner="('hana-gpu', '0')"),
        )
        reading = replace(base, view=replace(base.view, now=now, running=(linus, gpu)),
                          explanation=replace(base.explanation, now=now, running=explained))
        directory = self.root / "buildlog" / "admission"
        directory.mkdir(parents=True)
        reply = wire.encode_reply(wire.ViewReply(reading))
        queue_snapshot.write_view_snapshot(directory, now, now, reply.encode())
        with mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(now, ())):
            page = memory_feed.reading()

        job_step = replace(gpu, job=StepJob("test"), route=target_config.PinnedTarget("hana-gpu"),
            assignment_target="hana-gpu", remote_use=RemoteUse(8, 6 * admission_records.GIB, PidNotReported(), now - 5),
            counter=progress_profile.ProgressCounter("test:1", 770, 1395))
        with_job = replace(reading, view=replace(reading.view, running=(linus, job_step)),
            explanation=replace(reading.explanation, running=(explained[0], replace(explained[1], step=job_step))))
        reply = wire.encode_reply(wire.ViewReply(with_job))
        queue_snapshot.write_view_snapshot(directory, now, now, reply.encode())
        with mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(now, ())):
            return page, memory_feed.reading()

    def test_unitless_gpu_and_scaler_runs_show_once_in_running(self) -> None:
        page, with_job = self.unitless_gpu_and_scaler_pages()
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        tips, table = self.render_assignment_table(payload)
        showrunner, = (row for row in page["walk"] if row.get("machine") == "claude-aws")
        self.assertEqual((showrunner["unit"], showrunner["name"]), ("", "linus: test all"))
        self.assertEqual(table.count(f'data-tip="row:{showrunner.get("key")}" tabindex="0"'), 1)
        row, = (row for row in page["walk"] if row.get("machine") == "hana-gpu")
        self.assertEqual((row["unit"], row["name"]), ("", "builds: nextest"))
        self.assertEqual(row.get("counted"), 0.0)
        self.assertEqual(table.count(f'data-tip="row:{row.get("key")}" tabindex="0"'), 1)
        self.assertIn('class="machine machine-icon run" data-machine="hana-gpu"', table)
        self.assertIn('<div class="amounts">no memory reading</div>', table)
        hover = "\n".join(tips["walk"][page["walk"].index(row)])
        self.assertIn("Memory  no memory reading", hover)
        self.assertNotIn("Targets", hover)

        page = with_job
        row, = (row for row in page["walk"] if row.get("machine") == "hana-gpu")
        self.assertEqual(row.get("used"), 6.0)
        self.assertEqual(row.get("read_at"), page["read_at"] - 5)
        self.assertEqual(row.get("progress"), {"kind": "RowProgress", "phase": "testing", "unit": "tests",
                                               "done": 770, "total": 1395, "percent": 77000 / 1395})
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        tips, table = self.render_assignment_table(payload)
        self.assertEqual(table.count(f'data-tip="row:{row.get("key")}" tabindex="0"'), 1)
        self.assertIn('<span class="cell-text">hana · test</span>', table)
        hover = tips["walk"][page["walk"].index(row)]
        self.assertEqual(hover[0], "hana · test  running 39m")
        self.assertEqual([line for line in "\n".join(hover).splitlines() if "builds" in line], ["Caller  builds"])

        rows = cast(list[dict[str, object]], payload["walk"])
        hana = next(row for row in rows if row["machine"] == "hana-gpu").copy()
        _ = hana.pop("machine_kind", None)
        scaler = next(row for row in rows if row["machine"] == "claude-aws")
        running = [
            {**hana, "key": "hana-cpu", "machine_name": "c7a.4xlarge", "machine_kind": "cpu"},
            {**hana, "key": "hana-gpu", "machine_name": "g6.2xlarge", "machine_kind": "gpu"},
            {**hana, "key": "hana-unlisted", "machine_name": "c7a.12xlarge"},
            {**scaler, "key": "claude-cpu", "machine_name": "c7a.4xlarge", "machine_kind": "cpu"},
        ]
        _tips, table = self.render_assignment_table({**payload, "walk": running})
        for key, target, badge in (
            ("hana-cpu", "hana-gpu", 'data-badge="🌸"'),
            ("hana-gpu", "hana-gpu", 'data-badge="⚡"'),
            ("hana-unlisted", "hana-gpu", 'data-badge="⚡"'),
            ("claude-cpu", "claude-aws", '<use href="#machine-linux">'),
        ):
            with self.subTest(icon=key):
                cell = table.split(f'data-tip="row:{key}" tabindex="0"', 1)[1].split("</tr>", 1)[0]
                self.assertEqual(machine_icons(cell), [("run", target)])
                self.assertIn(badge, cell)
                if target == "claude-aws":
                    self.assertNotIn("data-badge=", cell)

    def gpu_preparation_page(self) -> memory_feed.MemoryPage:
        base = reservation_reading(project="hana")
        local, = base.view.running
        entry, = base.explanation.running
        step = replace(local, step="build", session_name="builds", what="hana · test",
            route=target_config.PinnedTarget("hana-gpu"), assignment_target="hana-gpu",
            started_at=base.explanation.now - 90)
        reading = replace(base, view=replace(base.view, running=(step,)),
            explanation=replace(base.explanation, running=(replace(entry, step=step),)))
        now = reading.explanation.now
        directory = self.root / "buildlog" / "admission"
        publish_fixture_view(directory, reading, now)
        with (mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(now, ())),
              mock.patch.object(memory_feed, "host_name", return_value="natedev")):
            return memory_feed.reading()

    def test_local_gpu_preparation_shows_the_remote_job_and_destination(self) -> None:
        page = self.gpu_preparation_page()
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        _tips, table = self.render_assignment_table(payload)
        self.assertIn('<span class="cell-text">hana · test</span>', table)
        self.assertIn('→ [hana-gpu]', icons_as_names(table))
        self.assertIn('class="machine machine-icon run" data-machine="natedev"', table)
        row, = page["walk"]
        self.assertTrue(row.get("kill_ref"))
        self.assertEqual(len(re.findall(r'<tr[^>]* data-tip="row:[^"]+"', table)), 1)

    def test_remote_gpu_row_replaces_its_released_preparation_hold(self) -> None:
        with AdmissionFixture() as fixture:
            run = fixture.run_owner()
            prep = fixture.request(run=run, step="build", need=admission_records.GIB)
            grant = only_admitted(fixture.server.handle_request(prep))
            fixture.release(grant)
            _ = fixture.run_pass()
            reply, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(reply, wire.ViewReply)
        released = reply.reading
        slot, = released.explanation.decided_from.slots
        assert isinstance(slot, admission_records.BetweenStepsSlot)
        self.assertEqual((slot.run.pid, slot.run.start_time), (run.pid, run.start_time))
        now = released.explanation.now
        gpu = admission_records.RunningStep(prep.identity.session_id, "fixture", "nextest", prep.cwd, 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=admission_records.PidNotRecorded(), project="hana", started_at=now,
            assignment_host="hana-gpu", assignment_target="hana-gpu", job=StepJob("test"), owner_run=slot.run)
        explained = admission_records.ExplainedRunningStep(gpu, admission_records.AdmissionTimeNotRecorded(),
            0, 0, 0, owner="hana-gpu")
        remote = replace(released, view=replace(released.view, running=(*released.view.running, gpu)),
            explanation=replace(released.explanation, running=(*released.explanation.running, explained)))
        directory = self.root / "buildlog" / "admission"
        with mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(now, ())):
            publish_fixture_view(directory, released, now)
            held = memory_feed.reading()
            self.assertEqual(sum(bool(row.get("between_steps")) for row in held["walk"]), 1)
            publish_fixture_view(directory, remote, now)
            page = memory_feed.reading()

        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        _tips, table = self.render_assignment_table(payload)
        self.assertEqual(len(re.findall(r'<tr[^>]* data-tip="row:[^"]+"', table)), 1)
        self.assertEqual([row.get("machine") for row in page["walk"] if row.get("queued") or row.get("assignment_target")],
                         ["hana-gpu"])
        self.assertEqual(page["reserved"], held["reserved"])

    def test_local_verify_final_keeps_nextest_in_the_step_cell(self) -> None:
        from scripts.build_queue.placement_test_support import PlacementFixture, local_candidate, placement_request

        with PlacementFixture() as fixture:
            _ = fixture.fixture_owner(os.getpid(), "fixture-peer")
            base = placement_request(fixture)
            verify = admission_records.VerifyCall("final", "verify final --target natedev", 2, 2)
            request = replace(base, identity=replace(base.identity, verify=verify), route=target_config.PinnedTarget("natedev"),
                constraints=replace(base.constraints, candidates=(local_candidate(fixture),), command_kind="test"))
            granted, = fixture.connect(request).replies()
            assert isinstance(granted, wire.LocalPlacementGranted), granted
            _ = fixture.run_pass()
            reply, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(reply, wire.ViewReply)
        now = reply.reading.explanation.now
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reply.reading)),
              mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(now, ()))):
            page = memory_feed.reading()
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        _tips, table = self.render_assignment_table(payload)
        self.assertIn('<span class="cell-text">nextest</span>', table)

    def test_scaler_run_shows_as_a_running_row_on_its_target(self) -> None:
        base = captured_reading()
        now = base.explanation.now
        candidates = (placement.CandidateEligibility(placement.PlacementDestination(
            "scaler", "claude-aws", "claude-aws", RepositoryScope("claude_commands")), placement.AllowedHost()),)
        step = GatePlacementStep("gate-session", "fixture gate", "test-affected", "/fixture/claude_commands", 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=admission_records.PidNotRecorded(), started_at=now - 30, assignment_host="claude-aws",
            execution=execution_identity.ExecutionEvidenceUnavailable("execution evidence is unavailable", now),
            placement_candidates=candidates)
        explained = (admission_records.ExplainedRunningStep(step, admission_records.AdmissionTimeNotRecorded(),
            0, 0, 0, owner="scaler-run"),)
        reading = replace(base, view=replace(base.view, running=(step,)),
                          explanation=replace(base.explanation, running=explained))
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(now, ())),
              mock.patch.object(memory_feed, "mac_build_units", return_value={})):
            page = memory_feed.reading()
        (row,) = (row for row in page["walk"] if row.get("scaler_run"))
        self.assertEqual(row.get("scaler_run"), {"target": "claude-aws"})
        self.assertEqual((row.get("machine"), row.get("state")), ("claude-aws", "running"))
        self.assertEqual((row.get("targets"), row.get("runs_on")), (["claude-aws"], "claude-aws"))
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        tips, table = self.render_assignment_table(payload)
        # The run shows once in the running list, with the AWS icon in the Machine cell.
        self.assertEqual(table.count(f'data-tip="row:{row.get("key")}" tabindex="0"'), 1)
        self.assertIn('class="machine machine-icon run" data-machine="claude-aws"', table)
        text = "\n".join(tips["walk"][page["walk"].index(row)])
        self.assertIn("Runs on  claude-aws", text)
        self.assertIn("Targets  claude-aws\n", text)
        self.assertNotIn("unavailable", text.splitlines()[0])
        self.assertIn("Memory  no memory reading", text)
        self.assertIn('<div class="amounts">no memory reading</div>', table)

    def scaler_type_fixture(self, command: tuple[str, ...] = ("gate.py",)
                            ) -> tuple[admission_records.QueueRead, gate_dispatch.GateDispatchRecord]:
        _ = write_config_fixture(self.root / "cloud_gate.conf",
            "machines=c7a.4xlarge cpu 16, m7a.8xlarge cpu 32, c7a.8xlarge cpu 32\ntest_machines=g6.2xlarge gpu 8\n")
        base = reservation_reading()
        now = base.explanation.now
        folder = "/fixture/claude_commands"
        run = LiveBuildRun(8123, "12345", now - 30)
        target = "claude-aws"
        destination = placement.PlacementDestination("scaler", target, target, RepositoryScope("claude_commands"))
        step = GatePlacementStep("gate-session", "fixture gate", "test-affected", folder, 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=admission_records.PidNotRecorded(), started_at=run.started_at,
            assignment_host=target, owner_run=run,
            placement_candidates=(placement.CandidateEligibility(destination, placement.AllowedHost()),))
        unlinked = replace(step, owner_run=replace(run, start_time="54321"))
        explained = tuple(admission_records.ExplainedRunningStep(remote, admission_records.AdmissionTimeNotRecorded(),
            0, 0, 0, owner=key) for remote, key in ((step, "linked"), (unlinked, "unlinked")))
        reading = replace(base, view=replace(base.view, running=(*base.view.running, step, unlinked)),
                          explanation=replace(base.explanation, running=(*base.explanation.running, *explained)))

        source = execution_identity.SourceKeyKnown("gate-source")
        owner = placement.SubmittingOwner("natedev", run.pid, run.start_time)
        session = NoOwningSession()
        assignment = placement.PlacementAssignment("episode", "attempt", destination, source, owner, session, now - 30)
        claim = placement.assigned_claim_reference(assignment)
        holder = placement.ClaimHolderIdentity("natedev", 999, "98765")
        saved = admission_records.SavedPlacementAssignment(assignment,
            permission=placement.PermissionConsumed(step.started_at), provider=claim, holder=holder)
        request = wire.PlacementRequest(assignment.episode, owner, assignment.since,
            admission_records.ProgramProfile(step.step, folder, folder,
                admission_records.HistoryPeakSizing(0, admission_records.FirstProgramPeak(0), now)),
            placement.PlacementConstraints(source, command, folder, "", session, ()),
            identity=wire.Identity(step.session_id, step.session_name, step.step, folder),
            run=wire.RunIdentity(run.pid, run.start_time))
        state = admission_state.ServiceState({}, {}, {}, admission_records.ReadyToStart(),
            placement_requests={assignment.episode: request}, assignments={"current": saved},
            current_assignments={assignment.episode: "current"})

        admission = store.root() / "admission"
        admission.mkdir(parents=True, exist_ok=True)
        _ = (admission / "state.json").write_text(wire.encode_record(state))
        directory = self.root / "aws"
        directory.mkdir()
        path = admission / f"aws-gate-{claim.claim_id}.json"
        binding = gate_dispatch.GateDispatchBinding(claim, path, directory,
            self.root / "build_targets.conf", self.root / "aws_target.conf")
        return reading, gate_dispatch.GateDispatchRecord(binding, holder)

    def test_unpinned_gate_shows_a_type_only_when_the_deployment_allows_one(self) -> None:
        reading, _ = self.scaler_type_fixture()
        directory = target_config.ssh_target_state_directory("aws")
        directory.mkdir(parents=True)
        for eligible, expected in ((["c7a.4xlarge", "m7a.8xlarge"], "—"), (["m7a.8xlarge"], "m7a.8xlarge")):
            with self.subTest(eligible=eligible):
                _ = (directory / "gate-deployment.json").write_text(json.dumps({"instance_types": eligible,
                    "regions": [{"region": "eu-south-2", "subnets": [{"id": "subnet-a", "zone": "eu-south-2b"}]}]}))
                page = self.read_aws_rows_without_processes(reading)
                self.assertEqual([row.get("machine_name") for row in page["walk"] if row.get("scaler_run")],
                                 [expected, "—"])

    def test_unpinned_gate_uses_the_recorded_choice_before_launch(self) -> None:
        reading, dispatch = self.scaler_type_fixture()
        box = self.root / "ranked-gate"
        box.mkdir()
        _ = dispatch.binding.journal.write_text(wire.encode_record(replace(dispatch, folders=(box,))))
        _ = (box / "launch.json").write_text(json.dumps(
            {"variant": 0, "variants": [{"instance_type": "m7a.8xlarge"}, {"instance_type": "c7a.4xlarge"}]}))
        ranked, unlinked = (row for row in self.read_aws_rows_without_processes(reading)["walk"] if row.get("scaler_run"))
        self.assertEqual(ranked.get("machine_name"), "m7a.8xlarge")
        self.assertNotIn("launch", ranked)
        self.assertEqual(unlinked.get("machine_name"), "—")

    def test_pinned_gate_shows_its_requested_type_before_ranking(self) -> None:
        reading, _ = self.scaler_type_fixture(("gate.py", "--box-type", "c7a.8xlarge"))
        linked, unlinked = (row for row in self.read_aws_rows_without_processes(reading)["walk"] if row.get("scaler_run"))
        self.assertEqual(linked.get("machine_name"), "c7a.8xlarge")
        self.assertNotIn("launch", linked)
        self.assertEqual(unlinked.get("machine_name"), "—")

    def test_running_prices_require_a_link_to_the_aws_launch(self) -> None:
        reading, dispatch = self.scaler_type_fixture()
        now = reading.explanation.now
        directory = dispatch.binding.directory
        launch = self.root / "launched-gate"
        launch.mkdir()
        retry = self.root / "replacement-gate"
        retry.mkdir()
        launches: list[dict[str, object]] = []
        for attempt, at in ((launch, now - 24), (retry, now - 3)):
            launches.append({"attempt": attempt.name, "time": at, "result": "launched", "region": "eu-south-2",
                             "availability_zone": "eu-south-2b", "instance_type": "c7a.4xlarge"})
        history = ledger.CostLedger(directory).launch_history_path
        _ = history.write_text("".join(json.dumps(row) + "\n" for row in launches))
        path = dispatch.binding.journal
        account = self.root / "aws_target.conf"
        _ = write_config_fixture(account, "price_max_age_seconds=3600\ncredentials_profile=fixture\n")
        other_prices = (
            ledger.RegionalSpotPrice("eu-south-2", "eu-south-2a", "c7a.4xlarge", Decimal("0.15"), int(now)),
            ledger.RegionalSpotPrice("eu-south-2", "eu-south-2b", "c7a.8xlarge", Decimal("0.35"), int(now)),
        )
        matching_price = ledger.RegionalSpotPrice("eu-south-2", "eu-south-2b", "c7a.4xlarge", Decimal("0.1343"), int(now))
        launch_ids: list[str] = []
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(memory_feed, "host_name", return_value="natedev"),
              mock.patch.object(aws_cli.AwsCli, "__init__", side_effect=AssertionError("The feed started AwsCli")),
              mock.patch.object(subprocess, "Popen", side_effect=AssertionError("The feed started a subprocess")),
              mock.patch.object(time, "time", return_value=now)):
            for case, folders, instance, elapsed, priced in (
                ("original", (launch,), "i-original", 24.0, True),
                ("recovered replacement", (launch, retry), "i-linked", 12.0, True),
                ("rate without launch time", (launch, retry), "i-linked", None, True),
                ("original without rate", (launch,), "i-original", 24.0, False),
                ("replacement without rate", (launch, retry), "i-linked", 12.0, False),
            ):
                with self.subTest(case=case):
                    ledger.write_spot_prices(directory, (*other_prices, matching_price) if priced else other_prices)
                    # Each case has a new snapshot at the same fixture time.
                    memory_feed.RunningAwsPrices.zone_prices.cache_clear()
                    _ = path.write_text(wire.encode_record(replace(dispatch, folders=folders)))
                    record: dict[str, object] = {"instance": instance, "region": "eu-south-2",
                        "zone": "eu-south-2b", "arguments": {"InstanceType": "c7a.4xlarge"}}
                    if elapsed is not None:
                        record["launched_at"] = now - elapsed
                    _ = (folders[-1] / "launch.json").write_text(json.dumps(record))
                    page = memory_feed.reading()
                    linked, unlinked_row = [row for row in page["walk"] if row.get("scaler_run")]
                    local = [row for row in page["walk"] if row.get("queued") and row.get("machine") == "natedev"]
                    self.assertEqual(linked.get("machine_name"), "c7a.4xlarge")
                    self.assertNotIn("machine_kind", linked)
                    observed = linked.get("launch")
                    assert observed is not None
                    self.assertRegex(observed["launch_id"], r"^[0-9a-f]{24}$")
                    launch_ids.append(observed["launch_id"])
                    self.assertEqual(observed.get("elapsed_seconds"), elapsed)
                    if elapsed is None:
                        self.assertNotIn("elapsed_seconds", observed)
                    self.assertEqual(linked.get("spot_price"), {"usd_per_hour": "0.1343",
                        "source": ledger.SAVED_SPOT_PRICE, "zone": "eu-south-2b"} if priced else None)
                    self.assertEqual((unlinked_row.get("machine_name"), unlinked_row.get("spot_price")),
                                     ("—", None))
                    self.assertEqual([(row.get("machine_name"), row.get("spot_price")) for row in local],
                                     [("natedev", None)])
                    self.assertNotIn("launch", unlinked_row)
                    self.assertTrue(all("launch" not in row for row in local))
        original_id, replacement_id, untimed_id, unpriced_id, unpriced_replacement_id = launch_ids
        self.assertNotEqual(original_id, replacement_id)
        self.assertEqual(replacement_id, untimed_id)
        self.assertEqual((unpriced_id, unpriced_replacement_id), (original_id, replacement_id))

    def test_running_cost_retries_a_failed_ledger_read_without_a_file_change(self) -> None:
        now = 200_000
        book = ledger.CostLedger(target_config.ssh_target_state_directory("aws").resolve())
        reservation = ledger.GateReservation("attempt", now - 30, now + 30, Decimal("0.5"), Decimal(0),
            state=ledger.GateRunning("i-running"))
        with book.transaction() as evidence:
            evidence.gate_reservations.append(reservation)
        stamp = conf.file_stamp(book.path)
        saved = book.read_open_gate_evidence()
        expected = tuple(saved.gate_reservations)
        self.assertEqual(len(expected), 1)
        admission = self.root / "admission"
        with mock.patch.object(ledger.CostLedger, "read_open_gate_evidence",
                               side_effect=(ledger.LedgerUnavailable("temporary read error"), saved)) as read:
            first = memory_feed.RunningAwsPrices(admission, now, now)
            self.assertEqual(first.bookings, ())
            self.assertEqual(first.bookings, ())
            self.assertEqual(read.call_count, 1)
            self.assertEqual(memory_feed.RunningAwsPrices(admission, now + 3, now + 3).bookings, expected)
            self.assertEqual(memory_feed.RunningAwsPrices(admission, now + 6, now + 6).bookings, expected)
            self.assertEqual(read.call_count, 2)
        self.assertEqual(conf.file_stamp(book.path), stamp)

    def running_ssh_fixture(self, target: str, host: str, name: str
                            ) -> tuple[admission_records.QueueRead, placement.ProviderClaimReference,
                                       placement.ClaimHolderIdentity]:
        _ = write_config_fixture(self.root / "build_queue.conf", "aws_launch_clock_tolerance_seconds=2\n")
        base = captured_reading()
        now = base.explanation.now
        folder = "/fixture/hana"
        run = LiveBuildRun(8123, "12345", now - 3600)
        destination = placement.PlacementDestination("ssh", target, host, RepositoryScope("hana"), slot=1)
        step = admission_records.RunningStep("hana-session", "fixture", name, folder, 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=admission_records.PidNotRecorded(), started_at=run.started_at,
            assignment_host=host, assignment_target=target, owner_run=run)
        entry = admission_records.ExplainedRunningStep(step, admission_records.AdmissionTimeNotRecorded(),
            0, 0, 0, owner="hana")
        reading = replace(base, view=replace(base.view, running=(step,)),
                          explanation=replace(base.explanation, running=(entry,)))

        source = execution_identity.SourceKeyKnown("hana-source")
        owner = placement.SubmittingOwner("natedev", run.pid, run.start_time)
        session = NoOwningSession()
        assignment = placement.PlacementAssignment("hana-episode", "hana-attempt", destination, source, owner,
                                                   session, run.started_at)
        claim = placement.assigned_claim_reference(assignment)
        holder = placement.ClaimHolderIdentity("natedev", 8124, "23456")
        saved = admission_records.SavedPlacementAssignment(assignment,
            permission=placement.PermissionConsumed(step.started_at), provider=claim, holder=holder)
        request = wire.PlacementRequest(assignment.episode, owner, assignment.since,
            admission_records.ProgramProfile(step.step, folder, folder,
                admission_records.HistoryPeakSizing(0, admission_records.FirstProgramPeak(0), now)),
            placement.PlacementConstraints(source, (), folder, "", session, ()),
            identity=wire.Identity(step.session_id, step.session_name, step.step, folder),
            run=wire.RunIdentity(run.pid, run.start_time))
        state = admission_state.ServiceState({}, {}, {}, admission_records.ReadyToStart(),
            placement_requests={assignment.episode: request}, assignments={"current": saved},
            current_assignments={assignment.episode: "current"})
        admission = store.root() / "admission"
        admission.mkdir(parents=True, exist_ok=True)
        _ = (admission / "state.json").write_text(wire.encode_record(state))
        return reading, claim, holder

    def test_gpu_runner_uses_the_last_box_type_flag(self) -> None:
        reading, _, holder = self.running_ssh_fixture("hana-gpu", "hana-gpu", "nextest")
        proc = self.root / "proc"
        write_process(proc, holder.pid, start=holder.start_time)
        argv = ("build_targets.py", "run-hana-gpu", "--assignment-file", "assignment", "--repo-root", "/fixture/hana",
                "--package", "", "--result-file", "result", "--box-type", "g4dn.2xlarge", "--box-type=g6.2xlarge",
                "--", "cargo", "nextest")
        _ = (proc / str(holder.pid) / "cmdline").write_text("\0".join(argv) + "\0")
        row, = (row for row in self.read_aws_rows_without_processes(reading)["walk"] if row.get("machine") == "hana-gpu")
        self.assertEqual(row.get("machine_name"), "g6.2xlarge")
        self.assertNotIn("launch", row)

    def test_gpu_launch_type_does_not_require_the_box_request(self) -> None:
        _ = write_config_fixture(self.root / "cloud_gate.conf",
            'machines=c7a.4xlarge cpu 16\ntest_machines=g4dn.2xlarge gpu 8, g6.2xlarge gpu 8\n'
            + 'hana_cpu_spot_max_usd_per_hour={"c7a.4xlarge":0.25}\n')
        reading, claim, _ = self.running_ssh_fixture("hana-gpu", "hana-gpu", "nextest")
        now = int(reading.explanation.now)
        trial = self.root / ".local/state/gpu-size-trial" / claim.claim_id
        size, attempt, region, instance = "g4dn.2xlarge", "a" * 64, "eu-south-2", "i-gpu"
        box = trial / "boxes" / size / attempt
        box.mkdir(parents=True)
        online = trial / "online.json"
        selection = json.dumps({"trial": claim.claim_id, "types": [size], "selected_attempt": attempt})
        _ = online.write_text(selection)
        launch = box / "launch.json"
        _ = launch.write_text(json.dumps({"region": region, "instance_type": "g6.2xlarge", "instance": instance}))
        book = ledger.CostLedger(target_config.ssh_target_state_directory("aws"))
        with book.transaction() as evidence:
            evidence.gate_reservations.append(ledger.GateReservation(attempt, now - 60, now + 60, Decimal("0.5"),
                Decimal(0), state=ledger.GateRunning(instance), instance_type=size,
                trial=ledger.GateTrialBudget(claim.claim_id, Decimal(1)), region=region))
        for source in ("online", "booking", "different instance"):
            with self.subTest(source=source):
                if source == "booking":
                    online.unlink()
                elif source == "different instance":
                    _ = launch.write_text(json.dumps({"region": region, "instance_type": "g6.2xlarge", "instance": "i-other"}))
                page = self.read_aws_rows_without_processes(reading)
                row, = (row for row in page["walk"] if row.get("machine") == "hana-gpu")
                self.assertEqual(row.get("machine_name"), size if source == "different instance" else "g6.2xlarge")
                self.assertEqual("launch" in row, source != "different instance")
                self.assertEqual(row.get("machine_kind"), "gpu")

        _ = online.write_text(selection)
        for launched_type, expected_kind in (("c7a.4xlarge", "cpu"), ("c7a.12xlarge", None), ("g6.12xlarge", None)):
            with self.subTest(launched_type=launched_type):
                _ = launch.write_text(json.dumps({"region": region, "instance_type": launched_type, "instance": instance}))
                page = self.read_aws_rows_without_processes(reading)
                row, = (row for row in page["walk"] if row.get("machine") == "hana-gpu")
                self.assertEqual(row.get("machine_name"), launched_type)
                self.assertEqual(row.get("machine_kind"), expected_kind)
                self.assertIn("launch", row)

    def test_reported_hana_types_share_one_configuration_read(self) -> None:
        _ = write_config_fixture(self.root / "cloud_gate.conf",
            'gpu_instance_types=g4dn.2xlarge\nhana_gpu_instance_types=g6.2xlarge\n'
            + 'hana_cpu_spot_max_usd_per_hour={"c7a.4xlarge":0.25}\n')
        prices = memory_feed.RunningAwsPrices(store.root() / "admission", ADMISSION_NOW, ADMISSION_NOW)
        with mock.patch.object(conf, "read_or_repository", wraps=conf.read_or_repository) as read:
            self.assertEqual(prices.hana_kind_fields("", "cpu"), {"machine_kind": "cpu"})
            read.assert_not_called()
            self.assertEqual(prices.hana_kind_fields("c7a.4xlarge"), {"machine_kind": "cpu"})
            self.assertEqual(prices.hana_kind_fields("g4dn.2xlarge"), {"machine_kind": "gpu"})
            self.assertEqual(prices.hana_kind_fields("g6.2xlarge"), {"machine_kind": "gpu"})
            self.assertEqual(prices.hana_kind_fields("g6.12xlarge", "gpu"), {})
            read.assert_called_once_with("cloud_gate")

    def test_hana_route_icons_use_the_command_before_launch(self) -> None:
        base, claim, _ = self.running_ssh_fixture("hana-gpu", "hana-gpu", "check")
        entry, = base.explanation.running
        check = ("cargo", "check")
        tests = ("cargo", "nextest", "run", "--workspace")
        cpu_tests = ("env", "HANA_GPU_TEST_MODE=none", *tests)
        cases: tuple[tuple[placement.StepCommandKind, str, int, int, tuple[str, ...], str, str, str, bool], ...] = (
            ("check", "", 1, 1, check, "—", "cpu", "🌸", False),
            ("test", "", 1, 1, tests, "—", "gpu", "⚡", False),
            ("test", " --gpu-tests none", 1, 1, cpu_tests, "—", "cpu", "🌸", False),
            ("test", " --gpu-tests only", 1, 1, ("env", "HANA_GPU_TEST_MODE=only", *tests), "—", "gpu", "⚡", False),
            ("final", "", 1, 2, check, "—", "cpu", "🌸", False),
            ("final", "", 2, 2, tests, "—", "gpu", "⚡", False),
            ("test", "", 1, 1, cpu_tests, "—", "cpu", "🌸", False),
            ("check", " --box-type g6.2xlarge", 1, 1, check, "g6.2xlarge", "cpu", "🌸", True),
            ("check", " --box-type g6.2xlarge", 1, 1, check, "g6.2xlarge", "cpu", "🌸", False),
        )
        admission = store.root() / "admission"
        state = admission_state.read_state(admission)
        request, = state.placement_requests.values()
        saved, = state.assignments.values()
        for verb, options, position, total, command, machine_name, kind, badge, has_run_id in cases:
            verify = admission_records.VerifyCall(verb, f"verify {verb}{options} --target hana-gpu", position, total)
            with self.subTest(verify=verify, command=command, has_run_id=has_run_id):
                pinned = machine_name != "—"
                starting = replace(entry.step, verify=verify, started_at=0,
                    remote_claim=placement.NoProviderClaim() if pinned else claim,
                    owner_run=entry.step.owner_run if has_run_id else NoLiveBuildRun())
                constraints = replace(request.constraints, command_kind=verify.verb, command=command)
                starting_request = replace(request, constraints=constraints, identity=replace(request.identity, verify=verify))
                if pinned and not has_run_id:
                    starting_request = replace(starting_request, run=wire.NO_RUN)
                waiter = admission_records.WaitingStep(8100, "fixture", "fixture", verify.verb, starting.folder,
                    base.explanation.now - 30, admission_records.GIB, admission_records.NeedsMemory(),
                    verify=verify, placement_targets=("hana-gpu",), took_place="failed")
                ranked: admission_records.RankedWaiter = {"pid": waiter.pid, "start_time": "23457",
                    "since": waiter.since, "need": waiter.need, "move_id": "hana-wait", "order_since": waiter.since,
                    "order": admission_records.NormalOrder()}
                waiting_request = replace(starting_request, episode="hana-wait",
                    owner=placement.SubmittingOwner("natedev", waiter.pid, ranked["start_time"]), since=waiter.since,
                    identity=wire.Identity(waiter.session_id, waiter.session_name, waiter.step, waiter.folder, verify=verify))
                place = admission_service.waiter_place(ranked, waiting_request.episode)
                _ = (admission / "state.json").write_text(wire.encode_record(replace(state,
                    places={"hana-wait": place}, placement_requests={request.episode: starting_request,
                        waiting_request.episode: waiting_request},
                    assignments={"current": replace(saved, permission=placement.PermissionAvailable(),
                                                    provider=starting.remote_claim)})))
                reading = replace(base, view=replace(base.view, running=(starting,), waiting=(waiter,)),
                    explanation=replace(base.explanation, running=(replace(entry, step=starting),)),
                    ordered=((Path("/fixture/hana-wait"), ranked),))
                page = self.read_aws_rows_without_processes(reading)
                row, = (row for row in page["walk"] if row.get("machine") == "hana-gpu")
                waiting, = page["waiters"]
                self.assertEqual((row.get("machine_name"), row.get("machine_kind")), (machine_name, kind))
                self.assertEqual(waiting.get("target_machine_kinds"), {"hana-gpu": kind})
                payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                _tips, table = self.render_assignment_table(payload)
                self.assertIn(f'machine-icon run" data-machine="hana-gpu" data-badge="{badge}"', table)
                self.assertIn(f'machine-icon dim" data-machine="hana-gpu" data-badge="{badge}"', table)

    def test_hana_starts_of_the_same_verify_call_keep_their_badges(self) -> None:
        _ = self.running_ssh_fixture("hana-gpu", "hana-gpu", "nextest")
        admission = store.root() / "admission"
        state = admission_state.read_state(admission)
        request, = state.placement_requests.values()
        saved, = state.assignments.values()
        verify = admission_records.VerifyCall("test", "verify test --target hana-gpu", 1, 1)
        tests = ("cargo", "nextest", "run", "--workspace")
        kinds = ("cpu", "gpu")
        badges = {"cpu": "🌸", "gpu": "⚡"}
        requests: dict[str, wire.PlacementRequest] = {}
        assignments: dict[str, admission_records.SavedPlacementAssignment] = {}
        current: dict[str, str] = {}
        readings: list[admission_records.QueueRead] = []
        with AdmissionFixture() as fixture, fixture.loop_turn():
            commands = (("env", "HANA_GPU_TEST_MODE=none", *tests), tests)
            for pid, (kind, command) in enumerate(zip(kinds, commands, strict=True), start=8123):
                episode = f"hana-{kind}"
                caller = fixture.fixture_owner(pid, "12345")
                owner = placement.SubmittingOwner(fixture.server.host, caller.pid, caller.start_time)
                since = fixture.clock.now()
                assignment = replace(saved.assignment, episode=episode, owner=owner, since=since)
                key = execution_identity.attempt_key(episode, assignment.attempt)
                current[episode] = key
                requests[episode] = replace(request, episode=episode, owner=owner, since=since, run=wire.NO_RUN,
                    identity=replace(request.identity, verify=verify),
                    constraints=replace(request.constraints, command_kind="test", command=command))
                assignments[key] = admission_records.SavedPlacementAssignment(assignment)

            orders = (assignments, dict(reversed(assignments.items())))
            fixture.server.placement_requests.update(requests)
            fixture.server.current_assignments.update(current)
            for ordered in orders:
                fixture.server.assignments.clear()
                fixture.server.assignments.update(ordered)
                _ = fixture.run_pass()
                readings.append(queue_snapshot.read_view_snapshot(fixture.state_dir).reading)

        state = replace(state, placement_requests=requests, current_assignments=current)
        keys: dict[str, str] = {}
        for reading, ordered, expected in zip(readings, orders, (kinds, kinds[::-1]), strict=True):
            with self.subTest(order=expected):
                self.assertEqual(tuple(step.assignment_key for step in reading.view.running
                                       if step.assignment_target == "hana-gpu"), tuple(ordered))
                _ = (admission / "state.json").write_text(wire.encode_record(replace(state, assignments=ordered)))
                page = self.read_aws_rows_without_processes(reading)
                rows = [row for row in page["walk"] if row.get("machine") == "hana-gpu"]
                self.assertEqual(tuple(row.get("machine_kind") for row in rows), expected)
                self.assertEqual(len({row.get("key") for row in rows}), 2)
                payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                _tips, table = self.render_assignment_table(payload)
                for row, kind in zip(rows, expected, strict=True):
                    assert "key" in row
                    key = row["key"]
                    self.assertEqual(key, keys.setdefault(kind, key))
                    cell, = re.finditer(rf'<tr[^>]* data-tip="row:{key}"[^>]*>(.*?)</tr>', table, re.S)
                    self.assertIn(f'machine-icon run" data-machine="hana-gpu" data-badge="{badges[kind]}"', cell[1])

        stale = replace(state, assignments=assignments, current_assignments={"hana-gpu": current["hana-gpu"]})
        _ = (admission / "state.json").write_text(wire.encode_record(stale))
        page = self.read_aws_rows_without_processes(readings[0])
        cpu, gpu = (row for row in page["walk"] if row.get("machine") == "hana-gpu")
        self.assertNotIn("machine_kind", cpu)
        self.assertEqual(gpu.get("machine_kind"), "gpu")

    def test_gpu_selection_skips_the_holder_and_trial_request(self) -> None:
        reading, claim, holder = self.running_ssh_fixture("hana-gpu", "hana-gpu", "nextest")
        trial = self.root / ".local/state/gpu-size-trial" / claim.claim_id
        size, attempt = "g6.2xlarge", "a" * 64
        box = trial / "boxes" / size / attempt
        box.mkdir(parents=True)
        _ = (trial / "online.json").write_text(json.dumps(
            {"trial": claim.claim_id, "types": [size], "selected_attempt": attempt}))
        read_json = gpu_trial_records.read_json

        def read_selection(path: Path) -> dict[str, object]:
            self.assertNotEqual(path, trial / "request.json")
            return read_json(path)

        def read_other_processes(path: Path) -> str:
            self.assertNotEqual(path, self.root / "proc" / str(holder.pid) / "cmdline")
            return read_proc_text(path)

        with (mock.patch.object(gpu_trial_records, "read_json", side_effect=read_selection),
              mock.patch.object(memory_feed, "read_proc_text", side_effect=read_other_processes),
              mock.patch.object(memory_feed, "live_process_arguments", wraps=live_process_arguments) as arguments):
            for launched in (False, True):
                with self.subTest(launched=launched):
                    if launched:
                        _ = (box / "launch.json").write_text(json.dumps(
                            {"region": "eu-south-2", "instance_type": size, "instance": "i-gpu"}))
                    page = self.read_aws_rows_without_processes(reading)
                    row, = (row for row in page["walk"] if row.get("machine") == "hana-gpu")
                    self.assertEqual(row.get("machine_name"), size)
        self.assertNotIn(mock.call(self.root / "proc" / str(holder.pid), holder.start_time), arguments.call_args_list)

    def test_running_gpu_trial_names_the_input_wait_until_the_lock_is_taken(self) -> None:
        reading, claim, _ = self.running_ssh_fixture("hana-gpu", "hana-gpu", "nextest")
        trial = aws_config.gpu_trial_root() / claim.claim_id
        trial.mkdir(parents=True)
        waiter = trial / "input-wait.json"
        region, key = "eu-south-2", "shared-input"
        digest = sha256(f"{region}\0{key}".encode()).hexdigest()
        holder = target_config.ssh_target_state_directory("aws") / "gpu-size-trial" / "input-locks" / f"{digest}.holder"
        holder.parent.mkdir(parents=True)
        since = int(datetime(2026, 10, 31, 18, 2, tzinfo=UTC).timestamp())
        wait = {"action": "copy", "region": region, "key": key, "since": since + 30}
        shown = "waits for trial holder-trial (upload since 14:02)"
        unknown = "waits for an unknown holder"
        with (mock.patch.dict(os.environ, {"USER_ZONE": "America/New_York", "VERIFY_PROC_ROOT": "/proc"}),
              mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(time, "time", return_value=reading.explanation.now)):
            identity = process_start.process_start(os.getpid())
            assert isinstance(identity, process_start.Started)
            pid = os.getpid()
            dead_pid = 2**31 - 1
            for name, holder_pid, holder_start, waiter_pid, expected in (
                ("live", pid, identity.start, pid, shown),
                ("stale", dead_pid, identity.start, pid, unknown),
                ("reused PID", pid, "earlier-start", pid, unknown),
                ("missing start", pid, "", pid, unknown),
                ("dead waiter", pid, identity.start, dead_pid, ""),
                ("finished", pid, identity.start, pid, ""),
            ):
                with self.subTest(name=name):
                    _ = holder.write_text(json.dumps({**wait, "action": "upload", "since": since,
                                                      "trial": "holder-trial", "pid": holder_pid,
                                                      **({"start": holder_start} if holder_start else {})}))
                    _ = waiter.write_text(json.dumps({**wait, "pid": waiter_pid, "start": identity.start}))
                    states = (shown, expected) if name == "finished" else (expected,)
                    actual: list[str] = []
                    for index, text in enumerate(states):
                        if index:
                            waiter.unlink()
                        page = memory_feed.reading()
                        row, = (row for row in page["walk"] if row.get("machine") == "hana-gpu")
                        value = row.get("trial_wait")
                        actual.append(value["text"] if value else "")
                        if text and value:
                            self.assertEqual(value["hover_text"], text.removeprefix("waits for "))
                            self.assertEqual(value["details"], [
                                {"kind": "text", "text": region},
                                {"kind": "text", "text": key},
                                {"kind": "path", "text": str(waiter)},
                                {"kind": "path", "text": str(holder)},
                            ])
                    self.assertEqual(actual, list(states))

    def test_running_gpu_trial_names_the_latest_capacity_round_until_launch(self) -> None:
        reading, claim, _ = self.running_ssh_fixture("hana-gpu", "hana-gpu", "nextest")
        now = int(reading.explanation.now)
        trial = aws_config.gpu_trial_root() / claim.claim_id
        size, attempt, region = "g6.2xlarge", "a" * 64, "eu-south-2"
        box = trial / "boxes" / size / attempt
        box.mkdir(parents=True)
        latest = trial / "capacity-round-3.json"
        for number in (1, 2, 3):
            _ = (trial / f"capacity-round-{number}.json").write_text(json.dumps({
                "round": number, "offers": [], "outcome": "no eligible offer", "ended_at": now - 4 + number,
            }))
        online = trial / "online.json"
        retry = {"trial": claim.claim_id, "capacity_round": 3, "capacity_retry_at": now + 60, "stop_at": now + 120}
        launch = box / "launch.json"
        text = "GPU capacity round 3: no eligible offer"
        actual: list[str] = []
        for state in ("no selection", "expired retry", "launch location", "launched", "expired stop time",
                      "stop time reached", "budget stop", "launch receipt"):
            with self.subTest(state=state):
                evidence = {
                    **retry, "types": [size], "selected_attempt": attempt,
                } if state in ("launch location", "launched") else retry
                if state == "launch location":
                    _ = launch.write_text(json.dumps({"region": region, "zone": region + "a"}))
                elif state == "launched":
                    _ = launch.write_text(json.dumps({"region": region, "instance": "i-gpu"}))
                elif state == "expired stop time":
                    evidence = {**evidence, "stop_at": now - 1}
                elif state in ("stop time reached", "budget stop", "launch receipt"):
                    outcome = "launched" if state == "launch receipt" else state
                    _ = latest.write_text(json.dumps({
                        "round": 3, "offers": [], "outcome": outcome, "ended_at": now - 1,
                    }))
                _ = online.write_text(json.dumps(evidence))
                page = self.read_aws_rows_without_processes(reading, snapshot_age=60 if state == "expired retry" else 0)
                row, = (row for row in page["walk"] if row.get("machine") == "hana-gpu")
                value = row.get("trial_wait")
                actual.append(value["text"] if value else "")
                if value:
                    self.assertEqual(value["hover_text"], text)
                    self.assertEqual(value["details"], [{"kind": "path", "text": str(latest)}])
        self.assertEqual(actual, [text, "", text, "", "", "", "", ""])

    def test_running_gpu_cost_uses_the_selected_trial_box(self) -> None:
        reading, claim, _ = self.running_ssh_fixture("hana-gpu", "hana-gpu", "nextest")
        now = reading.explanation.now
        target = "hana-gpu"
        trial = self.root / ".local/state/gpu-size-trial" / claim.claim_id
        size = "g4dn.2xlarge"
        attempt = "a" * 64
        first_box = trial / "boxes" / size
        box = first_box / attempt
        box.mkdir(parents=True)
        requested = trial / "request.json"
        online = trial / "online.json"
        for source in ("trial request", "online selection"):
            with self.subTest(source=source):
                if source == "trial request":
                    _ = requested.write_text(json.dumps({"hana_nextest": {"instance_types": [size]}}))
                else:
                    requested.unlink()
                    _ = online.write_text(json.dumps({"trial": claim.claim_id, "types": [size], "selected_attempt": attempt}))
                page = self.read_aws_rows_without_processes(reading)
                row, = (row for row in page["walk"] if row.get("machine") == target)
                self.assertEqual(row.get("machine_name"), size)
                self.assertNotIn("launch", row)
        _ = (box / "request.json").write_text(json.dumps({"instance_type": size, "attempt": attempt}))
        _ = (first_box / "request.json").write_text(json.dumps({"instance_type": size, "attempt": "refused"}))
        _ = (first_box / "launch.json").write_text(json.dumps({"region": "us-east-2", "zone": "us-east-2a"}))

        region, zone, instance = "eu-south-2", "eu-south-2b", "i-current-gpu"
        book = ledger.CostLedger(target_config.ssh_target_state_directory("aws"))
        with book.transaction() as evidence:
            evidence.gate_reservations.append(ledger.GateReservation(attempt, int(now) - 1800, int(now) + 1800,
                Decimal("0.5"), Decimal(0), state=ledger.GateRunning(instance), instance_type=size,
                trial=ledger.GateTrialBudget(claim.claim_id, Decimal(1)), region=region))
        launch_id = sha256(f"{region}:{instance}".encode()).hexdigest()[:24]
        price = {"usd_per_hour": "0.40", "zone": zone}
        priced = {"launched_at": now - 1800, "spot_price": price}
        launch_path = box / "launch.json"
        read_open = ledger.CostLedger.read_open_gate_evidence
        with mock.patch.object(ledger.CostLedger, "read_open_gate_evidence", autospec=True,
                               side_effect=read_open) as read_book:
            for case, launch, seconds, cost, reads, snapshot_age in (
                ("instance in journal", {**priced, "instance": instance, "instance_type": "g6.2xlarge"},
                 1800, "$0.200", 0, 0),
                ("instance in ledger", priced, 1800, "$0.200", 1, 0),
                ("older journal", {}, None, "—", 1, 0),
                ("clock tolerance limit", {**priced, "launched_at": now + 2}, 0, "$0.000", 1, 0),
                ("beyond configured tolerance", {**priced, "launched_at": now + 2.5}, None, "—", 1, 0),
                ("one day ahead", {**priced, "launched_at": now + 86_400}, None, "—", 1, 0),
                ("launch after snapshot", {**priced, "launched_at": now + 4}, 0, "$0.000", 1, 5),
                ("missing selection", priced, 1800, "$0.200", 1, 0),
            ):
                with self.subTest(case=case):
                    if case == "missing selection":
                        (trial / "online.json").unlink()
                    _ = launch_path.write_text(json.dumps({"region": region, "zone": zone, **launch}))
                    page = self.read_aws_rows_without_processes(reading, snapshot_age=snapshot_age)
                    self.assertEqual(read_book.call_count, reads)
                    row, = (row for row in page["walk"] if row.get("machine") == target)
                    displayed_size = launch.get("instance_type", size)
                    self.assertEqual(row.get("machine_name"), displayed_size)
                    if seconds is None:
                        self.assertEqual(row.get("launch"), {"launch_id": launch_id})
                    else:
                        self.assertEqual(row.get("launch"), {"launch_id": launch_id, "elapsed_seconds": seconds})
                    if "spot_price" in launch:
                        self.assertEqual(row.get("spot_price"), {**price, "usd_per_hour": "0.4", "source": ledger.SAVED_SPOT_PRICE})
                    else:
                        self.assertNotIn("spot_price", row)
                    payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                    _tips, table = self.render_assignment_table(payload)
                    self.assertIn(f'<span class="machine" data-machine="{target}">{displayed_size}</span>', table)
                    self.assertRegex(table, rf'class="run-cost[^"<]*"[^>]*>{re.escape(cost)}</td>')

            with book.transaction() as evidence:
                evidence.gate_reservations[0] = replace(evidence.gate_reservations[0],
                    state=ledger.GateTerminated(int(now), instance))
            launch_path.unlink()
            page = self.read_aws_rows_without_processes(reading)
            self.assertEqual(read_book.call_count, 2)
            row, = (row for row in page["walk"] if row.get("machine") == target)
            self.assertEqual(row.get("machine_name"), "—")
            self.assertNotIn("launch", row)

    def read_aws_rows_without_processes(self, reading: admission_records.QueueRead,
                                       *, snapshot_age: float = 0) -> memory_feed.MemoryPage:
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(aws_cli.AwsCli, "__init__", side_effect=AssertionError("The feed started AwsCli")),
              mock.patch.object(subprocess, "Popen", side_effect=AssertionError("The feed started a subprocess")),
              mock.patch.object(time, "time", return_value=reading.explanation.now + snapshot_age)):
            return memory_feed.reading()

    def legacy_gate_fixture(self) -> tuple[wire.CloudQueueRead, ledger.GateWorkerOwner, Path]:
        _ = write_config_fixture(self.root / "cloud_gate.conf",
                                 "log_push_s=5\nmachines=c7a.8xlarge cpu 32, c7a.4xlarge cpu 16\ntest_machines=g6.2xlarge gpu 8\n")
        _ = write_config_fixture(self.root / "aws_target.conf", "price_max_age_seconds=3600\n")
        reading = cloud_reading(captured_reading())
        cloud = reading.cloud[0]
        folder = self.root / "legacy-box"
        folder.mkdir()
        sidecar = str(folder / "reservation.cgroup")
        waiter: admission_records.Waiter = {"pid": cloud.owner.pid, "start_time": cloud.owner.start_time,
            "need": 0, "since": cloud.since}
        reservation = admission_state.ReservationRecord("legacy", "legacy", cloud.owner, 0, "fixture",
            cloud.identity.step, cloud.identity.folder, "", sidecar, admission_records.NoTestWidth(),
            admission_records.NoCallRecord(), "legacy", waiter, place=cloud.place)
        state = admission_state.ServiceState({"legacy": reservation}, {}, {}, admission_records.ReadyToStart())
        admission = store.root() / "admission"
        admission.mkdir(parents=True, exist_ok=True)
        _ = (admission / "state.json").write_text(wire.encode_record(state))
        worker = ledger.GateWorkerOwner(8123, "23456", str(folder))
        proc = self.root / "proc"
        write_process(proc, worker.pid, start=worker.start)
        _ = (proc / str(worker.pid) / "cmdline").write_text(
            "\0".join(("cloud_gate.py", "--worker", str(folder), "--sidecar", sidecar)) + "\0")
        return reading, worker, folder

    def test_legacy_gate_reads_the_pending_worker_choice_for_its_sidecar(self) -> None:
        reading, worker, folder = self.legacy_gate_fixture()
        now = int(reading.explanation.now)
        book = ledger.CostLedger(target_config.ssh_target_state_directory("aws"))
        with book.transaction() as evidence:
            evidence.gate_reservations.append(ledger.GateReservation("legacy", now - 60, now + 60,
                Decimal("0.5"), Decimal(0), instance_type="c7a.8xlarge", owner=worker))
        _ = (folder / "launch.json").write_text(json.dumps({"arguments": {"InstanceType": "c7a.4xlarge"}}))
        for match, expected in (("sidecar and lifetime", "c7a.4xlarge"), ("other sidecar", "—"), ("reused pid", "—")):
            with self.subTest(match=match):
                if match != "sidecar and lifetime":
                    proc = self.root / "proc"
                    write_process(proc, worker.pid, start="34567" if match == "reused pid" else worker.start)
                    sidecar = folder / ("other.cgroup" if match == "other sidecar" else "reservation.cgroup")
                    _ = (proc / str(worker.pid) / "cmdline").write_text(
                        "\0".join(("cloud_gate.py", "--worker", str(folder), "--sidecar", str(sidecar))) + "\0")
                row, = (row for row in self.read_aws_rows_without_processes(reading)["walk"] if row.get("machine") == "aws")
                self.assertEqual(row.get("machine_name"), expected)
                self.assertNotIn("launch", row)

    def test_legacy_aws_row_uses_its_linked_launch_journal(self) -> None:
        reading, worker, folder = self.legacy_gate_fixture()
        now = reading.explanation.now
        size, region, zone, instance = "c7a.4xlarge", "eu-south-2", "eu-south-2b", "i-legacy"
        book = ledger.CostLedger(target_config.ssh_target_state_directory("aws"))
        with book.transaction() as evidence:
            evidence.gate_reservations.append(ledger.GateReservation("legacy", int(now) - 1800, int(now) + 1800,
                Decimal("0.5"), Decimal(0), state=ledger.GateRunning(instance), instance_type=size, region=region,
                owner=worker))
        ledger.write_spot_prices(book.directory, (ledger.RegionalSpotPrice(region, zone, size, Decimal("0.4"), int(now)),))
        launch_id = sha256(f"{region}:{instance}".encode()).hexdigest()[:24]
        for timing, expected, cost in (({"launched_at": now - 1800}, {"elapsed_seconds": 1800}, "$0.200"), ({}, {}, "—")):
            with self.subTest(cost=cost):
                _ = (folder / "launch.json").write_text(json.dumps({"instance": instance, "region": region, "zone": zone,
                    "arguments": {"InstanceType": size}, **timing}))
                page = self.read_aws_rows_without_processes(reading)
                row, = (row for row in page["walk"] if row.get("machine") == "aws")
                self.assertEqual(row.get("machine_name"), size)
                self.assertNotIn("machine_kind", row)
                self.assertEqual(row.get("launch"), {"launch_id": launch_id, **expected})
                self.assertEqual(row.get("spot_price"), {"usd_per_hour": "0.4", "source": ledger.SAVED_SPOT_PRICE, "zone": zone})
                payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                _tips, table = self.render_assignment_table(payload)
                self.assertRegex(table, rf'class="run-cost[^"<]*"[^>]*>{re.escape(cost)}</td>')

    def test_remote_rows_show_the_reported_vcpus_memory_use_pid_and_aws_region(self) -> None:
        from scripts.build_queue import remote_use

        base = captured_reading()
        now = base.explanation.now
        candidates = (placement.CandidateEligibility(placement.PlacementDestination(
            "scaler", "claude-aws", "claude-aws", RepositoryScope("claude_commands")), placement.AllowedHost()),)
        step = GatePlacementStep("gate-session", "fixture gate", "test-affected", "/fixture/claude_commands", 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=admission_records.PidNotRecorded(), started_at=now - 30, assignment_host="claude-aws",
            execution=execution_identity.ExecutionEvidenceUnavailable("execution evidence is unavailable", now),
            placement_candidates=candidates)
        box_cpu = remote_use.BoxCpu(88.4, 63.2)
        for use, shown in ((remote_use.RemoteUse(16, 3 * admission_records.GIB, 4242, now, region="eu-south-2",
                                                 cpu=box_cpu), (16, 3.0, 4242, "eu-south-2")),
                           (remote_use.RemoteUse(remote_use.UnknownVcpus(), remote_use.UnknownUse(),
                                                 remote_use.PidNotReported(), now), (None, None, None, None)),
                           (remote_use.NOT_READ, (None, None, None, None))):
            with self.subTest(use=use):
                running = (replace(step, remote_use=use),)
                explained = (admission_records.ExplainedRunningStep(running[0], admission_records.AdmissionTimeNotRecorded(),
                    0, 0, 0, owner="scaler-run"),)
                reading = replace(base, view=replace(base.view, running=running),
                                  explanation=replace(base.explanation, running=explained))
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                      mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(now, ())),
                      mock.patch.object(memory_feed, "mac_build_units", return_value={})):
                    page = memory_feed.reading()
                (row,) = (row for row in page["walk"] if row.get("scaler_run"))
                vcpus, used, pid = row.get("vcpus"), row.get("used"), row.get("pid")
                self.assertEqual((vcpus if isinstance(vcpus, int) else None, used if isinstance(used, float) else None,
                                  pid if isinstance(pid, int) else None, row.get("aws_region")), shown)
                # The Reading age of an AWS row is the time of its newest box memory reading.
                self.assertEqual(row.get("read_at"), now if shown[1] is not None else None)
                # List 1024: the box CPU busy percent now and its mean over the box's samples.
                self.assertEqual(row.get("cpu_share"), {"now": 88.4, "average": 63.2} if shown[0] is not None else None)
                self.assertNotIn("machine_runs", row)
        # The user, 11-30 (List 875): a run that lost a machine lists each machine, oldest first.
        spot = remote_use.SpotRetry((remote_use.LostMachine(now - 1440, now - 720, True),
                                     remote_use.LostMachine(now - 700, 0.0, False)), now - 480)
        running = (replace(step, remote_use=remote_use.RemoteUse(16, admission_records.GIB, 4242, now, spot=spot)),)
        explained = (admission_records.ExplainedRunningStep(running[0], admission_records.AdmissionTimeNotRecorded(),
            0, 0, 0, owner="scaler-run"),)
        reading = replace(base, view=replace(base.view, running=running),
                          explanation=replace(base.explanation, running=explained))
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(now, ())),
              mock.patch.object(memory_feed, "mac_build_units", return_value={})):
            page = memory_feed.reading()
        (row,) = (row for row in page["walk"] if row.get("scaler_run"))
        runs = cast(list[memory_feed.MachineRun], row.get("machine_runs"))
        self.assertEqual([(run["started_at"], run["ended_at"], run["aws_ended"]) for run in runs],
                         [(now - 1440, now - 720, True), (now - 700, 0.0, False), (now - 480, 0, False)])
        self.assertRegex(runs[0]["ended_text"], r"^\d\d:\d\d [A-Z]{2,4}$")
        self.assertEqual([run["ended_text"] for run in runs[1:]], ["", ""])

    def test_guest_memory_uses_the_mac_fields_outside_the_queue_cap(self) -> None:
        baseline = self.guest_gate_page()
        cpu = BoxCpu(80.0, 50.0)
        for age, share in ((2, cpu), (2, CpuNotReported()), (admission_records.GUEST_MEMORY_MAX_AGE_SECONDS, cpu)):
            with self.subTest(age=age, cpu=share):
                page = self.guest_gate_page(memory_age=age, cpu=share)
                self.assertEqual(page["ram"], baseline["ram"])
                self.assertEqual(page["taken"], baseline["taken"])
                self.assertEqual(page["used"], baseline["used"])
                row, = (row for row in page["walk"] if row.get("guest_run"))
                pending, = (row for row in page["walk"] if row.get("guest_unconfirmed"))
                self.assertIsInstance(pending.get("used"), admission_records.RunUseUnavailable)
                self.assertNotIn("read_at", pending)
                self.assertNotIn("cpu_share", pending)
                if age < admission_records.GUEST_MEMORY_MAX_AGE_SECONDS:
                    self.assertEqual((row.get("used"), row.get("read_at")), (1.5, page["read_at"] - age))
                    expected = {"now": 80.0, "average": 50.0} if isinstance(share, BoxCpu) else None
                    self.assertEqual(row.get("cpu_share"), expected)
                    if expected is not None:
                        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                        _tips, table = self.render_assignment_table(payload)
                        self.assertIn('<td class="cpu">80%<span class="cpu-average">avg 50%</span></td>', table)
                else:
                    self.assertIsInstance(row.get("used"), admission_records.RunUseUnavailable)
                    self.assertNotIn("read_at", row)
                    self.assertNotIn("cpu_share", row)

    def test_guest_memory_cannot_attach_to_a_different_attempt(self) -> None:
        with self.assertRaisesRegex(ValueError, "guest memory does not match the confirmed attempt"):
            _ = self.guest_gate_page(memory_age=2, memory_attempt="old-attempt")

    def test_replacing_a_running_step_can_clear_guest_confirmation(self) -> None:
        legacy = cast(dict[str, object], codec.snapshot_value(leftover_step(1)))
        _ = legacy.pop("confirmed_guest", None)
        legacy["confirmed_guest_run"] = {"target": "mac-linux", "attempt": "guest-attempt"}
        step = cast(admission_records.RunningStep, codec.parse_snapshot_value(legacy, admission_records.RunningStep))
        self.assertEqual(step.confirmed_guest, admission_records.ConfirmedGuest("guest-attempt"))
        encoded = cast(dict[str, object], codec.snapshot_value(step))
        self.assertEqual(encoded["confirmed_guest_run"], legacy["confirmed_guest_run"])
        self.assertIsNone(replace(step, confirmed_guest=None).confirmed_guest)

    def test_clearing_guest_confirmation_clears_the_vcpu_count(self) -> None:
        legacy = cast(dict[str, object], codec.snapshot_value(leftover_step(1)))
        legacy["confirmed_guest"] = {"kind": "ConfirmedGuest", "attempt": "guest-attempt"}
        legacy["guest_vcpus"] = 8
        step = cast(admission_records.RunningStep, codec.parse_snapshot_value(legacy, admission_records.RunningStep))
        self.assertEqual(step.confirmed_guest, admission_records.ConfirmedGuest("guest-attempt", vcpus=8))

        cleared = cast(dict[str, object], codec.snapshot_value(replace(step, confirmed_guest=None)))
        self.assertNotIn("guest_vcpus", cleared)
        self.assertNotIn("confirmed_guest_run", cleared)

    def test_confirmed_guest_uses_the_remote_report_when_sample_files_are_missing(self) -> None:
        from scripts.build_queue import remote_use
        from scripts.build_queue.placement_test_support import (
            PlacementFixture, assignment_for, consume_guest_permission, guest_gate, mac_linux_and_natedev_request,
            publish_candidate,
        )

        with PlacementFixture() as fixture:
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            assert isinstance(request.local, wire.LocalAdmissionContext)
            sidecar = fixture.root / "guest.cgroup"
            request = replace(request, local=replace(request.local, sidecar=str(sidecar)))
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            consumed_at = fixture.clock.now()
            granted, = consume_guest_permission(fixture, assignment, guest_gate(fixture, assignment))
            assert isinstance(granted, wire.FirstAuthorization)
            execution = execution_identity.ObservedExecution(execution_identity.CloudExecution(
                "mac-linux", "fixture-boot", "fixture-machine", assignment.attempt))
            _ = fixture.server.handle_request(wire.ExecutionReport("guest-started", assignment, granted.claim, execution))
            fixture.clock.advance(2)
            for attempt, at, cpu, pid in ((None, consumed_at - 1, queue_view.UnknownCpuCount(),
                                           admission_records.PidNotRecorded()),
                                          (None, consumed_at, queue_view.UnknownCpuCount(), 4242),
                                          ("old-attempt", fixture.clock.now(), queue_view.UnknownCpuCount(),
                                           admission_records.PidNotRecorded()),
                                          (assignment.attempt, fixture.clock.now(), 8, 4242)):
                with self.subTest(attempt=attempt, at=at):
                    report = remote_use.RemoteUse(8, 4 * admission_records.GIB, 4242, at)
                    if attempt is None:
                        remote_use.publish(sidecar, report)
                    else:
                        admission_records.publish_guest_use(sidecar, attempt, report)
                    _ = fixture.run_pass()
                    reading = queue_snapshot.read_view_snapshot(fixture.state_dir)
                    with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=reading):
                        page = memory_feed.reading()
                    row, = (row for row in page["walk"] if "counted" in row and row.get("guest_run"))
                    self.assertIsInstance(row["used"], admission_records.RunUseUnavailable)
                    self.assertNotIn("read_at", row)
                    self.assertEqual((row.get("vcpus"), row["pid"], row["counted"]), (cpu, pid, 0.0))
                    payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                    tips, table = self.render_assignment_table(payload)
                    hover = "\n".join(tips["walk"][page["walk"].index(row)])
                    self.assertNotIn("Reading age", hover)
                    if cpu == 8:
                        self.assertIn('<td class="vcpus">8</td>', table)

    def test_guest_vcpu_uses_the_count_recorded_for_its_attempt(self) -> None:
        from scripts.build_queue import remote_use
        from scripts.build_queue.placement_test_support import (
            PlacementFixture, assignment_for, consume_guest_permission, guest_gate, mac_linux_and_natedev_request,
            publish_candidate,
        )

        with PlacementFixture() as fixture:
            request = mac_linux_and_natedev_request(fixture, natedev=False)
            assert isinstance(request.local, wire.LocalAdmissionContext)
            sidecar = fixture.root / "guest.cgroup"
            request = replace(request, local=replace(request.local, sidecar=str(sidecar)))
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            granted, = consume_guest_permission(fixture, assignment, guest_gate(fixture, assignment))
            assert isinstance(granted, wire.FirstAuthorization)
            remote_use.publish(sidecar, remote_use.RemoteUse(32, 4 * admission_records.GIB, 4242, fixture.clock.now()))
            for confirmed, attempt, jobs, shown in ((False, assignment.attempt, 9, "—"), (True, None, 0, "9"),
                                                    (True, "old-attempt", 9, "—"), (True, assignment.attempt, 0, "—"),
                                                    (True, assignment.attempt, 9, "9")):
                with self.subTest(confirmed=confirmed, attempt=attempt, jobs=jobs):
                    if confirmed and attempt is None:
                        execution = execution_identity.ObservedExecution(execution_identity.CloudExecution(
                            "mac-linux", "fixture-boot", "fixture-machine", assignment.attempt))
                        _ = fixture.server.handle_request(wire.ExecutionReport(
                            "guest-started", assignment, granted.claim, execution))
                    if attempt is not None:
                        admission_records.publish_guest_cpu_count(sidecar, attempt, jobs)
                    _ = fixture.run_pass()
                    reading = queue_snapshot.read_view_snapshot(fixture.state_dir)
                    with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=reading):
                        page = memory_feed.reading()
                    guest, = (row for row in page["walk"] if row.get("machine") == "mac-linux")
                    self.assertEqual(bool(guest.get("guest_run")), confirmed)
                    self.assertEqual(guest.get("vcpus"), 9 if shown == "9" else queue_view.UnknownCpuCount())
                    self.assertIsInstance(guest.get("used"), admission_records.RunUseUnavailable)
                    self.assertEqual(guest["pid"], 4242)
                    payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                    _tips, table = self.render_assignment_table(payload)
                    self.assertIn(f'<td class="vcpus">{shown}</td>', table)

    def test_guest_gate_is_starting_just_before_the_start_report_limit(self) -> None:
        page = self.guest_gate_page(unconfirmed_age=FIXTURE_GUEST_START_LIMIT - 0.001)
        pending = next(row for row in page["walk"] if row["pid"] == 8201)
        self.assertEqual(pending.get("guest_unconfirmed"), "starting")
        self.assertNotIn("guest_run", pending)

    def test_guest_gate_is_not_confirmed_at_the_start_report_limit(self) -> None:
        page = self.guest_gate_page(unconfirmed_age=FIXTURE_GUEST_START_LIMIT)
        pending = next(row for row in page["walk"] if row["pid"] == 8201)
        self.assertEqual(pending.get("guest_unconfirmed"), "not confirmed")
        self.assertNotIn("guest_run", pending)

    def test_guest_cleanup_unconfirmed_shows_outside_running(self) -> None:
        for pid in (8200, 8201):
            with self.subTest(pid=pid):
                page = self.guest_gate_page(cleanup_pid=pid, what="devtools: test named")
                self.assertIn("devtools: test named · cleanup unconfirmed", page["mac_idle_alert"])
                self.assertFalse(any(row["pid"] in (pid, 8202) for row in page["walk"]))
                self.assertEqual(sum(memory_feed.shown_in_running_table(row) for row in page["walk"]), 1)

    def test_guest_unit_without_a_showrunner_omits_the_showrunner_field(self) -> None:
        for what in ("", "handler"):
            with self.subTest(what=what):
                page = self.guest_gate_page(unit="handler", what=what)
                payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                tips, _ = self.render_assignment_table(payload)
                for pid in (8200, 8201):
                    row = next(row for row in page["walk"] if row["pid"] == pid)
                    self.assertEqual((row["unit"], row.get("showrunner")), ("handler", ""))
                    if what:
                        self.assertEqual(row["title"]["unit"], "")
                    self.assertNotRegex("\n".join(tips["walk"][page["walk"].index(row)]), r"(?m)^Showrunner(?:  |$)")

    def test_guest_gate_rows_show_on_mac_linux_with_the_confirmed_attempt_or_not_confirmed(self) -> None:
        page = self.guest_gate_page()
        row = next(row for row in page["walk"] if row["pid"] == 8200)
        self.assertEqual(row.get("guest_run"), {"target": "mac-linux", "attempt": "guest-attempt"})
        self.assertNotIn("guest_unconfirmed", row)
        self.assertEqual((row.get("machine"), row.get("state")), ("mac-linux", "running"))
        self.assertIn("run_folder", row)
        self.assertEqual(row.get("run_folder"), memory_feed.RecordedRunFolder(
            "/home/gate-runner/build/claude/guest/8", "/home/gate-runner"))
        self.assertFalse(any(other["pid"] == 8202 for other in page["walk"]))
        unconfirmed = next(row for row in page["walk"] if row["pid"] == 8201)
        self.assertNotIn("guest_run", unconfirmed)
        self.assertIn("run_folder", unconfirmed)
        self.assertIsInstance(unconfirmed.get("run_folder"), memory_feed.RunFolderNotReported)
        self.assertEqual((unconfirmed.get("machine"), unconfirmed.get("guest_unconfirmed"), unconfirmed.get("state")),
                         ("mac-linux", "not confirmed", "running"))
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        tips, table = self.render_assignment_table(payload)
        self.assertEqual(table.count(f'data-tip="row:{row.get("key")}" tabindex="0"'), 1)
        text = "\n".join(tips["walk"][page["walk"].index(row)])
        self.assertIn("Runs on  mac-linux", text)
        self.assertIn("Folder  ~/build/claude/guest/8", text)
        self.assertIn("Testing  7 of 12 modules · 58.3%", text)
        self.assertIn("Targets  natedev or mac-linux or hana-gpu", text)
        self.assertNotIn("Guest attempt", text)
        self.assertNotIn("guest-attempt", text)
        for guest in (row, unconfirmed):
            self.assertNotIn("Memory  no memory reading", "\n".join(tips["walk"][page["walk"].index(guest)]))
        self.assertEqual(table.count('<div class="amounts">testing</div>'), 2)

        from scripts.build_queue import mac_run
        from scripts.build_queue.placement_test_support import (
            PlacementFixture, adopt_assignment, assignment_for, consume_permission,
            mac_linux_and_natedev_request, publish_candidate,
        )

        for job in (StepJob("gate"), HAND_MADE):
            with self.subTest(guest=job.step, check="admission restart"), PlacementFixture() as fixture:
                request = mac_linux_and_natedev_request(fixture, natedev=False)
                request = replace(request, identity=replace(request.identity, step=job.step, job=job))
                _ = publish_candidate(fixture, request)
                assignment = assignment_for(fixture, request)
                claim = adopt_assignment(fixture, request, assignment)
                with mock.patch.object(mac_run, "claim_held", return_value=True):
                    granted, = fixture.server.handle_request(consume_permission("guest-launch", assignment, claim))
                self.assertEqual(granted, wire.FirstAuthorization(assignment, claim, item=admission_records.MISSING_ITEM))
                folder = "/home/gate-runner/build/claude/guest/8"
                started = execution_identity.GuestExecution("mac-linux", assignment.attempt, folder, "/home/gate-runner")
                report = wire.ExecutionReport("guest-started", assignment, claim, execution_identity.ObservedExecution(started))
                _ = fixture.server.handle_request(wire.parse_request(wire.encode_request(report)))
                _ = fixture.run_pass()
                before, = fixture.server.handle_request(wire.ViewRequest())
                fixture.restart()
                _ = fixture.run_pass()
                after, = fixture.server.handle_request(wire.ViewRequest())

                for read in (before, after):
                    assert isinstance(read, wire.ViewReply), read
                    with mock.patch.object(queue_snapshot, "read_view_snapshot",
                                           return_value=fixture_published_view(read.reading)):
                        page = memory_feed.reading()
                    guest_row, = (item for item in page["walk"] if item.get("machine") == "mac-linux")
                    self.assertEqual(guest_row.get("guest_run"), {"target": "mac-linux", "attempt": assignment.attempt})
                    payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                    tips, _ = self.render_assignment_table(payload)
                    hover = "\n".join(tips["walk"][page["walk"].index(guest_row)]).splitlines()
                    if job == HAND_MADE:
                        self.assertNotIn("run_folder", guest_row)
                        self.assertFalse(any(line.startswith("Folder  ") for line in hover), hover)
                    else:
                        self.assertEqual(guest_row.get("run_folder"), memory_feed.RecordedRunFolder(folder, started.home))
                        self.assertIn("Folder  ~/build/claude/guest/8", hover)

    def test_running_gate_target_cell_shows_only_the_running_machine(self) -> None:
        # The user, 11-23: a running row shows one icon where it runs; the named targets go in the tooltip.
        page = self.guest_gate_page()
        row = next(row for row in page["walk"] if row["pid"] == 8200)
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        tips, table = self.render_assignment_table(payload)
        cells = dict(cast(list[tuple[str, str]],
            re.findall(r'<tr[^>]*data-tip="row:([^"]+)"[^>]*>(.*?)</tr>', table, flags=re.S)))
        self.assertEqual(machine_icons(cells[str(row.get("key"))]), [("run", "mac-linux")])
        self.assertIn("Targets  natedev or mac-linux or hana-gpu", "\n".join(tips["walk"][page["walk"].index(row)]))

    def test_consumed_unconfirmed_guest_gate_shows_one_mac_linux_row(self) -> None:
        base = captured_reading()
        now = base.explanation.now
        consumed = GatePlacementStep("gate-session", "fixture gate", "gate", "/fixture/claude_commands", 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=admission_records.PidNotRecorded(), started_at=now - 30, assignment_host="linux-guest",
            assignment_target="mac-linux", job=StepJob("gate"),
            counter=progress_profile.ProgressCounter("modules", 2, 5),
            execution=execution_identity.ExecutionEvidenceUnavailable("guest has no start record", now),
            placement_candidates=gate_candidates(placement.AllowedHost()))
        # Before the consume, the queue has no start time and the gate starts nothing on the guest.
        available = replace(consumed, session_id="available-session", started_at=0.0)
        hand_made = replace(consumed, session_id="hand-made-session", step=HAND_MADE.step, job=HAND_MADE,
                            started_at=now - 25, mac_placement="hand-made/attempt",
                            confirmed_guest=admission_records.ConfirmedGuest("hand-made-attempt"),
                            counter=progress_profile.NoCounter())
        native = GatePlacementStep("mac-session", "fixture mac gate", "gate", "/Mac/claude_commands", 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=8300, started_at=now - 20, assignment_host="mac", mac_placement="episode/native-attempt",
            job=StepJob("gate"))
        running = (consumed, available, hand_made, native)
        explained = tuple(admission_records.ExplainedRunningStep(step, admission_records.AdmissionTimeNotRecorded(),
            0, 0, 0, owner=str(index)) for index, step in enumerate(running))
        reading = replace(base, view=replace(base.view, running=running),
                          explanation=replace(base.explanation, running=explained))
        build = queue_view.MacBuild(8302, native.folder, native.started_at, "gate", "claude_commands",
            gate_label=queue_view.MacGateLabel.PLACEMENT, gate_placement=native.mac_placement)
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(now, (build,))),
              mock.patch.object(memory_feed, "mac_build_units", return_value={})):
            page = memory_feed.reading()
        remote = [row for row in page["walk"] if row.get("keep_text") == "remote memory is unavailable"]
        guest = next(row for row in remote if row["started_at"] == consumed.started_at)
        self.assertEqual((guest.get("machine"), guest.get("guest_unconfirmed")), ("mac-linux", "starting"))
        self.assertNotIn("guest_run", guest)
        hand, = (row for row in remote if "run_folder" not in row)
        self.assertEqual(hand.get("guest_run"), {"target": "mac-linux", "attempt": "hand-made-attempt"})
        self.assertIsInstance(hand.get("used"), admission_records.RunUseUnavailable)
        self.assertNotIn("read_at", hand)
        self.assertNotIn("cpu_share", hand)
        waiting = next(row for row in remote if row["started_at"] == 0 and row is not hand)
        self.assertEqual(waiting.get("machine"), "linux-guest")
        self.assertNotIn("guest_unconfirmed", waiting)
        host_row = next(row for row in remote if row["pid"] == native.pid)
        mac_row = next(row for row in page["walk"] if row["pid"] == build.pid)
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        tips, table = self.render_assignment_table(payload)
        counts = {name: table.count(f'data-tip="row:{row.get("key")}" tabindex="0"')
                  for name, row in (("guest", guest), ("waiting", waiting), ("hand made", hand),
                                    ("host", host_row), ("mac", mac_row))}
        # Each guest has one queue row. The Mac host run has one Mac build row.
        self.assertEqual(counts, {"guest": 1, "waiting": 0, "hand made": 1, "host": 0, "mac": 1})
        _, _, hand_cells = table.partition(f'data-tip="row:{hand.get("key")}" tabindex="0"')
        self.assertIn('<td class="cpu">—</td>', hand_cells.partition("</tr>")[0])
        # The icon cell keeps the guest icon. The Machine cell gives its confirmation status.
        self.assertIn('class="machine machine-icon run" data-machine="mac-linux"', table)
        # nate, 12-01 (List 1038): mac-linux shows a big Apple with a small Linux badge.
        self.assertIn('<use href="#machine-apple"></use></svg>'
                      + '<svg class="machine-badge" aria-hidden="true"><use href="#machine-linux"></use></svg>'
                      + '</span></td><td class="machine-label"><span class="machine" data-machine="mac-linux">mac-linux</span> starting</td>', table)
        text = "\n".join(tips["walk"][page["walk"].index(guest)])
        self.assertIn("Runs on  mac-linux", text)
        self.assertIn("Testing  2 of 5 modules · 40.0%", text)
        self.assertIn("Targets  natedev or mac-linux or hana-gpu", text)
        self.assertNotIn("Guest attempt", text)
        self.assertNotIn("unavailable", text.splitlines()[0])
        # The confirmation adds a pid and an attempt; the row keeps its key, so an open hover stays.
        confirmed = cast(memory_feed.RunRow, guest.copy())
        confirmed["pid"] = 8400
        confirmed["guest_run"] = memory_feed.ConfirmedGuestRun(target="mac-linux", attempt="guest-attempt")
        del confirmed["guest_unconfirmed"]
        self.assertEqual(memory_feed.step_key(confirmed), guest.get("key"))

    def render_assignment_table(self, payload: dict[str, object]) -> tuple[dict[str, list[list[str]]], str]:
        html = self.expected_page()
        tooltip = html.index("function field(")
        functions = html[tooltip:html.index("const tip = document.getElementById", tooltip)]
        start = html.index("const RUN_COST_FORMAT")
        render = (html[html.index("function rowAdd("):html.index("const queueMovePath =")]
                  + html[start:html.index("document.addEventListener('click'", start)])
        escape = html[html.index("function esc("):html.index("const consoleHidden =")]
        javascript = "globalThis.window=globalThis;" + staff_names.script({})[8:-9] + functions + render + escape + """
const elements = new Map();
const $ = id => {
  if (!elements.has(id)) elements.set(id, {style:{}, classList:{toggle(){}}, innerHTML:""});
  return elements.get(id);
};
function fitLabels() {}
const data = JSON.parse(require('fs').readFileSync(0, 'utf8'));
staffNames.set(data.staff_names);
runningRows = runningRowsFor(data, true, 0);
renderWalk(data);
process.stdout.write(JSON.stringify({
  walk:data.walk.map(row=>tipText('row:'+row.key,data)),
  waiters:data.waiters.map(row=>tipText('wait:'+row.key,data)),
  tools:[tipText('tools',data)],
  table:$("walk").innerHTML}));
"""
        script = self.root / "render-assignment-table.cjs"
        _ = script.write_text(javascript, encoding="utf-8")
        result = subprocess.run([node_executable(), str(script)], input=json.dumps(payload), text=True,
            capture_output=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rendered = cast(dict[str, object], json.loads(result.stdout))
        tips = {key: cast(list[list[str]], rendered[key]) for key in ("walk", "waiters", "tools")}
        return tips, cast(str, rendered["table"])

    def test_step_table_keeps_assignment_fields_with_report_tooltips(self) -> None:
        reading = cloud_reading(with_wait_reason(reservation_reading(), admission_records.StartSpacingWait(110)))
        units = ("cloud-unit", "waiting-unit")
        jobs = (StepJob("integrate"), StepJob("test-affected"))
        reading = replace(reading, cloud=tuple(
            replace(row, identity=replace(row.identity, session_id=unit, job=job))
            for row, unit, job in zip(reading.cloud, units, jobs, strict=True)))
        labels = {"cloud-unit": unit_labels.make_labels("cloud-unit", unit_labels.NoShowrunner(),
                                                       unit_labels.DirectsUnit("reassigned-unit"))}
        members = staff.StaffSnapshot(tuple(staff.StaffRow(staff.StaffId(unit), "unit", unit, staff.StaffRoot(),
            current_session=staff.StaffId(f"{unit}-session")) for unit in units))
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(unit_labels, "unit_labels_for", return_value=labels),
              mock.patch.object(staff, "snapshot", return_value=members),
              mock.patch.object(os, "cpu_count", return_value=4)):
            page = memory_feed.reading()
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        rows = [*page["walk"], *page["waiters"]]
        keys = [row.get("key") for row in rows]
        self.assertEqual(len(set(keys)), len(rows))
        for row in reversed(rows):
            original = row.get("key")
            cast(dict[str, object], cast(object, row))["name"] = "changed owner label"
            self.assertEqual(memory_feed.step_key(row), original)
        shown_walk = [row for row in cast(list[dict[str, object]], payload["walk"])
                      if row.get("queued") or row.get("kind") == "cloud"]
        shown_walk[0]["cpu_share"] = {"now": 88.44, "average": 3.24}
        tips, table = self.render_assignment_table(payload)
        self.assertNotIn('class="unit"', table)
        names = {f"{kind}:{key}": name for kind, key, name in cast(list[tuple[str, str, str]],
            re.findall(r'<div class="wrow[^"]*" data-tip="(row|wait):([^"]+)"[^>]*>'
                       + r'<span class="row-label"><span class="row-heading"><span class="name">(.*?)</span></span>'
                       + r'<span class="owner">', table, flags=re.S))}
        matches = cast(list[tuple[str, str, str]],
            re.findall(r'<tr[^>]*data-tip="(row|wait):([^"]+)"[^>]*>(.*?)</tr>', table, flags=re.S))
        cells = {f"{kind}:{key}": body for kind, key, body in matches}
        for collection, kind in (("walk", "row"), ("waiters", "wait")):
            rows = cast(list[dict[str, object]], payload[collection])
            local_position = 0
            for index, row in enumerate(rows):
                if kind == "row" and not (row.get("queued") or row.get("kind") == "cloud"):
                    continue
                if kind == "wait" and row.get("kind") != "cloud":
                    local_position += 1
                with self.subTest(kind=kind, pid=row["pid"]):
                    text = "\n".join(tips[collection][index])
                    cell = cells[f"{kind}:{row['key']}"]
                    progress = cast(dict[str, object], row.get("progress", {}))
                    place = (str(row.get("stage") or progress.get("phase", "—")) if kind == "row" else
                             "cloud" if row.get("kind") == "cloud" else str(local_position))
                    stage = f' data-stage="{place}"' if kind == "row" and place in ("building", "testing") else ""
                    self.assertIn(f'<td class="place"{stage}>{place}</td>', cell)
                    # List 1076: the Kill cell is at the row end and holds the pid.
                    pid_title = ' title="Kill is not available for this run yet"' if kind == "row" else ""
                    self.assertRegex(cell, r'<td class="row-action"><button type="button" class="row-add"[^>]*>.*</button></td>'
                                     + re.escape(f'<td class="kill"{pid_title} data-pid="{row["pid"]}"></td>') + "$")
                    machine = str(row.get("machine") or "")
                    if kind == "wait":
                        # A queued row shows a dim icon for each machine that can take it.
                        self.assertEqual(machine, "")
                        targets = cast(list[str], row["targets"])
                        self.assertTrue(targets)
                        self.assertEqual(machine_icons(cell), [("dim", target) for target in targets])
                    else:
                        self.assertTrue(machine)
                        self.assertEqual([name for _, name in machine_icons(cell)], [machine])
                    if kind == "wait":
                        self.assertIn('<td class="machine" colspan="5">', cell)
                        self.assertNotIn('class="vcpus"', cell)
                        self.assertNotIn('class="cpu"', cell)
                    else:
                        cpus = row.get("vcpus")
                        shown_cpus = str(cpus) if isinstance(cpus, int) else "—"
                        self.assertIn(f'<td class="vcpus">{shown_cpus}</td>', cell)
                        # List 1024: the share of the machine now, with the run's mean under it.
                        shown_share = ('88%<span class="cpu-average">avg 3.2%</span>' if row.get("cpu_share")
                                       else "—")
                        self.assertIn(f'<td class="cpu">{shown_share}</td>', cell)
                    title = cast(memory_feed.QueueRowTitle, row["title"])
                    # A row with no unit shows the step after ": " in its name.
                    name = str(row["name"])
                    shown_name = names[f"{kind}:{row['key']}"]
                    step = (title["step"] if row["unit"] not in ("", "—") else
                            name.partition(": ")[2])
                    self.assertIn(f'<th scope="row" class="step"><span class="cell-text">{step}</span></th>', cell)
                    if row.get("kind") == "cloud":
                        unit = units[0 if kind == "row" else 1]
                        prefix, _, step = name.partition(": ")
                        self.assertEqual(row["unit"], unit)
                        self.assertEqual(prefix, unit)
                        self.assertRegex(shown_name, r'^<span class="staff-name" data-color-text="role\.unit-director" '
                                                     + rf'style="color:[^"]+">{unit}</span>$')
                        self.assertIn(f"{unit} · {step}", text)
                        self.assertNotIn("Uses  ", text)
                        if kind == "row":
                            self.assertIn("Runs on  AWS", text)
                            self.assertIn("Testing  7 of 12 modules", text)
                        else:
                            self.assertIn("Waits for  AWS slot", text)
                    else:
                        self.assertEqual(row["unit"], "")
                        self.assertEqual(shown_name, name.partition(": ")[0])
                        self.assertIn(name, text)

    def test_cloud_step_keeps_its_unit_color_after_the_session_is_replaced(self) -> None:
        reading = cloud_reading(reservation_reading())
        running = reading.cloud[0]
        unit = running.identity.unit
        running = replace(running, identity=replace(running.identity, session_id=unit, job=StepJob("integrate")))
        reading = replace(reading, cloud=(running, *reading.cloud[1:]))
        director = staff.StaffRow(staff.StaffId(unit), "unit", unit, staff.StaffRoot(),
                                 current_session=staff.StaffId("replacement-session"))
        members = staff.StaffSnapshot((director,))
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(staff, "snapshot", return_value=members)):
            page = memory_feed.reading()
        row, = [row for row in page["walk"] if row.get("kind") == "cloud"]
        self.assertEqual(row["unit"], unit)
        self.assertEqual(row["name"], "cloud-unit: integrate")
        self.assertEqual(row.get("name_parts"), [{"kind": "staff", "text": unit}, {"kind": "text", "text": ": integrate"}])
        self.assertIn('data-color-text="role.unit-director"', page.get("staff_names", {}).get(unit, ""))

    def test_ci_services_count_once_in_build_tools_at_any_size(self) -> None:
        self.check_ci_service_ram(717 * 1024 ** 2, 16 * 1024 ** 2)

    def test_ci_cargo_growth_leaves_both_service_amounts_unchanged(self) -> None:
        overhead = 200 * 1024 ** 2
        self.check_ci_service_ram(overhead, overhead, cargo_growth=admission_records.GIB)

    def test_ci_cargo_growth_between_reads_keeps_the_service_amount(self) -> None:
        mib = 1024 ** 2
        self.check_ci_service_ram(200 * mib, 200 * mib, cargo_growth=admission_records.GIB, growth_after_slice_read=True)

    def test_ci_service_lines_can_exceed_the_saved_charge(self) -> None:
        mib = 1024 ** 2
        charge = 400 * mib
        first = charge * 201 // 401
        self.check_ci_service_ram(201 * mib, 200 * mib, saved_charge=charge,
                                  expected_shares=(first, charge - first))

    def test_ci_service_with_unreadable_memory_keeps_its_line(self) -> None:
        unit = self.root / "github-runner-hana-linux-1.service"
        pid, amount = 701, 200 * 1024 ** 2
        history = memory_feed.CIRunnerHistory()
        write_scope(unit, members=(pid,))
        write_process(self.root / "proc", pid, amount)
        self.assertEqual(memory_feed.ci_runner_service_ram((unit,), (), history)[0]["bytes"], amount)
        _ = (self.root / "proc" / str(pid) / "status").write_text("VmRSS: 1024 kB\n")
        service, = memory_feed.ci_runner_service_ram((unit,), (), history)
        self.assertEqual(service["name"], "hana-linux-1")
        self.assertIsInstance(service["bytes"], admission_records.ReadingUnavailable)

    def test_ci_service_rejects_a_partial_sample_when_a_member_stat_is_unreadable(self) -> None:
        busy, idle = (self.root / f"github-runner-hana-linux-{index}.service" for index in (1, 2))
        proc = self.root / "proc"
        amount = 100 * 1024 ** 2
        write_scope(busy, members=(701, 702, 704))
        write_scope(idle, members=(703,))
        write_process(proc, 701, amount)
        write_process(proc, 702, amount)
        write_process(proc, 703, 2 * amount)
        history = memory_feed.CIRunnerHistory()
        expected = [{"name": "hana-linux-1", "bytes": 2 * amount}, {"name": "hana-linux-2", "bytes": 2 * amount}]
        self.assertEqual(memory_feed.ci_runner_service_ram((busy, idle), (), history), expected)

        stat = proc / "702/stat"
        identity = stat.read_bytes()
        _ = stat.write_text("bad stat\n")
        for _ in range(2):
            services = memory_feed.ci_runner_service_ram((busy, idle), (), history)
            self.assertEqual(memory_feed.ci_service_shares(services, 4 * amount), (expected, 0))
        services = memory_feed.ci_runner_service_ram((busy, idle), (), history)
        shares, remaining = memory_feed.ci_service_shares(services, 4 * amount)
        self.assertEqual(shares[0]["name"], "hana-linux-1")
        self.assertIsInstance(shares[0]["bytes"], admission_records.ReadingUnavailable)
        self.assertEqual(shares[1], expected[1])
        self.assertEqual(remaining, 2 * amount)

        _ = stat.write_bytes(identity)
        self.assertEqual(memory_feed.ci_runner_service_ram((busy, idle), (), history), expected)

    def test_ci_service_exit_keeps_the_last_good_reading_for_two_samples(self) -> None:
        unit = self.root / "github-runner-hana-linux-1.service"
        pid, amount = 701, 200 * 1024 ** 2
        proc = self.root / "proc"
        history = memory_feed.CIRunnerHistory()
        write_scope(unit, members=(pid,))
        write_process(proc, pid, amount)
        expected = {"name": "hana-linux-1", "bytes": amount}
        self.assertEqual(memory_feed.ci_runner_service_ram((unit,), (), history), [expected])
        process_memory = gate.process_memory

        def exit_during_status_read(pids: set[int], proc_root: Path) -> admission_records.MeasuredMemory:
            (proc_root / str(pid) / "status").unlink()
            (proc_root / str(pid) / "stat").unlink()
            return process_memory(pids, proc_root)

        with mock.patch.object(gate, "process_memory", side_effect=exit_during_status_read):
            self.assertEqual(memory_feed.ci_runner_service_ram((unit,), (), history), [expected])
        self.assertEqual(memory_feed.ci_runner_service_ram((unit,), (), history), [expected])
        service, = memory_feed.ci_runner_service_ram((unit,), (), history)
        self.assertEqual(service["name"], expected["name"])
        self.assertIsInstance(service["bytes"], admission_records.ReadingUnavailable)
        write_process(proc, pid, amount * 2)
        self.assertEqual(memory_feed.ci_runner_service_ram((unit,), (), history), [{**expected, "bytes": amount * 2}])

    def test_ci_tooltip_lines_add_to_the_build_tools_total(self) -> None:
        mib = 1024 ** 2
        charge = 800 * mib
        first = charge * 205 // 315
        self.check_ci_service_ram(205 * mib, 110 * mib, saved_charge=charge,
                                  expected_shares=(first, charge - first),
                                  expected_tooltip=["Build tools  0.8 GiB", "RAM that build tools use now\n"
                                      + "rust-analyzer  0.0 GiB\n+ sccache  0.0 GiB\n"
                                      + "+ hana CI service hana-linux-1  0.5 GiB\n"
                                      + "+ hana CI service hana-linux-2  0.3 GiB\n"
                                      + "+ Python tests  0.0 GiB\n+ Waiting runs  0.0 GiB"])

    def test_ci_services_use_the_saved_charge_for_the_page_cap(self) -> None:
        mib = 1024 ** 2
        charge = 400 * mib
        first = charge * 205 // 315
        self.check_ci_service_ram(205 * mib, 110 * mib, saved_charge=charge,
                                  expected_shares=(first, charge - first))

    def test_ci_service_excludes_a_compiler_that_starts_during_the_sample(self) -> None:
        self.check_ci_service_ram(200 * 1024 ** 2, 200 * 1024 ** 2,
                                  compiler_starts_at_table=True, check_totals=False)

    def test_ci_tooltip_keeps_the_name_when_a_service_read_fails(self) -> None:
        mib = 1024 ** 2
        self.check_ci_service_ram(201 * mib, 200 * mib, saved_charge=400 * mib, idle_unreadable=True,
                                  expected_shares=(201 * mib, None),
                                  expected_tooltip=["Build tools  0.4 GiB", "RAM that build tools use now\n"
                                      + "rust-analyzer  0.0 GiB\n+ sccache  0.0 GiB\n"
                                      + "+ hana CI service hana-linux-1  0.2 GiB\n"
                                      + "+ hana CI service hana-linux-2  unavailable\n"
                                      + "+ Python tests  0.0 GiB\n+ Waiting runs  0.0 GiB\n"
                                      + "+ Other build tools  0.2 GiB"])

    def test_ci_service_shares_keep_the_ratio_when_live_use_changes(self) -> None:
        mib = 1024 ** 2
        for busy, idle in ((300, 100), (330, 110)):
            with self.subTest(busy=busy, idle=idle):
                self.check_ci_service_ram(busy * mib, idle * mib, saved_charge=400 * mib,
                                          expected_shares=(300 * mib, 100 * mib), check_totals=False)

    def check_ci_service_ram(self, overhead: int, idle_use: int, *, cargo_growth: int = 0,
                             growth_after_slice_read: bool = False, saved_charge: int | None = None,
                             expected_shares: tuple[int, int | None] | None = None,
                             idle_unreadable: bool = False, compiler_starts_at_table: bool = False,
                             expected_tooltip: list[str] | None = None, check_totals: bool = True) -> None:
        gib = admission_records.GIB
        cgroup = self.root / "ci"
        cargo_pid, compiler_pid = 702, 704
        cargo = 2 * gib
        inputs = reservation_reading().explanation.decided_from
        reservations = ({**inputs.reservations[0], "pid": cargo_pid, "start_time": str(cargo_pid)},)
        for scoped in ((False,) if compiler_starts_at_table else (False, True)):
            with self.subTest(scoped=scoped):
                root = cgroup / ("scoped" if scoped else "process")
                busy, idle = (root / f"github-runner-hana-linux-{index}.service" for index in (1, 2))
                cargo_now = cargo + cargo_growth
                # The runner counters can precede the Cargo process or scope counters.
                runner_use = (cargo if growth_after_slice_read else cargo_now) + overhead
                busy_pids = (701,) if scoped else (701, cargo_pid)
                if not scoped and not compiler_starts_at_table:
                    busy_pids = (*busy_pids, compiler_pid)
                write_scope(busy, members=busy_pids,
                            current=runner_use, anonymous=runner_use)
                write_scope(idle, members=(703,), current=idle_use, anonymous=idle_use)
                proc = self.root / "proc"
                write_process(proc, 701, overhead)
                write_process(proc, 703, idle_use)
                if idle_unreadable:
                    _ = (proc / "703" / "status").write_text("VmRSS: 204800 kB\n")
                if scoped:
                    scope = busy / "cargo.scope"
                    write_scope(scope, members=(cargo_pid, compiler_pid), current=cargo_now, anonymous=cargo_now)
                    source = admission_records.ScopeSource(scope, frozenset({cargo_pid}))
                else:
                    write_process(proc, cargo_pid, cargo)
                    if not compiler_starts_at_table:
                        write_process(proc, compiler_pid, cargo_growth, parent=cargo_pid)
                    source = admission_records.ProcessSource((admission_records.ProcessAnonymousUse(
                        cargo_pid, admission_records.AnonymousRunUse(cargo)),))
                running = replace(inputs.running[0], pid=cargo_pid, ci_runner="hana-linux-1", measured=admission_records.MeasuredMemory(
                    cargo, anonymous=admission_records.AnonymousRunUse(cargo), anonymous_source=source))
                charge = overhead + idle_use if saved_charge is None else saved_charge
                service = admission_records.RunningStep("", "hana-ci.slice", "service", str(root), 0,
                    admission_records.UnownedSliceMemory(charge,
                        anonymous=admission_records.AnonymousRunUse(charge), cgroup=str(root),
                        owner="hana-ci.slice", pid=701, job_state=RunningServiceJob(199_000)), pid=701)
                reading = gate.queue_read_from(replace(inputs, reservations=reservations, running=(running, service)),
                                               admission_policy_fixture())

                process_table = gate.process_table

                def start_compiler_after_table_sample(proc_root: Path = proc) -> dict[int, gate.ProcessIdentity]:
                    table = process_table(proc_root)
                    if compiler_starts_at_table and compiler_pid not in table:
                        write_process(proc, compiler_pid, gib, parent=cargo_pid)
                        _ = (busy / "cgroup.procs").write_text(f"701\n{cargo_pid}\n{compiler_pid}\n")
                    return table

                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                      mock.patch.object(memory_feed, "build_tool_ram", return_value=memory_feed.BuildToolRam(0, 0, 0)),
                      mock.patch.object(gate, "process_table", side_effect=start_compiler_after_table_sample)):
                    page = memory_feed.reading()
                if compiler_starts_at_table:
                    self.assertTrue((proc / str(compiler_pid) / "status").is_file())
                if expected_tooltip is not None:
                    tips, _ = self.render_assignment_table(cast(dict[str, object], json.loads(memory_feed.page_json(page))))
                    self.assertEqual(tips["tools"], [expected_tooltip])
                ram = page["ram"]
                if check_totals:
                    room = reading.explanation.room
                    assert isinstance(room, admission_records.MemoryRoom) and not room.unavailable_runs
                    self.assertEqual(page["cap"], memory_feed.gib(room.build_cap_bytes(0)))
                    self.assertEqual(page["taken"], memory_feed.gib(room.build_cap_bytes(0) - room.room))
                    self.assertEqual(page["room"], memory_feed.gib(room.room))
                first, second = expected_shares or (overhead, idle_use)
                self.assertEqual([part["name"] for part in ram["ci_services"]], ["hana-linux-1", "hana-linux-2"])
                self.assertEqual(ram["ci_services"][0]["bytes"], first)
                if second is None:
                    self.assertIsInstance(ram["ci_services"][1]["bytes"], admission_records.ReadingUnavailable)
                else:
                    self.assertEqual(ram["ci_services"][1]["bytes"], second)
                self.assertEqual(ram["build_tools_bytes"], charge)
                self.assertEqual(ram["other_build_tools_bytes"], charge - first - (second or 0))
                self.assertEqual(ram["queued_builds_bytes"], cargo)
                self.assertEqual(ram["cap_bytes"], cargo + charge + ram["build_covered_bytes"] + ram["room_bytes"])
                row, = page["walk"]
                self.assertTrue(row.get("queued"))
                self.assertEqual(row["name"], "hana CI: nextest")
                self.assertNotIn(row["pid"], (701, 703))

    def test_the_feed_publishes_configured_colors_for_both_themes(self) -> None:
        original = self.configuration.read_text()
        keys = ("remote_memory", "machine_natedev", "machine_mac", "machine_aws")
        for theme in ("light", "dark"):
            for index, key in enumerate(keys):
                value = f"{index + 1:06x}"
                text = "\n".join(f"{key}_{theme}={value}" if line.startswith(f"{key}_{theme}=") else line
                                 for line in original.splitlines())
                with self.subTest(theme=theme, key=key):
                    _ = self.configuration.write_text(text)
                    configuration = memory_feed.read_configuration()
                    with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(captured_reading())):
                        page = memory_feed.reading(configuration)
                    palette = page["colors"]["light"] if theme == "light" else page["colors"]["dark"]
                    actual = palette["remote_memory"] if key == "remote_memory" else palette["machines"].get(key.removeprefix("machine_"))
                    self.assertEqual(actual, "#" + value)

    def test_waiting_and_unmatched_ci_jobs_do_not_claim_admission(self) -> None:
        from scripts.build_queue.scope_activity import WaitingServiceJob, UnmatchedServiceJob

        for state in (WaitingServiceJob(199_000), UnmatchedServiceJob(199_000), RunningServiceJob(199_000)):
            with self.subTest(state=state):
                step = admission_records.RunningStep("", "hana-ci.slice", "service", "/ci", 0,
                    admission_records.UnownedSliceMemory(admission_records.GIB // 8, owner="hana-ci.slice",
                        anonymous=admission_records.AnonymousRunUse(admission_records.GIB // 8),
                        job_state=RunningServiceJob(199_000), service_job_state=state, pid=701), pid=701)
                reading = with_wait_reason(captured_reading(running=(step,)), admission_records.StartSpacingWait(110))
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
                    page = memory_feed.reading()
                self.assertFalse(page["walk"])
                self.assertIn("another step just started; the queue waits a few seconds between starts", page["waiters"][0]["reason"])
                self.assertEqual(page["taken"], 0.125)
                self.assertEqual(page["ram"]["build_tools_bytes"], admission_records.GIB // 8)

    def test_parentless_owner_keeps_its_name_and_names_its_steps(self) -> None:
        reading = with_wait_reason(reservation_reading(), admission_records.ReadyForAdmission())
        labels = {step.session_id: unit_labels.UnitLabels("solo")
                  for step in (*reading.view.running, *reading.view.waiting)}
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(unit_labels, "unit_labels_for", return_value=labels)):
            page = memory_feed.reading()
        running, = [row for row in page["walk"] if row.get("queued")]
        waiting, = page["waiters"]
        for row in (running, waiting):
            self.assertEqual(row.get("showrunner"), "solo")
            self.assertEqual(row["unit"], "—")
            self.assertTrue(row["name"].startswith("solo: "))

    def test_type_check_verb_names_the_nightly_job_of_its_gate_command(self) -> None:
        verb = ["python3", "/repo/scripts/copies/copies.py", "basedpyright", "--repo", "/repo", "--production", "builds"]
        cases = (
            (verb, StepJob("test-nightly", branch="main")),
            ([*verb, "--branch", "sdlc"], StepJob("test-nightly", branch="sdlc")),
            # Without a repo, the verb names no gate command.
            ([*verb[:3], *verb[5:]], OTHER_COMMAND),
        )
        with tempfile.TemporaryDirectory() as folder:
            proc = Path(folder)
            for pid, (command, expected) in enumerate(cases, start=10):
                with self.subTest(command=command):
                    (proc / str(pid)).mkdir()
                    _ = (proc / str(pid) / "cmdline").write_bytes(b"\0".join(part.encode() for part in command) + b"\0")
                    # The queue checks the gate job of the copies.py owner with this reading.
                    self.assertEqual(memory_feed.step_job("gate", pid, proc), expected)

    def test_gate_rows_name_the_job_from_the_command_arguments(self) -> None:
        gate_command = ["python3", "/repo/scripts/production/gate.py", "--merge-branch", "sdlc"]
        cases = (
            (["--unit", "handler", "--checkpoint", "abc"], StepJob("integrate", unit="handler", branch="sdlc")),
            (["--tests-only", "--full"], StepJob("test-all", branch="")),
            (["--tests-only", "--module", "a", "--module=b"], StepJob("test-modules", modules=2)),
            (["--tests-only"], StepJob("test-all")),
            (["--nightly"], StepJob("test-nightly", branch="sdlc")),
        )
        names = read_step_names()
        with tempfile.TemporaryDirectory() as folder:
            proc = Path(folder)
            for pid, (arguments, expected) in enumerate(cases, start=10):
                with self.subTest(arguments=arguments):
                    (proc / str(pid)).mkdir()
                    command = gate_command[:2] + arguments + (gate_command[2:] if expected.branch else [])
                    _ = (proc / str(pid) / "cmdline").write_bytes(b"\0".join(part.encode() for part in command) + b"\0")
                    job = memory_feed.step_job("gate", pid, proc)
                    self.assertEqual(job, expected)
                    notes = memory_feed.job_notes(job, names)
                    self.assertTrue(notes.get("about"))
                    # nate, 12-01 (List 898): a job that only tests changes no branch, so its changes text is empty.
                    self.assertEqual(notes.get("changes"), "sdlc branch" if expected.step == "integrate" else "")
            self.assertIsInstance(memory_feed.step_job("nextest", 10, proc), memory_feed.NotGateStep)
            self.assertIsInstance(memory_feed.step_job("gate", 99, proc), memory_feed.CommandUnreadable)
        for command, named in (
            (["python3", "-X", "dev", "/repo/scripts/production/gate.py", "--affected"], StepJob("test-affected")),
            (["py", "gate.py", "--affected", "--full"], StepJob("test-all")),
            (["python3", "gate.py", "--affected", "--module", "a"], StepJob("test-modules", modules=1)),
            (["python3", "/repo/scripts/production/gate.py", "--unit", "handler", "--merge-branch", "sdlc"],
             StepJob("integrate", unit="handler", branch="sdlc")),
            (["python3", "-m", "scripts.production.gate", "--unit", "handler", "--merge-branch=sdlc"],
             StepJob("integrate", unit="handler", branch="sdlc")),
            (["gate.py", "--tests-only"], StepJob("test-all")),
            (["gate.py", "--tests-only", "--module=a", "--module", "b"], StepJob("test-modules", modules=2)),
            (["gate.py", "--nightly", "--merge-branch", "sdlc"], StepJob("test-nightly", branch="sdlc")),
            (["./scripts/lib/py", "scripts/production/gate.py", "--types-only", "--merge-branch", "main"],
             StepJob("test-nightly", branch="main")),
            # The daily type check keeps the nightly job name.
            (["./scripts/lib/py", "scripts/production/gate.py", "--types-only", "--nightly-report",
              "--merge-branch", "main"],
             StepJob("test-nightly", branch="main")),
            (["gate.py", "--promote-only", "--merge-branch", "sdlc"], StepJob("promote", branch="sdlc")),
            (["python3", "-m", "scripts.production.gate", "--tests-only"], StepJob("test-all")),
            (["python3", "-m", "scripts.production.gate", "--tests-only", "--module=a"],
             StepJob("test-modules", modules=1)),
            (["python3", "-mscripts.production.gate", "--nightly", "--merge-branch=sdlc"],
             StepJob("test-nightly", branch="sdlc")),
            (["python3", "-m", "scripts.production.gate", "--promote-only", "--merge-branch", "sdlc"],
             StepJob("promote", branch="sdlc")),
            (["python3", "/repo/scripts/production/gate.py", "--affected"], StepJob("test-affected")),
            (["gate.py", "--affected", "--full"], StepJob("test-all")),
            (["gate.py", "--affected", "--module", "a", "--module=b"], StepJob("test-modules", modules=2)),
            (["python3", "-m", "scripts.production.gate", "--affected"], StepJob("test-affected")),
            (["python3", "-m", "scripts.production.gate", "--affected", "--full"], StepJob("test-all")),
            (["python3", "-m", "scripts.production.gate", "--affected", "--module=a"],
             StepJob("test-modules", modules=1)),
            (["targeted_test.py"], OTHER_COMMAND),
            (["python3", "-c", "pass", "gate.py"], OTHER_COMMAND),
            (["python3", "tool.py", "gate.py", "--affected"], OTHER_COMMAND),
            (["verify.sh", "--session-dir", "/session", "lint"], StepJob("lint")),
            (["bash", "verify.sh", "test", "hana"], StepJob("test")),
            (["python3", "-cpass", "gate.py"], OTHER_COMMAND),
            (["python3", "-Bc", "pass", "gate.py"], OTHER_COMMAND),
            (["python3", "-", "gate.py"], OTHER_COMMAND),
            (["bash", "-c", "true", "verify.sh"], OTHER_COMMAND),
            (["python3", "-Xdev", "-mscripts.production.gate", "--nightly"], StepJob("test-nightly")),
            (["python3", "-u", "-W", "ignore", "gate.py", "--tests-only", "--full"], StepJob("test-all")),
            (["cargo", "build"], OTHER_COMMAND),
        ):
            with self.subTest(command=command):
                self.assertEqual(command_job(command), named)
        about = "Merges the checkpoint into the sdlc branch, runs every test module, then pushes sdlc"
        self.assertEqual(names.about(StepJob("integrate", unit="handler", branch="sdlc")), about)
        self.assertEqual(names.about(StepJob("test-all")), "Runs every test module")
        reading = reservation_reading()
        integrate = StepJob("integrate", unit="handler", branch="sdlc")
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(memory_feed, "step_job", return_value=integrate)):
            page = memory_feed.reading()
        running, = [row for row in page["walk"] if row.get("queued")]
        for row in (running, *page["waiters"]):
            self.assertEqual(row.get("changes"), "sdlc branch")
            self.assertEqual(row.get("about"), about)
            self.assertIn("integrate", row["name"])

    def test_step_descriptions_use_the_current_templates_and_recorded_work(self) -> None:
        path = self.root / "build_steps.conf"
        _ = write_config_fixture(path, "about.verify-final=Runs the final checks and tests\n")
        names = read_step_names()
        verify = admission_records.VerifyCall("final", "verify final hana", 2, 2)
        notes = memory_feed.job_notes(memory_feed.NotGateStep(), names,
                                     step="nextest", verify=verify)
        self.assertEqual(notes.get("about"), "Runs the final checks and tests")
        self.assertNotIn("changes", notes)
        for step, ci, kind, expected in (
            ("bench", True, "build-step", "Runs the selected benchmarks for CI"),
            ("nextest", True, "build-step", "Runs the selected tests for CI"),
            ("c", False, "build-step", "Checks that the selected targets compile"),
            ("", False, "compiler-cache", "This cache stores compiled code for reuse"),
            ("", False, "unowned-processes", "These processes run outside the queue"),
        ):
            with self.subTest(step=step, kind=kind):
                notes = memory_feed.job_notes(memory_feed.NotGateStep(), names, step=step, ci=ci, kind=kind)
                self.assertEqual(notes.get("about"), expected)

    def test_full_affected_test_keeps_changes_without_a_unit(self) -> None:
        self.assert_full_affected_test_keeps_changes("test-affected")

    def assert_full_affected_test_keeps_changes(self, step: str) -> None:
        reading = with_wait_reason(captured_reading(), admission_records.ReadyForAdmission())
        waiter = replace(reading.view.waiting[0], step=step, session_id="missing-session", unit="")
        reading = replace(reading, view=replace(reading.view, waiting=(waiter,)))
        proc = self.root / "proc"
        command = proc / str(waiter.pid) / "cmdline"
        command.parent.mkdir()
        _ = command.write_bytes(b"python3\0gate.py\0--affected\0--full\0")
        _ = write_config_fixture(self.root / "build_steps.conf",
                                 "names.test-all=test all\nabout.test-all=runs every test\nabout.gate-job=\n")
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            page = memory_feed.reading()
        row, = page["waiters"]
        # Every row has a description (b1ea3138c0). A run that only tests has empty changes text (nate, 12-01, List 898).
        self.assertEqual(row.get("changes"), "")
        self.assertEqual(row.get("about"), "runs every test")
        self.assertEqual(row["unit"], "")
        self.assertIn("test all", row["name"])

    def test_local_test_counters_reach_the_page_through_admission(self) -> None:
        for step in ("test-affected", "gate", "nextest", "test", "t"):
            with self.subTest(step=step):
                with AdmissionFixture() as fixture, fixture.loop_turn():
                    owner = fixture.proc.spawn()
                    sidecar = fixture.scope(owner)
                    request = replace(fixture.request(owner=owner, step=step), sidecar=str(sidecar))
                    grant = only_admitted(fixture.server.handle_request(request))
                    phase = "suites:1" if step in ("test-affected", "gate") else "test:1"
                    counter = progress_profile.ProgressCounter(phase, 7, 12)
                    progress_profile.publish_counter(sidecar, counter)
                    _ = fixture.run_pass()
                    reply, = fixture.server.handle_request(wire.ViewRequest())
                    assert isinstance(reply, wire.ViewReply)
                    reading = reply.reading
                    running, = [row for row in reading.view.running if row.pid == owner.pid]
                    self.assertEqual(queue_view.step_counter(running), counter)
                    fixture.release(grant)
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
                    page = memory_feed.reading()
                row, = [row for row in page["walk"] if row["pid"] == owner.pid]
                self.assertEqual(row.get("progress"), {"kind": "RowProgress", "phase": "testing",
                    "unit": "modules" if phase == "suites:1" else "tests",
                    "done": 7, "total": 12, "percent": counter.percent})
                self.assertTrue(row.get("queued"))



    def remote_verify_kill_page(self, target: Literal["hana-gpu", "mac"], *, verified: bool = True
                                ) -> tuple[memory_feed.MemoryPage, str]:
        """Publish a remote Verify step and the checked stop route of its local owner."""
        now = captured_reading().explanation.now
        name = "startup" if target == "mac" else "builds"
        owner = staff.StaffRow(staff.StaffId(name), "unit", name, staff.StaffRoot(),
                               current_session=staff.StaffId(name))
        run = LiveBuildRun(101 if target == "mac" else 102, "77", 0)
        step = admission_records.RunningStep(name, name, "nextest", "/fixture/hana", 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=admission_records.PidNotRecorded(), started_at=now - 30, project="hana", owner_run=run, unit=name,
            assignment_target=target, assignment_host=target, mac_placement="episode/attempt" if target == "mac" else "",
            remote_claim=placement.ProviderClaimReference("mac" if target == "mac" else "ssh", target, WHOLE_MAC,
                execution_identity.assigned_claim_id("episode", "attempt"), "episode", "attempt"),
            verify=admission_records.VerifyCall("test", "verify test hana", 1, 1), job=StepJob("test"))
        candidate = kill_action.GateRunCandidate(run.pid, run.start_time, step.session_id, "verify.sh")
        stop = kill_action.GateKillTarget(candidate, kill_action.GateChild(run.pid, run.start_time, "verify.sh"),
                                         owner.id, f"{name}, a unit director", name, "unit director")
        build = queue_view.MacBuild(710001, "/Users/nate/hana", now - 20, "cargo nextest run", "hana",
                                    queue_view.MacBuilding(), gate_label=queue_view.MacGateLabel.PLACEMENT,
                                    gate_placement=step.mac_placement)
        reading = captured_reading(running=(step,))
        native = queue_view.MacBuildReading(now, (build,) if target == "mac" else ())
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner,))),
              mock.patch.object(memory_feed, "host_name", return_value="natedev"),
              mock.patch.object(queue_view, "read_mac_builds", return_value=native),
              mock.patch.object(kill_action, "verify_owner_target",
                                return_value=stop if verified else kill_action.NoStopRoute())):
            return memory_feed.reading(), candidate.reference

    def test_remote_verify_rows_show_the_verified_kill(self) -> None:
        for target in ("hana-gpu", "mac"):
            for verified in (True, False):
                with self.subTest(target=target, verified=verified):
                    page, reference = self.remote_verify_kill_page(target, verified=verified)
                    row, = (row for row in page["walk"] if row.get("machine") == target
                            and (target != "mac" or row.get("kind") == "mac-build"))
                    self.assertEqual(row.get("kill_ref"), reference if verified else None)

    def test_native_mac_row_shows_stage_unit_and_memory_without_changing_local_totals(self) -> None:
        baseline = reservation_reading()
        now = baseline.explanation.now
        build = queue_view.MacBuild(710001, "/Users/nate/rust/hana", now - 45,
            "cargo nextest run --test-threads 12", "hana", queue_view.MacTesting(710002),
            3 * admission_records.GIB, 8, progress_profile.ProgressCounter("test:1", 7, 10), "trunk")
        native = queue_view.MacBuildReading(now, (build,))
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(baseline)):
            before = memory_feed.reading()
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(baseline)),
              mock.patch.object(queue_view, "read_mac_builds", return_value=native),
              mock.patch.object(memory_feed, "mac_build_units", return_value={710001: unit_labels.UnitLabels("", unit="trunk")})):
            page = memory_feed.reading()
        row = cast(memory_feed.MacBuildRow, next(row for row in page["walk"] if row["pid"] == 710001))
        self.assertEqual(row["kind"], "mac-build")
        self.assertEqual(row["name"], "trunk: nextest")
        self.assertEqual(row["repository"], "hana")
        self.assertEqual(row["showrunner"], "—")
        self.assertEqual(row["machine"], "mac")
        self.assertEqual(row["unit"], "trunk")
        self.assertEqual(row["stage"], queue_view.MacTesting(710002))
        self.assertEqual(row["used"], 3)
        self.assertEqual(row["vcpus"], 12)
        self.assertEqual(row.get("progress"), {"kind": "RowProgress", "phase": "testing", "unit": "tests",
            "done": 7, "total": 10, "percent": 70})
        for field in ("counted", "reserved", "need"):
            self.assertNotIn(field, row)
        for field in ("used", "reserved", "taken", "room", "cap", "other", "shown_reserved"):
            self.assertEqual(page.get(field), before.get(field), field)

    def test_decoded_ci_rows_use_the_configured_label_when_the_recorded_label_is_unknown(self) -> None:
        _ = (self.root / "build_admission.conf").write_text("ci_label=Fixture CI · {runner} · {job}\n")
        base = with_wait_reason(reservation_reading(), admission_records.ReadyForAdmission())
        inputs = base.explanation.decided_from
        runner = "hana-linux-2"
        running = replace(inputs.running[0], ci_runner=runner, session_name="unregistered session")
        waiting = replace(base.view.waiting[0], ci_runner=runner, session_name="unregistered session")
        reading = gate.queue_read_from(replace(inputs, running=(running,)), admission_policy_fixture())
        reading = replace(reading, view=replace(reading.view, waiting=(waiting,)))
        reply = wire.parse_reply(wire.encode_reply(wire.ViewReply(reading)))
        assert isinstance(reply, wire.ViewReply)
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reply.reading)):
            page = memory_feed.reading()
        run, = page["walk"]
        wait, = page["waiters"]
        for row, pid in ((run, 50), (wait, 200)):
            with self.subTest(pid=pid):
                self.assertEqual((row["pid"], row["name"]), (pid, "hana CI: nextest"))
                self.assertEqual(row.get("ci_label"), "hana CI")
                self.assertEqual(row["title"], {"unit": "", "step": "hana CI"})

    def test_a_waiting_ci_step_shows_its_job_start_and_age(self) -> None:
        _ = (self.root / "build_admission.conf").write_text("ci_label=Fixture CI · {runner} · {job}\n")
        base = with_wait_reason(reservation_reading(), admission_records.ReadyForAdmission())
        started = base.explanation.now - 70 * 60
        waiting = replace(base.view.waiting[0], ci_runner="hana-linux-2", session_name="unregistered session",
                          ci_job_start=admission_records.JobStart(started))
        reading = replace(base, view=replace(base.view, waiting=(waiting,)))
        reply = wire.parse_reply(wire.encode_reply(wire.ViewReply(reading)))
        assert isinstance(reply, wire.ViewReply)
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reply.reading)), \
             mock.patch.dict(os.environ, {"USER_ZONE": "UTC"}):
            page = memory_feed.reading()
        wait, = page["waiters"]
        clock = datetime.fromtimestamp(started, UTC).strftime("%H:%M")
        self.assertEqual(wait.get("job_start"), f"{clock} UTC · 1h 10m ago")

    def test_ci_feed_rejects_incomplete_label_templates(self) -> None:
        for template, valid in (("CI {runner} {job}", "CI hana-linux-2 compile"),
                                ("CI {runner} ({job})", "CI hana-linux-2 (compile)")):
            _ = (self.root / "build_admission.conf").write_text(f"ci_label={template}\n")
            for job, expected in (("compile", valid), ("—", "hana CI"), ("", "hana CI"), ("  ", "hana CI")):
                with self.subTest(template=template, job=job):
                    self.assertEqual(memory_feed.ci_step_label("hana-linux-2", job), expected)

    def test_row_parts_mark_the_staff_unit_owner(self) -> None:
        for owner, what, unit, expected in (("panes", "tests", "panes", "panes: tests"),
                                            ("panes", "—", "panes", "panes"),
                                            ("caller", "tests", "panes", "caller: tests"),
                                            ("—", "tests", "—", "unregistered session: tests"),
                                            ("—", "—", "—", "unregistered session")):
            with self.subTest(owner=owner, what=what):
                parts = staff_names.row_parts(owner, what, unit)
                self.assertEqual(staff_names.parts_text(parts), expected)
                self.assertEqual([part["text"] for part in parts if part["kind"] == "staff"],
                                 ["panes"] if owner == unit == "panes" else [])

    def test_mac_work_uses_the_caller_after_an_unknown_owner(self) -> None:
        build = queue_view.MacBuild(90082, "/private/hana", 0, "cargo nextest run", "hana")
        identity = unit_labels.UnitLabels("mac caller", "unregistered session")
        row = memory_feed.mac_work_row(build, queue_view.MacBuildReading(1, (build,)), identity,
                                      names=read_step_names())
        self.assertEqual((row.get("caller"), row.get("owner_text")), ("mac caller", "mac caller"))
        self.assertEqual(row["name"], "mac caller: nextest")

    def test_step_cpu_share_is_the_change_since_the_last_read_over_the_whole_machine(self) -> None:
        """List 1024: a step has no share at its first read; a step that left loses its sample."""
        cpu = memory_feed.StepCpuReadings(cpu_count=4)
        self.assertEqual(cpu.update({"a": 10.0, "b": 5.0}, 100.0), {})
        self.assertEqual(cpu.update({"a": 30.0, "c": 1.0}, 110.0), {"a": 50.0})
        self.assertEqual(cpu.update({"a": 30.0, "b": 9.0}, 120.0), {"a": 0.0})
        self.assertEqual(cpu.update({"a": 40.0}, 120.0), {})

    def test_a_running_local_step_shows_its_share_of_the_machine_since_the_last_read(self) -> None:
        """List 1024: the CPU column of a natedev step is its CPU seconds since the last read over all CPUs."""
        reading = reservation_reading()
        cpu = memory_feed.StepCpuReadings(cpu_count=4)
        pages: list[memory_feed.MemoryPage] = []
        for at, seconds in ((100.0, 10.0), (110.0, 30.0)):
            with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                  mock.patch.object(memory_feed, "local_cpu_records", return_value=self.root),
                  mock.patch.object(memory_feed, "step_cpu_use", return_value={"seconds": seconds}),
                  mock.patch.object(time, "monotonic", return_value=at)):
                pages.append(memory_feed.reading(step_cpu=cpu))
        first, second = ([row for row in page["walk"] if "cpu" in row] for page in pages)
        self.assertTrue(second)
        self.assertEqual([row.get("cpu_share") for row in first], [None] * len(first))
        self.assertEqual([row.get("cpu_share") for row in second], [{"now": 50.0}] * len(second))

    def test_a_mac_row_shows_cpu_only_from_an_exact_reading(self) -> None:
        """List 661: no CPU line until the Mac reading counts the sccache compiles of the build."""
        build = queue_view.mac_build_from_record(queue_view.mac_build_record(
            queue_view.MacBuild(90082, "/private/hana", 0, "cargo nextest run", "hana")))
        older = queue_view.mac_build_record(build)
        del older["cpu_seconds"]
        self.assertEqual(queue_view.mac_build_from_record(older), build)
        for cpu, expected in ((queue_view.MacCpuUnavailable(), None), (1412.4, {"seconds": 1412.4})):
            with self.subTest(cpu=cpu):
                shown = replace(build, cpu_seconds=cpu)
                self.assertEqual(queue_view.mac_build_from_record(queue_view.mac_build_record(shown)), shown)
                row = memory_feed.mac_work_row(shown, queue_view.MacBuildReading(1, (shown,)),
                                              unit_labels.UnitLabels("mac caller", "unregistered session"),
                                              names=read_step_names())
                self.assertEqual(row.get("cpu"), expected)

    def test_native_mac_row_shows_a_cpu_share_for_its_run(self) -> None:
        build = queue_view.MacBuild(90082, "/private/hana", 10, "cargo nextest run", "hana")
        share = BoxCpu(80.0, 50.0)
        for runs, expected in (
            ((mac_cpu.MacRunCpu(build.pid, build.started_at, share, 2),), {"now": 80.0, "average": 50.0}),
            ((mac_cpu.MacRunCpu(build.pid, build.started_at - 1, share, 2),), None),
            ((), None),
        ):
            with self.subTest(runs=runs):
                reading = queue_view.MacBuildReading(20, (build,), cpu=mac_cpu.MacCpuReading(runs=runs))
                row = memory_feed.mac_work_row(build, reading, unit_labels.UnitLabels("mac caller"),
                                               names=read_step_names())
                self.assertEqual(row.get("cpu_share"), expected)

    def test_a_running_step_cpu_adds_the_sccache_compiles_of_its_scope(self) -> None:
        """List 661: the scope cpu.stat plus the compiles that the sccache server ran for the scope."""
        self.assertIsNone(memory_feed.local_cpu_records())
        _ = (self.root / ".cargo").mkdir()
        _ = (self.root / ".cargo/config.toml").write_text(f'[build]\nrustc-wrapper = "{rustc_cpu.WRAPPER}"\n')
        records = memory_feed.local_cpu_records()
        self.assertEqual(records, self.root / rustc_cpu.RECORDS_FOLDER)
        assert records is not None
        scope = self.root / "cpu-fixture/run-p8102-i7.scope"
        scope.mkdir(parents=True)
        step = reservation_reading().view.running[0]
        memory = step.measured
        assert isinstance(memory, admission_records.MeasuredMemory)
        self.assertIsNone(memory_feed.step_cpu_use(step, records))
        step = replace(step, measured=replace(memory, anonymous_source=admission_records.ScopeSource(scope, frozenset())))
        self.assertIsNone(memory_feed.step_cpu_use(step, records))
        _ = (scope / "cpu.stat").write_text("usage_usec 151500000\n")
        self.assertEqual(memory_feed.step_cpu_use(step, records), {"seconds": 151.5})
        rustc_cpu.add_record(records, rustc_cpu.scope_record_name(scope), 20.25, time.time())
        rustc_cpu.add_record(records, rustc_cpu.cargo_record_name(8102), 99.0, time.time())
        self.assertEqual(memory_feed.step_cpu_use(step, records), {"seconds": 171.75})

    def test_mac_work_uses_the_observed_terminal_or_script_name(self) -> None:
        record = queue_view.mac_build_record(queue_view.MacBuild(90082, "/private/hana", 0, "cargo nextest run", "hana"))
        for source, expected in (
            ({"terminal": True}, "terminal"),
            ({"script_source": {"program": "/usr/local/bin/nightly", "parent_pid": 90081,
                                "parent_command": "/bin/zsh nightly.sh"}}, "script · nightly"),
        ):
            with self.subTest(expected=expected):
                build = queue_view.mac_build_from_record({**record, **source})
                identity = unit_labels.UnitLabels("")
                row = memory_feed.mac_work_row(build, queue_view.MacBuildReading(1, (build,)), identity,
                                              names=read_step_names())
                self.assertEqual(row["row_owner"], expected)
                self.assertEqual(row["row_step"], "nextest")
                self.assertEqual(row.get("owner_text"), expected)

    def test_a_placed_mac_run_shows_the_source_checkout_and_what(self) -> None:
        build = queue_view.MacBuild(90082, "/private/hana", 0, "cargo nextest run", "hana",
            gate_label=queue_view.MacGateLabel.PLACEMENT, gate_placement="episode/attempt")
        for unit, name in (("cargo-liner", ""), ("", "cargo-liner")):
            with self.subTest(unit=unit, name=name):
                placed = admission_records.RunningStep("", name, "run", "/private/hana", 0,
                    admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
                    pid=admission_records.PidNotRecorded(), unit=unit, mac_placement="episode/attempt",
                    what="run 6 installs")
                row = memory_feed.mac_work_row(build, queue_view.MacBuildReading(1, (build,)),
                                              unit_labels.UnitLabels(""), names=read_step_names(),
                                              placed_step=placed)
                self.assertEqual(row["name"], "hana: run 6 installs")

    def handler_mac_page(self, *, recorded_unit: str = "handler", caller_kind: str = "worker",
                         caller_production: str = "cargo-liner", fixed_kind: str = "showrunner",
                         fixed_production: str = "", fixed_unit: str = "handler",
                         caller_unit: str = "handler", what: str = "Phase 56c pass 2 stage CPU",
                         stored_caller: str = "impl2") -> memory_feed.MemoryPage:
        reading = captured_reading()
        now = reading.explanation.now
        session = staff.StaffId(fixture_runtime_id("impl2-session"))
        checkout = self.root / "checkout"
        rows: list[staff.StaffRow] = []
        other = fixed_production or ("cargo-liner" if caller_production == "builds" else "builds")
        for production in (caller_production, other):
            is_caller = production == caller_production
            runner_id = session if not is_caller and fixed_kind == "showrunner" else staff.StaffId(
                fixture_runtime_id(production))
            runner_session = session if is_caller and caller_kind == "showrunner" else staff.StaffId(
                fixture_runtime_id(production + " runner session"))
            runner = staff.StaffRow(runner_id, "showrunner", production, staff.StaffRoot(),
                                    current_session=runner_session)
            unit_name = caller_unit if is_caller else fixed_unit
            unit = staff.StaffRow(staff.StaffId(fixture_runtime_id(production + "/" + unit_name)), "unit", unit_name,
                                  staff.ReportsTo(runner.id),
                                  current_session=staff.StaffId(fixture_runtime_id(production + " unit session")),
                                  unit_type=staff.UnitDetails("direct"))
            rows.extend((runner, unit))
            if is_caller and caller_kind == "worker":
                rows.append(staff.StaffRow(staff.StaffId(fixture_runtime_id("impl2")), "worker", "impl2",
                                           staff.ReportsTo(unit.id), current_session=session))
            elif not is_caller and fixed_kind == "worker":
                rows.append(staff.StaffRow(session, "worker", "mirror", staff.ReportsTo(unit.id),
                                           current_session=staff.StaffId(fixture_runtime_id("mirror session"))))
        build = queue_view.MacBuild(61670, "/Users/nate/.local/state/mac-test/scratch/cargo-liner", now - 45,
            "cargo nextest run --jobs=6", "cargo-liner", queue_view.MacBuilding(), 300 * 1024**2,
            gate_label=queue_view.MacGateLabel.PLACEMENT, gate_placement="episode/attempt")
        recorded = admission_records.RunningStep(session, stored_caller, "nextest", str(checkout), 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=admission_records.PidNotRecorded(), unit=recorded_unit, mac_placement=build.gate_placement,
            what=what)
        published = fixture_published_view(replace(reading, view=replace(reading.view, running=(recorded,))))
        mac_path = self.root / "handler-mac-builds.json"
        _ = mac_path.write_text(json.dumps({"read_at": now, "home": "/Users/nate",
            "builds": [queue_view.mac_build_record(build)]}))
        members = staff.StaffSnapshot.decode(staff.StaffSnapshot(tuple(rows)).encode())
        with (staff.supplied_snapshot(members),
              mock.patch.object(queue_view, "mac_reading_path", return_value=mac_path),
              mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=published)):
            return memory_feed.reading()

    def test_handler_tooltip_uses_the_placed_caller(self) -> None:
        cases = (
            ("matched caller", "handler", "worker", "cargo-liner", "showrunner", "", "builds", "handler"),
            ("different unit", "other", "worker", "cargo-liner", "showrunner", "", "builds", ""),
            ("departed caller", "handler", "absent", "cargo-liner", "showrunner", "infra", "infra", ""),
            ("unitless caller", "handler", "showrunner", "builds", "", "", "builds", ""),
            ("missing unit marker", "—", "showrunner", "cargo-liner", "showrunner", "", "builds", ""),
            ("empty unit", "", "showrunner", "cargo-liner", "showrunner", "", "builds", ""),
        )
        for case, recorded_unit, caller_kind, production, fixed_kind, fixed_production, owner, tooltip_unit in cases:
            with self.subTest(case=case):
                page = self.handler_mac_page(recorded_unit=recorded_unit, caller_kind=caller_kind,
                    caller_production=production, fixed_kind=fixed_kind, fixed_production=fixed_production)
                row, = (item for item in page["walk"] if item.get("kind") == "mac-build")
                self.assertEqual((row.get("row_owner"), row.get("showrunner"), row["unit"]), (owner, owner, "—"))
                self.assertEqual(row.get("repository"), "cargo-liner")
                title = "Phase 56c pass 2 stage CPU"
                self.assertEqual(row["title"], {"unit": "", "step": f"{owner}: {title}"})
                payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                tips, _ = self.render_assignment_table(payload)
                hover = "\n".join(tips["walk"][page["walk"].index(row)])
                self.assertIn(f"Showrunner  {'cargo-liner' if tooltip_unit else owner}", hover)
                if tooltip_unit:
                    self.assertEqual(row.get("tooltip_owner_override"), {"unit": "handler", "showrunner": "cargo-liner"})
                else:
                    self.assertNotIn("tooltip_owner_override", row)

    def test_handler_tooltip_uses_the_callers_production_when_unit_names_match(self) -> None:
        row, = [row for row in self.handler_mac_page(caller_production="builds", fixed_kind="worker")["walk"]
                if row.get("kind") == "mac-build"]
        self.assertEqual(row["title"]["unit"], "handler")
        self.assertEqual(row.get("tooltip_owner_override"), {"unit": "handler", "showrunner": "builds"})
        self.assertEqual(row["name"], "handler: Phase 56c pass 2 stage CPU")
        self.assertEqual((row.get("row_owner"), row.get("showrunner"), row.get("worker")),
                         ("handler", "cargo-liner", "mirror"))

    def test_ci_runner_records_name_the_owner_in_running_and_waiting(self) -> None:
        _ = (self.root / "build_admission.conf").write_text("ci_label=Fixture CI · {runner} · {job}\n")
        base = with_wait_reason(reservation_reading(), admission_records.ReadyForAdmission())
        memory = admission_records.UnownedSliceMemory(admission_records.GIB // 8,
            cgroup=str(self.root / "ci"), owner="hana-ci.slice", pid=701, job_state=IdleService())
        service = admission_records.RunningStep("", "hana-ci.slice", "service", "/ci", 0, memory, pid=701)
        (self.root / "ci" / "github-runner-hana-linux-1.service").mkdir(parents=True)
        (self.root / "ci" / "github-runner-hana-linux-2.service").mkdir()
        inputs = base.explanation.decided_from
        original = inputs.running[0]
        for runner in ("hana-linux-1", "hana-linux-2"):
            with self.subTest(runner=runner):
                label = f"Fixture CI · {runner} · compile"
                running = replace(original, unit=runner, session_id="", session_name=label)
                reading = gate.queue_read_from(replace(inputs, running=(running, service)), admission_policy_fixture())
                waiting = replace(base.view.waiting[0], unit=runner, session_id="", session_name=label)
                reading = replace(reading, view=replace(reading.view, waiting=(waiting,)))
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
                    page = memory_feed.reading()
                run = next(row for row in page["walk"] if row.get("queued"))
                self.assertEqual(run.get("showrunner"), "Fixture")
                self.assertEqual(run.get("owner_text"), "Fixture")
                self.assertEqual(run["title"]["step"], label)
                self.assertEqual(run.get("ci_label"), label)
                self.assertEqual(run["name"], "hana CI: nextest")
                self.assertEqual(page["waiters"][0]["showrunner"], "Fixture")
                self.assertEqual(page["waiters"][0].get("owner_text"), "Fixture")
                self.assertEqual(page["waiters"][0]["title"]["step"], label)
                self.assertEqual(page["waiters"][0].get("ci_label"), label)
                self.assertEqual(run["unit"], "")
                self.assertEqual(len(page["walk"]), 1)
                for row in (run, page["waiters"][0]):
                    self.assertFalse(row.get("mac_text"))
                self.assertFalse(run.get("runs_on"))
                host = FIXTURE_MACHINE
                self.assertEqual(run.get("machine"), host)
                self.assertEqual(page["waiters"][0].get("targets"), [host])
                self.assertEqual(page["waiters"][0].get("runs_on"), host)
        impostor = replace(base.view.waiting[0], unit="other", session_name="hana-linux-1")
        self.assertNotEqual(memory_feed.feed_step_labels(impostor, {}, frozenset({"hana-linux-1"})).owner_text, "hana CI")

    def test_mac_unit_requires_a_claim_and_uses_its_staff_record(self) -> None:
        from scripts.mac_test import claim_state, floor_claims

        build = queue_view.MacBuild(100, "/Users/nate/rust/hana", 200_000,
            repository="hana", recorded_unit="verify", session="owner")
        record: claim_state.ProcessBoundClaim = {"claim_id": "claim", "episode": "episode", "attempt": "attempt",
            "submitting_session": "owner", "pid": 100, "proc_start": "start", "what": "test",
            "worktree": "/Users/nate/rust/hana", "since": "2026-11-12T18:00:00+00:00"}
        claim = claim_state.HeldClaim(claim_state.RepositoryScope("hana"), self.root / "claim.json", record)
        lease = floor_claims.HeldMirror(floor_claims.MirrorIdentity("mac", build.folder), "owner")
        identity = unit_labels.UnitLabels("worker", "hana", "trunk")
        for claims, leases in (((claim,), ()), ((), (lease,)), ((), ())):
            with (mock.patch.object(remote_copy_records, "held_remote_mirrors", return_value=leases),
                  mock.patch.object(unit_labels, "unit_labels_for", return_value={"owner": identity})):
                result = memory_feed.mac_build_units((build,), claims)
            self.assertEqual(result.get(100, unit_labels.UnitLabels("")).unit, "trunk" if claims else "—")

    def test_mac_remote_claim_matches_its_session_and_repository(self) -> None:
        from scripts.mac_test import claim_state

        build = queue_view.MacBuild(100, "/Users/nate/.local/state/mac-test/mirror/hana", 200_000,
            repository="hana", recorded_unit="verify", session="claim-session")
        record: claim_state.RemoteJobClaim = {"claim_id": "claim", "episode": "episode", "attempt": "attempt",
            "submitting_session": "claim-session", "pid": 900, "proc_start": "start", "what": "nextest hana",
            "worktree": "/home/nate/source", "since": "2026-11-12T18:00:00+00:00", "remote_host": "mac", "repo_name": "hana"}
        claim = claim_state.HeldClaim(claim_state.RepositoryScope("hana"), self.root / "claim.json", record)
        identity = unit_labels.UnitLabels("worker", "hana", "trunk")
        with (mock.patch.object(claim_state, "read_claims", side_effect=AssertionError("claims come from the page reading")),
              mock.patch.object(remote_copy_records, "held_remote_mirrors", return_value=()),
              mock.patch.object(unit_labels, "unit_labels_for", return_value={"claim-session": identity})):
            self.assertEqual(memory_feed.mac_build_units((build,), (claim,))[100], identity)
            self.assertEqual(memory_feed.mac_build_units((replace(build, repository="cargo-liner"),), (claim,)), {})
            self.assertEqual(memory_feed.mac_build_units((replace(build, session="unclaimed"),), (claim,)), {})

    def test_old_native_mac_readings_hide_their_process_rows(self) -> None:
        _ = write_config_fixture(self.configuration, "mac_activity_refresh_seconds=30\n")
        baseline = reservation_reading()
        now = baseline.explanation.now
        build = queue_view.MacBuild(710001, "/Users/nate/mac-clone", now - 120)
        for read_at, error, status in (
            (now - 90, "", "Mac reading is old · age 2m"),
            (now - 30, "Mac unreachable", "Mac reading is old · age 30s"),
            (0, "Mac reading missing", "Mac not read yet"),
        ):
            with self.subTest(read_at=read_at, error=error):
                native = queue_view.MacBuildReading(read_at, (build,), error)
                with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(baseline)),
                      mock.patch.object(queue_view, "read_mac_builds", return_value=native)):
                    page = memory_feed.reading()
                self.assertFalse(any(row["pid"] == 710001 for row in page["walk"]))
                payload = memory_feed.page_json(page)
                self.assertIn(json.dumps(status), payload)
                if error:
                    self.assertNotIn(error, payload)
                self.assertEqual(sum(row.get("kind") == "mac-unavailable" for row in page["walk"]), 1)

    def mac_clone_units(self, build: queue_view.MacBuild, *, host: str = "mac", count: int = 1,
                        mirror: bool = False) -> dict[int, unit_labels.UnitLabels]:
        """Resolve a manual clone against private claims and mirror records."""
        from scripts.mac_test import claim_state, floor_claims

        claims: list[claim_state.HeldClaim] = []
        labels: dict[str, unit_labels.UnitLabels] = {}
        for index in range(count):
            session = f"claim-session-{index}"
            record: claim_state.RemoteJobClaim = {"claim_id": f"claim-{index}", "episode": "episode",
                "attempt": "attempt", "submitting_session": session, "pid": 900 + index,
                "proc_start": "start", "what": "hana build", "worktree": "/home/nate/source",
                "since": "2026-11-12T18:00:00+00:00", "remote_host": host, "repo_name": "hana"}
            claims.append(claim_state.HeldClaim(claim_state.RepositoryScope("hana"),
                self.root / f"claim-{index}.json", record))
            labels[session] = unit_labels.UnitLabels("worker", "hana", "research" if index == 0 else "builds")
        leases = ((floor_claims.HeldMirror(floor_claims.MirrorIdentity(host, build.folder),
                   "claim-session-0"),) if mirror else ())
        with (mock.patch.object(remote_copy_records, "held_remote_mirrors", return_value=leases),
              mock.patch.object(unit_labels, "unit_labels_for", return_value=labels)):
            return dict(memory_feed.mac_build_units((build,), tuple(claims)))

    def test_mac_claims_require_unambiguous_checkout_or_session_evidence(self) -> None:
        build = queue_view.MacBuild(68214, "/Users/nate/rust/hana_handmade", 200_000,
            "cargo build -p hana", "hana", origin=queue_view.MacBuildOrigin.NON_CI)
        matching_checkout = replace(build, folder="/home/nate/source")
        cases = (
            ("manual clone", build, "mac", 1, "—"),
            ("SSH user", matching_checkout, "natemccoy@mac", 1, "research"),
            ("matching checkout", matching_checkout, "mac", 1, "research"),
            ("other host", matching_checkout, "other", 1, "—"),
            ("CI", replace(build, origin=queue_view.MacBuildOrigin.CI), "mac", 1, "—"),
            ("old cache", replace(build, origin=queue_view.MacBuildOrigin.UNKNOWN), "mac", 1, "—"),
            ("duplicate claims with different owners", matching_checkout, "mac", 2, "—"),
            ("no claim", build, "mac", 0, "—"),
            ("other session", replace(build, session="another"), "mac", 1, "—"),
            ("other session in worktree", replace(matching_checkout, session="another"), "mac", 1, "—"),
            ("other repository", replace(build, repository="cargo-liner"), "mac", 1, "—"),
        )
        for name, row, host, count, expected in cases:
            with self.subTest(name=name):
                result = self.mac_clone_units(row, host=host, count=count)
                self.assertEqual(result.get(row.pid, unit_labels.UnitLabels("")).unit, expected)

    def test_mac_mirror_match_keeps_its_unit_with_an_unknown_origin(self) -> None:
        build = queue_view.MacBuild(100, "/Users/nate/mirror/hana", 200_000, repository="hana")
        self.assertEqual(self.mac_clone_units(build, host="natemccoy@mac", mirror=True)[100].unit, "research")

    def test_configuration_reads_all_keys_from_the_feed_config(self) -> None:
        with mock.patch.object(conf, "read", wraps=conf.read) as read:
            configuration = memory_feed.read_configuration()
        self.assertIn(mock.call("memory_feed"), read.call_args_list)
        self.assertEqual(configuration, memory_feed.FeedConfiguration(self.output, 0.125, 7, 6, 300, configuration.colors, 6, 10,
                                                                   Path("/run/current-system/sw/bin/stevie")))

    def test_configuration_expands_the_output_folder(self) -> None:
        original = self.configuration.read_text()
        _ = self.configuration.write_text(original.replace(f"output_folder={self.output}", "output_folder=~/page"))
        self.assertEqual(memory_feed.read_configuration().output_folder, Path.home() / "page")
        _ = self.configuration.write_text(original.replace(f"output_folder={self.output}", "output_folder=$FEED_TEST_ROOT/page"))
        with mock.patch.dict(os.environ, {"FEED_TEST_ROOT": str(self.root)}):
            self.assertEqual(memory_feed.read_configuration().output_folder, self.output)

    def test_a_missing_key_fails_with_its_name(self) -> None:
        original = self.configuration.read_text()
        for key in ("output_folder", "interval_seconds", "history_days", "swap_rows", "report_refresh_seconds"):
            remaining = "\n".join(line for line in original.splitlines()
                                  if not line.startswith(key + "="))
            with self.subTest(key=key):
                _ = self.configuration.write_text(remaining)
                with conf.diagnostics(report=False), self.assertRaisesRegex(conf.Unusable, key):
                    _ = memory_feed.read_configuration(conf.read(self.configuration))

    def test_link_prints_the_configured_folder_with_the_review_host_and_port(self) -> None:
        root = self.root / "review-links"
        folder = root / "fixture folder"
        _ = self.configuration.write_text(f"output_folder={folder}\n")
        _ = (self.root / "review_links.conf").write_text(
            "# whole: 1..65535\nserver_port=9432\n# range: 0..60\npage_typing_quiet_seconds=2\n")
        folder.mkdir(parents=True)
        page = folder / "memory_live.html"
        _ = page.write_text("published page")
        output = io.StringIO()
        with (mock.patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(root), "REVIEW_LINKS_HOST": "fixture.example."}),
              mock.patch.object(memory_feed, "publish_page", side_effect=AssertionError("The link must not publish the page")),
              redirect_stdout(output)):
            self.assertEqual(memory_feed.page_url(), "http://fixture.example:9432/fixture%20folder/memory_live.html")
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(memory_feed.main(["link"]), 0)
        self.assertEqual(output.getvalue(), "http://fixture.example:9432/fixture%20folder/memory_live.html\n")
        self.assertEqual(page.read_text(), "published page")
        self.assertEqual(list(folder.iterdir()), [page])

    def test_a_missing_page_raises_an_allowed_error_and_publishes_nothing(self) -> None:
        root = self.root / "review-links"
        folder = root / "fixture"
        _ = self.configuration.write_text(f"output_folder={folder}\n")
        _ = (self.root / "review_links.conf").write_text(
            "# whole: 1..65535\nserver_port=9432\n# range: 0..60\npage_typing_quiet_seconds=2\n")
        output = io.StringIO()
        with (mock.patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(root), "REVIEW_LINKS_HOST": "fixture.example"}),
              mock.patch.object(memory_feed, "publish_page", side_effect=AssertionError("The link must not publish the page")),
              redirect_stdout(output)):
            with self.assertRaises(review_link.SNAPSHOT_ERRORS) as raised:
                _ = memory_feed.page_url()
            self.assertIsInstance(raised.exception, FileNotFoundError)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(memory_feed.page_link(), 1)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertTrue(output.getvalue().startswith("Build page link: "))
        self.assertIn("Builds page is not available", output.getvalue())
        self.assertFalse(root.exists())

    def test_link_refuses_a_folder_outside_the_review_root_with_one_plain_line(self) -> None:
        root = self.root / "review-links"
        output = io.StringIO()
        with (mock.patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(root), "REVIEW_LINKS_HOST": "fixture.example"}),
              redirect_stdout(output)):
            with self.assertRaises(review_link.SNAPSHOT_ERRORS):
                _ = memory_feed.page_url()
            self.assertEqual(memory_feed.main(["link"]), 1)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertTrue(output.getvalue().startswith("Build page link: "))
        self.assertFalse(self.output.exists())

    def test_page_url_keeps_snapshot_errors_for_the_console_caller(self) -> None:
        with (mock.patch.object(review_link, "review_root", return_value=self.root),
              mock.patch.object(review_link, "snapshot_url", side_effect=OSError("page unavailable"))):
            with self.assertRaisesRegex(OSError, "page unavailable"):
                _ = memory_feed.page_url()

    def test_served_page_allows_same_origin_framing(self) -> None:
        # Read the feed configuration first: the server fixture then points CONF_DIR at its own folder.
        configuration = memory_feed.read_configuration()
        server_fixture = test_serve.ReviewLinksServerTests()
        self.addCleanup(server_fixture.doCleanups)
        server_fixture.setUp()
        memory_feed.publish_page(replace(configuration, output_folder=server_fixture.root))
        connection = HTTPConnection("127.0.0.1", server_fixture.port, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.addCleanup(connection.close)
        connection.request("GET", "/memory_live.html")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertNotIn(response.getheader("X-Frame-Options", "").upper(), ("DENY",))
        self.assertNotIn("frame-ancestors 'none'", response.getheader("Content-Security-Policy", "").lower())
        self.assertEqual(response.read(), page_frame.complete_detail(self.expected_page().encode()))

    def test_start_publishes_the_page_before_the_first_queue_reading(self) -> None:
        def view(_folder: Path) -> queue_snapshot.PublishedView:
            self.assertEqual((self.output / "memory_live.html").read_text(), self.expected_page())
            return fixture_published_view(captured_reading())

        with mock.patch.object(queue_snapshot, "read_view_snapshot", side_effect=view) as read:
            self.assertEqual(memory_feed.main(["--once"]), 0)
        read.assert_called_once_with(self.root / "buildlog" / "admission")
        page = cast(dict[str, object], json.loads((self.output / "memory.json").read_text()))
        self.assertIs(page["ok"], True)
        self.assertEqual(page["read_at"], 200_000)
        self.assertEqual(page["total"], 60)
        self.assertEqual(page["available"], 30)
        self.assertEqual(page["walk"], [])
        self.assertEqual(page["limits"], {"some": 25, "full": 5})
        self.assertEqual(set(path.name for path in self.output.iterdir()), {"memory_live.html", "memory.json", memory_feed.REPORT_NAME})
        for name in ("memory_live.html", "memory.json", memory_feed.REPORT_NAME):
            with self.subTest(name=name):
                self.assertEqual((self.output / name).stat().st_mode & 0o777, 0o644)

    def test_a_one_time_run_reads_the_mac_but_sends_no_alert(self) -> None:
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(captured_reading())),
              mock.patch.object(memory_feed, "notify_unplaced_mac_runs") as notify):
            self.assertEqual(memory_feed.main(["--once"]), 0)
            notify.assert_not_called()
            with (mock.patch.object(time, "sleep", side_effect=FeedStopped),
                  self.assertRaises(FeedStopped)):
                _ = memory_feed.main([])
        notify.assert_called_once()

    def test_restart_replaces_the_served_page_with_configured_timing(self) -> None:
        self.output.mkdir()
        executable = node_executable()
        for seconds, stale in ((0.125, 15), (60.0, 300)):
            with self.subTest(seconds=seconds):
                self.configure(seconds=seconds)
                self.configure_console(stale)
                _ = (self.output / "memory_live.html").write_text("previous page")
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(captured_reading())):
                    self.assertEqual(memory_feed.main(["--once"]), 0)
                page = (self.output / "memory_live.html").read_text()
                self.assertEqual(page, self.expected_page(seconds))
                constants = page[page.index("const SECONDS ="):page.index("const $ =")]
                result = subprocess.run(
                    [executable, "-e", constants + "\nprocess.stdout.write(String(SECONDS));"],
                    text=True, capture_output=True, check=False, timeout=test_hang_guard.TEST_HANG_GUARD_SECS,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(float(result.stdout), seconds)
                self.assertIn(f'&quot;ageLimit&quot;: {float(stale)}', page)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_page_status_uses_the_real_builds_loader_with_configured_timing(self) -> None:
        self.output.mkdir()
        for seconds, stale in ((0.125, 15), (60.0, 300)):
            with self.subTest(seconds=seconds):
                self.configure(seconds=seconds)
                self.configure_console(stale)
                _ = (self.output / "memory_live.html").write_text("previous page")
                with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(captured_reading())):
                    _ = memory_feed.main(["--once"])
                page = (self.output / "memory_live.html").read_text()
                payload = cast(dict[str, object], json.loads((self.output / "memory.json").read_text()))
                # The shared browser test sets the data time for each response.
                del payload["fresh_until"]
                assert_status_states(self, page, seconds, payload)

    def test_page_proof_removes_chrome_files_after_exit_and_a_killed_child(self) -> None:
        executable = node_executable()
        chrome = self.root / "chrome"
        report = self.root / "chrome-report.json"
        _ = chrome.write_text(f"#!{sys.executable}\n" + textwrap.dedent(r"""
            import base64, hashlib, json, os, signal, socket, sys, tempfile
            from pathlib import Path
            profile = next(argument.split('=', 1)[1] for argument in sys.argv if argument.startswith('--user-data-dir='))
            allocated = tempfile.mkdtemp(prefix='url_fetcher_')
            record = {'profile': profile, 'temporary': os.environ['TMPDIR'], 'allocated': allocated}
            report = Path(os.environ['CHROME_REPORT'])
            report.write_text(json.dumps(record))
            if os.environ['CHROME_END'] in ('request', 'hold'):
                with socket.socket() as server:
                    server.bind(('127.0.0.1', 0))
                    server.listen(1)
                    print(f'DevTools listening on ws://127.0.0.1:{server.getsockname()[1]}/debugger', file=sys.stderr, flush=True)
                    with server.accept()[0] as connection:
                        stream = connection.makefile('rb')
                        headers = {}
                        while line := stream.readline().strip():
                            if b':' in line:
                                key, value = line.split(b':', 1)
                                headers[key.lower()] = value.strip()
                        key = headers[b'sec-websocket-key'] + b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
                        accept = base64.b64encode(hashlib.sha1(key).digest())
                        connection.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ' + accept + b'\r\n\r\n')
                        frame = stream.read(2)
                        size = frame[1] & 127
                        if size == 126:
                            size = int.from_bytes(stream.read(2), 'big')
                        mask = stream.read(4)
                        payload = bytes(value ^ mask[index % 4] for index, value in enumerate(stream.read(size)))
                        record['request'] = json.loads(payload)['method']
                        report.write_text(json.dumps(record))
                        if os.environ['CHROME_END'] == 'hold':
                            # Chrome holds its answer; the stop comes as the hang guard sends it.
                            os.kill(os.getppid(), signal.SIGTERM)
                            stream.read()
                        os.kill(os.getpid(), signal.SIGKILL)
            if os.environ['CHROME_END'] == 'kill':
                os.kill(os.getpid(), signal.SIGKILL)
            sys.exit(1)
        """))
        chrome.chmod(0o755)
        proof = self.root / "proof"
        for ending, options in (("exit", ()), ("kill", ("--kill-control",)), ("request", ()), ("hold", ())):
            with self.subTest(ending=ending), tempfile.TemporaryDirectory(dir=self.root) as directory:
                caller = Path(directory)
                environment = {**os.environ, "TMPDIR": str(caller), "PYTHON": sys.executable,
                    "PAGE_PROOF_FIXTURE": str(page_proof_fixture()),
                    "CHROME": str(chrome), "CHROME_REPORT": str(report), "CHROME_END": ending}
                result = run_process_group([executable, str(Path(memory_feed.__file__).with_name("memory_page_proof.mjs")),
                    str(proof), *options], env=environment, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                self.assertNotEqual(result.returncode, 0)
                if ending == 'request':
                    self.assertRegex(result.stderr, "Chrome (closed during a debugger request|debugger connection closed)")
                elif ending == 'hold':
                    self.assertIn("page proof stopped: debugger open\nopen DevTools requests: Target.createTarget (",
                                  result.stderr)
                    # No proof tab is attached, so the stop names the stub's moves and reads no page state.
                    self.assertIn("\nqueue move posts to the stub: 0, last none\n", result.stderr)
                    self.assertNotIn("page state", result.stderr)
                else:
                    self.assertIn("Chrome closed before its debugger started", result.stderr)
                record = cast(dict[str, str], json.loads(report.read_text()))
                if ending in ('request', 'hold'):
                    self.assertEqual(record['request'], 'Target.createTarget')
                profile, temporary, allocated = (Path(record[key]) for key in ("profile", "temporary", "allocated"))
                with mock.patch.dict(os.environ, {"TMPDIR": str(caller)}):
                    system_root = Path(conf.read_or_repository("build_folders").text("roots.system")).expanduser()
                self.assertEqual(profile.parent, system_root)
                self.assertFalse(profile.is_relative_to(caller))
                self.assertTrue(temporary.is_relative_to(profile))
                self.assertTrue(allocated.is_relative_to(temporary))
                self.assertFalse(profile.exists())
                self.assertEqual(list(caller.iterdir()), [])

    @unittest.skipUnless(sys.platform == "linux", "the parent death signal is Linux only")
    def test_a_stopped_test_process_ends_its_shared_chrome_and_keeps_its_profile_in_its_temporary_folder(self) -> None:
        # The holder outlives SIGTERM, so a group SIGTERM shows whether Chrome is in its group.
        holder_source = textwrap.dedent("""
            import signal, sys, unittest
            from scripts.build_queue.test_memory_feed import shared_chrome_debugger
            class Holder(unittest.TestCase):
                pass
            address = shared_chrome_debugger(Holder)
            signal.signal(signal.SIGTERM, lambda *_: None)
            print(address, flush=True)
            sys.stdin.read()
            """)
        for stop in ("group SIGTERM", "test process SIGKILL"):
            with self.subTest(stop=stop):
                run = self.root / stop.replace(" ", "-")
                run.mkdir()
                holder = subprocess.Popen([sys.executable, "-c", holder_source], cwd=Path(__file__).resolve().parents[2],
                                          env={**os.environ, "TMPDIR": str(run)}, stdin=subprocess.PIPE,
                                          stdout=subprocess.PIPE, text=True, start_new_session=True)
                self.addCleanup(stop_process_group, holder)
                assert holder.stdout is not None
                address = cast(str, holder.stdout.readline())
                found = re.search(r"ws://127\.0\.0\.1:(\d+)/", address)
                assert found is not None, address
                port = int(found[1])
                self.assertTrue(debugger_answers(port))
                if stop == "group SIGTERM":
                    send_process_group(holder.pid, signal.SIGTERM)
                else:
                    holder.kill()
                deadline = time.monotonic() + test_hang_guard.TEST_HANG_GUARD_SECS
                while debugger_answers(port) and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.assertFalse(debugger_answers(port))
                if stop == "group SIGTERM":
                    self.assertIsNone(holder.poll())
                self.assertTrue(any(folder.name.startswith("builds-page-chrome-") for folder in run.iterdir()))

    def test_live_aws_cost_proof_starts_chrome_without_python_fixture_setup(self) -> None:
        executable = shutil.which("node") or str(next(Path("/nix/store").glob("*nodejs*/bin/node")))
        source = self.root / "live"
        source.mkdir()
        _ = (source / "memory_live.html").write_text("<html></html>")
        _ = (source / "memory.json").write_text("{}")
        _ = (source / "report.json").write_text("{}")
        python = self.root / "unexpected-python"
        _ = python.write_text('#!/bin/sh\ntouch "$PYTHON_REPORT"\nexit 1\n')
        python.chmod(0o755)
        chrome = self.root / "chrome"
        _ = chrome.write_text('#!/bin/sh\ntouch "$CHROME_REPORT"\nexit 1\n')
        chrome.chmod(0o755)
        python_report = self.root / "python-started"
        chrome_report = self.root / "chrome-started"
        environment = {**os.environ, "PYTHON": str(python), "PYTHON_REPORT": str(python_report),
                       "CHROME": str(chrome), "CHROME_REPORT": str(chrome_report)}
        result = run_process_group([executable, str(Path(memory_feed.__file__).with_name("memory_page_proof.mjs")),
                                    str(self.root / "proof"), "--aws-cost-shots", str(source)],
                                   env=environment, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertFalse(python_report.exists())
        self.assertTrue(chrome_report.is_file(), result.stderr)
        self.assertIn("Chrome closed before its debugger started", result.stderr)

    def test_an_interrupted_page_publication_preserves_the_previous_page(self) -> None:
        self.output.mkdir()
        target = self.output / "memory_live.html"
        _ = target.write_text("previous page")
        with mock.patch("scripts.lib.atomic_file.os.replace", side_effect=OSError("publication interrupted")):
            with self.assertRaisesRegex(OSError, "publication interrupted"):
                memory_feed.publish_page(memory_feed.read_configuration())
        self.assertEqual(target.read_text(), "previous page")
        self.assertEqual(list(self.output.iterdir()), [target])

    def write_view_file(self, written_at: float, pass_interval: float = 30) -> None:
        publish_fixture_view(self.root / "buildlog" / "admission", captured_reading(), written_at, pass_interval)

    def test_feed_uses_published_view_when_the_socket_does_not_answer(self) -> None:
        written_at = 200_001.0
        self.write_view_file(written_at)
        with mock.patch.object(admission_client, "view", side_effect=wire.AdmissionUnavailable("no answer in 0.5 s")) as query:
            self.assertEqual(memory_feed.main(["--once"]), 0)
        page = cast(dict[str, object], json.loads((self.output / "memory.json").read_text()))
        self.assertIs(page["ok"], True)
        self.assertNotIn("read_error", page)
        self.assertEqual(page["read_at"], written_at)
        query.assert_not_called()

    def test_view_is_late_only_after_the_pass_interval_and_page_limit(self) -> None:
        written_at = 200_000.0
        self.write_view_file(written_at)
        self.assertEqual(memory_feed.main(["--once"]), 0)
        page = (self.output / "memory_live.html").read_text()
        options = re.search(r'data-status-options="([^"]+)"', page)
        assert options is not None
        source = Path(memory_feed.__file__).with_name("memory_live.html").read_text(encoding="utf-8")
        loader = source[source.index("async function tick("):source.index("let reportVersion =")]
        executable = node_executable()
        payload = (self.output / "memory.json").read_text()
        script = test_page_frame.PageStatusTests.environment(unescape(options[1])) + page_frame.REFRESH_SCRIPT + loader + f"""
const data = {payload};
const fetch = async () => ({{ok:true, json:async()=>data}});
const consoleHidden = () => false, paused = false;
const render = () => {{}}, level = () => "ok", $ = () => node();
const runningRowsFor = () => {{}}, runningCostsAreLive = () => line.dataset.state === "Live";
const restartRunningCostTimer = () => {{}}, loadReport = () => {{}}, queueDrag = null;
let runningRows;
const nextKillRead = Infinity;
const refresh = createPageRefresh(tick);
(async () => {{
    for (const age of [20, 45, 46]) {{
        now = ({written_at} + age) * 1000;
        await refresh.refresh();
        console.log(line.dataset.state, parts.age.textContent);
    }}
}})();
"""
        result = subprocess.run([executable, "-e", script], text=True, capture_output=True, check=False,
                                timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual((result.returncode, result.stdout.splitlines()),
                         (0, ["Live 20 s ago", "Live 45 s ago", "Late 46 s ago"]), result.stderr)
        self.assertIn(loader, page)

    def test_missing_or_unreadable_view_file_keeps_the_queue_error(self) -> None:
        folder = self.root / "buildlog" / "admission"
        folder.mkdir(parents=True)
        for contents in (None, b"\xff", b"{}", b"[]"):
            with self.subTest(contents=contents):
                if contents is not None:
                    _ = (folder / "view.json").write_bytes(contents)
                self.assertEqual(memory_feed.main(["--once"]), 0)
                page = cast(dict[str, object], json.loads((self.output / "memory.json").read_text()))
                self.assertIs(page["ok"], False)
                self.assertEqual(page["error"], "The queue did not answer.")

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

    def check_report_refresh(self, request_refresh: bool, expected: list[int]) -> None:
        fixed_costs = aws_costs.empty_costs(AWS_COST_TIME)
        report_calls_per_cycle: list[int] = []
        scheduled_calls_per_cycle: list[int] = []
        timeline: scheduled_runs.Timeline = {"read_at": READ_AT.timestamp(), "zone": "UTC", "jobs": [{
            "timer": f"{SYNC}.timer", "name": "Claude sync", "description": "Sync Claude.",
            "schedule": "Every 15 minutes on natedev", "next_run": 0,
            "day": {"count": 0, "failed": 0, "marks": ""}, "week": {"count": 0, "failed": 0, "marks": ""},
        }]}

        def request() -> None:
            if request_refresh:
                self.assertEqual(memory_feed.main(["refresh-report"]), 0)

        cycles = iter((request, lambda: None))

        def advance(_seconds: float) -> None:
            if action := next(cycles, None):
                action()
            else:
                raise FeedStopped

        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(captured_reading())) as queue,
              mock.patch.object(charts, "page_data", return_value=report_fixture()) as provider,
              mock.patch.object(aws_costs, "read_saved_costs", return_value=fixed_costs),
              mock.patch.object(scheduled_runs.ScheduledRuns, "refresh", return_value=timeline) as scheduled,
              # Each cycle reads the clock for the loop, token dump, Mac source, and limits source.
              mock.patch.object(time, "monotonic", side_effect=(
                  0.0, 0.0, 0.0, 0.0,
                  100.0, 100.0, 100.0, 100.0,
                  301.0, 301.0, 301.0, 301.0,
              )) as clock,
              mock.patch.object(time, "sleep", side_effect=advance),
              mock.patch.object(memory_feed, "write_text_atomic", wraps=atomic_file.write_text_atomic) as write):
            def view(_folder: Path) -> queue_snapshot.PublishedView:
                report_calls_per_cycle.append(provider.call_count)
                scheduled_calls_per_cycle.append(scheduled.call_count)
                return fixture_published_view(captured_reading())

            queue.side_effect = view
            with self.assertRaises(FeedStopped):
                _ = memory_feed.main([])
        self.assertEqual(queue.call_count, 3)
        self.assertEqual(clock.call_count, 12)
        self.assertEqual(report_calls_per_cycle, expected)
        self.assertEqual(scheduled_calls_per_cycle, expected)
        self.assertEqual(provider.call_args_list, [mock.call(7, n=3), mock.call(7, n=3)])
        # The second report read has the same text, so only the first one writes report.json.
        written = [cast(Path, call.args[0]).name for call in write.call_args_list]
        self.assertEqual(written.count(memory_feed.REPORT_NAME), 1)
        self.assertLess(written.index(memory_feed.REPORT_NAME), written.index("memory.json"))
        report_text = (self.output / memory_feed.REPORT_NAME).read_text()
        page = cast(dict[str, object], json.loads((self.output / "memory.json").read_text()))
        self.assertNotIn("report", page)
        self.assertNotIn("scheduled_runs", page)
        report_data = cast(dict[str, object], json.loads(report_text))
        self.assertEqual(report_data["scheduled_runs"], timeline)
        expected_report = memory_feed.report_file(memory_feed.report_reading(7), fixed_costs, timeline)
        self.assertEqual(page["report_version"], expected_report.version)
        self.assertEqual(report_text, expected_report.text)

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

    def check_scheduled_timeout_recovery(self, timeout_after_due: bool) -> None:
        settings = memory_feed.read_configuration()
        due = float(settings.report_refresh_seconds)
        interval = settings.interval_seconds
        now = 0.0
        starts: list[float] = []
        reports: list[object] = []
        report_path = self.output / memory_feed.REPORT_NAME
        pending: Future[scheduled_runs.Timeline] = Future()
        recovered: Future[scheduled_runs.Timeline] = Future()
        timeline: scheduled_runs.Timeline = {"read_at": READ_AT.timestamp(), "zone": "UTC", "jobs": []}
        recovered.set_result(timeline)

        def start(_reader: scheduled_runs.ScheduledRuns, _moment: datetime) -> Future[scheduled_runs.Timeline]:
            starts.append(now)
            return pending if len(starts) == 1 else recovered

        def advance(_seconds: float) -> None:
            nonlocal now
            report = cast(dict[str, object], json.loads(report_path.read_text()))
            reports.append(report.get("scheduled_runs"))
            if len(reports) == (2 if timeout_after_due else 1):
                pending.set_exception(subprocess.TimeoutExpired("journalctl", due))
            if len(reports) == (4 if timeout_after_due else 3):
                raise FeedStopped
            now = due if now == 0 else now + interval

        with (mock.patch.object(queue_snapshot, "read_view_snapshot",
                                return_value=fixture_published_view(captured_reading())),
              mock.patch.object(scheduled_runs, "start_refresh", side_effect=start),
              mock.patch.object(time, "monotonic", side_effect=lambda: now),
              mock.patch.object(time, "sleep", side_effect=advance), self.assertRaises(FeedStopped)):
            _ = memory_feed.main([])

        self.assertEqual(starts, [0.0, due + interval if timeout_after_due else due])
        waiting = [None, None] if timeout_after_due else [None]
        self.assertEqual(reports, [*waiting, {"error": "Scheduled runs are unavailable."}, timeline])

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

    def cgroup(self, name: str, swapped: int) -> Path:
        path = self.root / "cgroup" / name
        path.mkdir(parents=True, exist_ok=True)
        _ = (path / "memory.swap.current").write_text(str(swapped))
        return path

    def host_swap(self, total: int, used: int) -> None:
        _ = (self.root / "proc/meminfo").write_text(
            f"SwapTotal: {total // 1024} kB\nSwapFree: {(total - used) // 1024} kB\n")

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

    def owner_swap_reading(self, owner: unit_labels.UnitLabels, *, step_name: str = "") -> memory_feed.SwapReading:
        """Read a real swap counter with its recorded staff owner."""
        self.host_swap(2 * admission_records.GIB, admission_records.GIB)
        _ = self.cgroup("builds.slice", admission_records.GIB)
        scope = self.cgroup("builds.slice/owner.scope", admission_records.GIB)
        step = reservation_reading().view.running[0]
        memory = step.measured
        assert isinstance(memory, admission_records.MeasuredMemory)
        step = replace(step, step=step_name or step.step, measured=replace(memory,
                       anonymous_source=admission_records.ScopeSource(scope, frozenset())))
        reading = memory_feed.read_swap((step,), {step.session_id: owner}, 6, read_step_names())
        assert isinstance(reading, memory_feed.SwapReading)
        return reading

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

    def ended_step_hold_page(self, unit: str) -> memory_feed.MemoryPage:
        now = 200_000
        policy = admission_policy_fixture()
        run = LiveBuildRun(100, "100", now - 60)
        member = staff.StaffRow(staff.StaffId("fixed-director"), "unit", unit, staff.StaffRoot(),
                                current_session=staff.StaffId("new-session"))
        reservation = memory_tests.ProgressKeepAsideTests.reservation("test")
        reservation.update(package="hana", run_origin=admission_records.CallerRun(run), slot_staff=member.id)
        slot = gate.ended_step_slot(reservation, now, policy)
        assert isinstance(slot, admission_records.BetweenStepsSlot)
        inputs = replace(captured_reading().explanation.decided_from, slots=(slot,))
        reading = gate.queue_read_from(inputs, policy)
        self.assertEqual(reading.view.running, ())
        self.assertEqual(reading.view.waiting, ())
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((member,)))):
            return memory_feed.reading()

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
        with mock.patch.object(store, "host_name", return_value="natedev"), AdmissionFixture() as fixture, fixture.loop_turn():
            _ = build_hold.write_hold(fixture.root / "holders", build_hold.HolderIdentity("research", "research"),
                "a disk walk", build_hold.NoReleaseEta(), datetime.fromtimestamp(fixture.clock.now(), UTC), words=words)
            request = fixture.service_request()
            waiting, = fixture.server.handle_request(request)
            assert isinstance(waiting, wire.Wait)
            held_step, = queue_snapshot.read_view_snapshot(fixture.state_dir).reading.view.waiting
        assert isinstance(held_step.reason, admission_records.HomeHeld)
        hold_reason = "natedev is held by research for a disk walk; waiting for release"
        reasons = (
            (admission_records.PressureUnavailable("cannot read /private/proc/pressure/memory"), "/private/proc/pressure/memory", False),
            (admission_records.StartSpacingWait(200_010), "another step just started; the queue waits a few seconds between starts", False),
            (placement.CargoFolderWait(), placement.CARGO_FOLDER_WAIT_REASON, False),
            (admission_records.BehindHead("first", 1, "head-session"), "behind", False),
            (admission_records.BehindHead("compiler", 2, "second-session"), "behind compiler: nextest, which waits for memory on natedev", True),
            (held_step.reason, hold_reason + " | " + hold_words.words_line(words), False),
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
        jobs = (("gate.py",), ("gate.py", "--tests-only"), ("gate.py", "--nightly"),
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

    def bump_fixture(self) -> AdmissionFixture:
        fixture = self.enterContext(AdmissionFixture(log_dir=self.root / "buildlog"))
        fixture.free(0)
        fixture.hold_starts()
        fixture.clock.epoch = datetime(2026, 11, 23, 16, 30, tzinfo=UTC).timestamp()
        request = fixture.request(owner=fixture.fixture_owner(200, "200"))
        request = replace(request, identity=replace(request.identity, unit="report"))
        _ = self.enterContext(mock.patch.object(unit_labels, "unit_labels_for",
            return_value={request.identity.session_id: unit_labels.UnitLabels("report", "fixture-runner", "report")}))
        _ = fixture.server.handle_request(request)
        person_actions.save_bump(fixture.state_dir, person_actions.Bump("gone",
            person_actions.SetBump("departed-step"), "queue", "user", fixture.clock.now(), "urgent"))
        _ = fixture.server.run_pass()
        step_key = fixture.server.waiters[request.episode].row.get("move_id", "")
        assert step_key
        person_actions.save_bump(fixture.state_dir, person_actions.Bump("waiting",
            person_actions.SetBump(step_key), "report", "user", fixture.clock.now(), "urgent"))
        return fixture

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

    def macroute_page(self, *, local_reason: str = "",
                      mac_state: Literal["claim", "hold", "outage", "free", "staging hold", "two holds",
                                         "staging only", "staging second"] = "claim",
                      claim_matches: bool = True, mac_only: bool = False, placement_reason: str = "",
                      folders: tuple[Path, ...] = (), hold_owner: bool = False, recorded_scope: bool = False,
                      scope_lookups: list[str] | None = None, pinned_target: str = "",
                      linux_only_package: str = "") -> memory_feed.MemoryPage:
        """Build three rows from their recorded placement routes."""
        from scripts.build_targets import targets
        from scripts.build_targets.target_config import SshTarget
        from scripts.mac_test import claim_state, eligibility, mac_test

        reading = queued_reading(captured_reading(host=admission_records.HostMemory(
            0, 60 * admission_records.GIB)), ("build", "mend", "direct"))
        # The Mac fit note reads the claim folder, so the running job has its claim there too.
        record: claim_state.ProcessBoundClaim = {
            "claim_id": "fixture", "episode": "fixture", "attempt": "fixture", "submitting_session": "", "pid": 4242,
            "proc_start": "1", "what": "nextest hana_catalyst", "worktree": "/fixture/hana_catalyst",
            "since": datetime.now(UTC).isoformat()}
        claim = claim_state.HeldClaim(RepositoryScope("hana_catalyst"), self.root / "claim.json", record)
        step_scope = claim.scope if claim_matches else RepositoryScope("another-repository")

        def lookup_scope(_paths: claim_state.StatePaths, folder: str) -> claim_state.ClaimScope:
            if scope_lookups is not None:
                scope_lookups.append(folder)
            return step_scope

        first_route: target_config.StepRoute = target_config.MAC_ONLY if mac_only else target_config.ANY_ELIGIBLE_TARGET
        if pinned_target:
            first_route = target_config.PinnedTarget(pinned_target)
        routes = (first_route, target_config.WRITES_TREE,
                  target_config.LocalRequired(local_reason) if local_reason else admission_records.DIRECT_CARGO)
        rows = tuple(replace(row, pid=8100 + index, step=step, route=route,
                             reason=admission_records.NeedsMemory(need=row.need, free=0))
                     for index, (row, step, route) in enumerate(zip(
                         reading.view.waiting[:3], ("build", "mend", "build"), routes, strict=True)))
        if folders:
            rows = tuple(replace(rows[0], pid=8100 + index, folder=str(folder), since=rows[0].since - index)
                         for index, folder in enumerate(folders))
        if hold_owner:
            holder_session = "staging-hold" if pinned_target == "mac-staging" else "fixture-hold"
            rows = (replace(rows[0], session_id=holder_session), *rows[1:])
        if linux_only_package:
            rows = (replace(rows[0], package=linux_only_package), *rows[1:])
        if placement_reason or recorded_scope:
            eligibility_state = (placement.TemporaryExclusion(placement_reason) if placement_reason
                                 else placement.AllowedHost())
            destination = placement.PlacementDestination("mac", "mac", "mac", step_scope)
            candidate = placement.CandidateEligibility(destination, eligibility_state)
            eligible = ("mac",) if mac_only else ("natedev", "mac")
            placed = rows if recorded_scope else rows[:1]
            rows = tuple(replace(row, placement_candidates=(candidate,), placement_targets=eligible)
                         for row in placed) + rows[len(placed):]
        reading = replace(reading, view=replace(reading.view, waiting=rows))
        hold = targets.Held("fixture owner", "fixture hold", datetime.fromtimestamp(reading.explanation.now - 60, UTC),
                            targets.UntilReleased(), targets.HolderSession("fixture-hold"))
        states = {
            "claim": targets.Running((targets.running_job(claim),)),
            "hold": hold,
            "outage": targets.Unreachable("fixture outage"),
            "free": targets.Free(),
            "staging hold": targets.Free(),
            "two holds": hold,
            "staging only": targets.Free(),
            "staging second": hold,
        }
        snapshots = (targets.TargetSnapshot(SshTarget("mac", "macos", self.root / "mac.conf"),
                     (states[mac_state],), (claim,) if mac_state == "claim" else (), eligibility.NO_BACKOFF),)
        if mac_state in ("staging hold", "two holds", "staging only", "staging second"):
            staging_hold = replace(hold, holder="staging owner", holder_session=targets.HolderSession("staging-hold"))
            staging = targets.TargetSnapshot(SshTarget("mac-staging", "macos", self.root / "mac-staging.conf"),
                                             (staging_hold,), (), eligibility.NO_BACKOFF)
            if mac_state == "staging only":
                snapshots = (staging,)
            elif mac_state == "staging second":
                snapshots = (*snapshots, staging)
            else:
                snapshots = (staging, *snapshots)
        policy = (target_config.ExcludedTarget(snapshots[0].target, "linux_only") if linux_only_package
                  else eligibility.KnownRepository("handler", "/r"))
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(mac_test, "run_is_live", return_value=True),
              mock.patch.object(mac_test, "state_paths", return_value=claim_state.StatePaths(self.root, "mac")),
              mock.patch.object(mac_test, "target_claim_scope", side_effect=lookup_scope),
              mock.patch.object(target_availability, "read_snapshots", return_value=snapshots),
              mock.patch.object(build_targets, "step_policy", return_value=policy)):
            return memory_feed.reading()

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

    def mac_wait_during_local_pressure_page(self) -> memory_feed.MemoryPage:
        from scripts.build_queue.placement_test_support import PlacementFixture, local_candidate, placement_request, publish_candidate
        from scripts.mac_test import eligibility

        with PlacementFixture() as fixture:
            fixture.hold_starts()
            step = placement_request(fixture)
            _ = publish_candidate(fixture, step, placement.TemporaryExclusion("busy"))
            local = local_candidate(fixture)
            request = replace(step, identity=replace(step.identity, step="doc", name="demo",
                verify=admission_records.VerifyCall("doc", "verify doc demo", 1, 1)),
                constraints=replace(step.constraints, candidates=(local, *step.constraints.candidates)))
            reply, = fixture.connect(request).replies()
            assert isinstance(reply, wire.PlacementWait), reply
            view, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(view, wire.ViewReply)
            job = targets.RunningJob("doc fixture", datetime.now(UTC), targets.NotSeenIdle())
            snapshots = (snapshot(MAC, targets.Running((job,))), snapshot(NATEDEV, targets.Free()))
            with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(view.reading)),
                  mock.patch.object(target_availability, "read_snapshots", return_value=snapshots),
                  mock.patch.object(build_targets, "step_policy",
                                    return_value=eligibility.KnownRepository("fixture", str(fixture.root)))):
                return memory_feed.reading()

    def test_verify_wait_row_names_the_local_pressure_and_busy_mac(self) -> None:
        page = self.mac_wait_during_local_pressure_page()
        expected = "natedev: memory pressure · mac: busy"
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        row, = cast(list[dict[str, object]], payload["waiters"])
        order_note = "Newest eligible copy starts first"
        row["order_note"] = order_note
        tips, table = self.render_assignment_table(payload)
        # nate, 12-16 (L2918): the row shows each machine as its icon, not its name in words.
        shown = "[natedev] memory pressure · [mac] busy"
        self.assertIn(f'<span class="wait-note" data-candidate-reasons="">{shown}</span>', icons_as_names(table))
        self.assertEqual(icons_as_names(table).count(shown), 1)
        self.assertIn(f'<span class="wait-note">{order_note}</span>', table)
        self.assertEqual(sum(expected in line for line in tips["waiters"][0]), 1)

    def verify_call_page(self) -> memory_feed.MemoryPage:
        """Read the verify facts from admissions through the private service socket."""
        with AdmissionFixture() as fixture:
            facts = admission_records.VerifyCall("final", "verify final sample --local 'creates a Linux install'", 1, 2)
            run = fixture.run_owner()
            first = fixture.request(step="nextest", need=admission_records.GIB, run=run)
            first = replace(first, sidecar=str(fixture.scope(first.owner)),
                            identity=replace(first.identity, verify=replace(facts, position=2)))
            _ = only_admitted(fixture.server.handle_request(first))
            fixture.allow_next_start()
            fixture.free(0)
            direct = fixture.request(step="check", need=2 * admission_records.GIB)
            direct_peer = fixture.connect(direct)
            direct_reply, = direct_peer.replies()
            self.assertIsInstance(direct_reply, wire.Wait)
            fixture.clock.advance(1)
            second = fixture.request(step="check", need=4 * admission_records.GIB)
            environment = {"BUILDLOG_VERIFY_VERB": facts.verb, "BUILDLOG_VERIFY_CALL": facts.call,
                           "BUILDLOG_VERIFY_POSITION": "1", "BUILDLOG_VERIFY_TOTAL": "2",
                           "BUILD_QUEUE_LOCAL_REASON": "creates a Linux install"}
            with (mock.patch.dict(os.environ, environment),
                  mock.patch.object(admission_client, "CLOCK", fixture.clock),
                  mock.patch.object(step_estimator, "step_estimate", return_value=step_estimator.StepEstimate(
                      second.profile, step_estimator.ReusableEstimate()))):
                second = admission_client.step_request(list(second.argv), second.cwd, second.owner,
                    second.since, second.sidecar, second.episode)
            self.assertEqual(second.identity.verify, facts)
            waiter = fixture.connect(second)
            reply, = waiter.replies()
            self.assertIsInstance(reply, wire.Wait)
            snapshot = queue_snapshot.read_queue_snapshot(fixture.state_dir)
            assert isinstance(snapshot, queue_snapshot.QueueSnapshot)
            self.assertEqual(snapshot.inputs.running[0].verify, replace(facts, position=2))
            self.assertNotIn("verify", snapshot.inputs.ordered[0][1])
            self.assertEqual(snapshot.inputs.ordered[1][1].get("verify"), facts)
            self.assertEqual(snapshot.inputs.reservations[0].get("queue_waiter", {}).get("verify"),
                             replace(facts, position=2))
            state = admission_state.read_state(fixture.state_dir)
            self.assertEqual(state.reservations[first.episode].queue_waiter.get("verify"), replace(facts, position=2))
            reply, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(reply, wire.ViewReply)
            with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reply.reading)):
                return memory_feed.reading()

    def mac_verify_call_page(self) -> memory_feed.MemoryPage:
        from scripts.build_queue.placement_test_support import (
            PlacementFixture, assignment_for, placement_request, publish_candidate,
        )

        with PlacementFixture() as fixture:
            facts = admission_records.VerifyCall("test", "verify test sample --no-cache", 1, 1)
            request = placement_request(fixture)
            request = replace(request, identity=replace(request.identity, step="nextest", verify=facts))
            _ = publish_candidate(fixture, request)
            assignment = assignment_for(fixture, request)
            reply, = fixture.connect(wire.ViewRequest()).replies()
            assert isinstance(reply, wire.ViewReply)
            now = reply.reading.explanation.now
            build = queue_view.MacBuild(710001, "/Mac/hana", now - 10, "cargo nextest run", "hana",
                gate_label=queue_view.MacGateLabel.PLACEMENT,
                gate_placement=f"{assignment.episode}/{assignment.attempt}")
            other = replace(build, pid=710002, gate_placement=f"{assignment.episode}/other-attempt")
            mac = queue_view.MacBuildReading(now, (build, other))
            with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reply.reading)),
                  mock.patch.object(queue_view, "read_mac_builds", return_value=mac),
                  mock.patch.object(memory_feed, "mac_build_units", return_value={})):
                return memory_feed.reading()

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

        legacy_words = " | nate's words: not recorded"
        hold = "build hold by fixture owner until released — fixture hold" + legacy_words
        disk = "the target needs more disk space"
        cases: tuple[tuple[Literal["claim", "hold", "outage", "free", "staging hold", "two holds"],
                           bool, bool, str, str, str, bool], ...] = (
            ("claim", True, False, "", "Mac: busy with nextest hana_catalyst", "busy with nextest hana_catalyst", False),
            ("claim", False, False, "", "Mac: busy with nextest hana_catalyst", "—", False),
            ("hold", False, False, "", "Mac: blocked by fixture owner until released" + legacy_words, hold, False),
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

        staging_hold = "build hold by staging owner until released — fixture hold" + legacy_words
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

    def aws_state_during_local_gate(self, mode: Literal["full", "off", "local"]
                                   ) -> tuple[str, str, dict[str, object]]:
        from scripts.build_queue.placement_test_support import (
            PlacementFixture, local_candidate, placement_request, publish_candidate, register_scaler,
        )
        from scripts.production.gate import DIRECT_GATE_TARGETS_ONLY

        with PlacementFixture() as fixture:
            fixture.configure_cloud_lanes(8)
            path = fixture.root / "build_targets.conf"
            scaler = register_scaler(fixture)
            _ = write_config_fixture(path, "lanes.natedev.claude_commands=1\nlanes.exempt_unit=natemerge\n")
            for _slot in range(8):
                cloud = replace(fixture.request(step="gate"), place=wire.CloudPlace("aws"))
                _ = only_admitted(fixture.server.handle_request(cloud))
            if mode == "off":
                _ = write_config_fixture(path, f"enabled.{scaler.destination.target}=off\n")
            blocker = fixture.request(step="test-affected")
            blocker = replace(blocker, profile=replace(blocker.profile, repo="claude_commands"))
            grant = only_admitted(fixture.server.handle_request(blocker))
            fixture.allow_next_start()

            request = placement_request(fixture)
            assert isinstance(request.profile, admission_records.StepProfile)
            local = local_candidate(fixture)
            exclusions = (("aws", placement.CLOUD_GATE_OFF_REASON if mode == "off"
                           else DIRECT_GATE_TARGETS_ONLY),)
            candidates = (scaler, local) if mode == "full" else (local,)
            request = replace(request, profile=replace(request.profile, step="test-affected", repo="claude_commands"),
                constraints=replace(request.constraints, candidates=candidates),
                identity=replace(request.identity, step="test-affected", job=StepJob("test-affected"),
                    gate_targets=placement.GateTargets(tuple(item.destination.target for item in candidates),
                        () if mode == "full" else exclusions),
                    # A direct gate runs without a prepared handoff, so AWS-first does not hold it (L2602 part a).
                    facts=("no-handoff",) if mode == "local" else ()))
            if mode == "full":
                _ = publish_candidate(fixture, request)
                # No caller names natedev now (L2602 part a). The fixture lifts the AWS-first hold, so natedev
                # stays a candidate and the wait reports the full AWS limit.
                def no_aws_first(_request: wire.PlacementRequest, candidates: tuple[placement.CandidateEligibility, ...]
                                 ) -> tuple[placement.CandidateEligibility, ...]:
                    return candidates

                _ = fixture.enter_context(mock.patch.object(admission_service.AdmissionServer, "_aws_first",
                                                        staticmethod(no_aws_first)))
            reply, = fixture.connect(request).replies()
            assert isinstance(reply, wire.PlacementWait) and isinstance(reply.wait, wire.Wait), reply
            reason = reply.wait.reason
            self.assertEqual(reason.cause if isinstance(reason, admission_records.HeadAdmissionStatus) else reason,
                admission_records.RunLimitWait(1, 1, "claude_commands", fixture.server.host))
            output = io.StringIO()
            with redirect_stderr(output):
                admission_client.WaitOutput()(reply.wait, since=reply.since)
            published = queue_snapshot.read_view_snapshot(fixture.state_dir)

            fixture.release(grant)
            fixture.allow_next_start()
            answer, = fixture.connect(request).replies()
            assert isinstance(answer, wire.LocalPlacementGranted), answer
            self.assertEqual(answer.assignment.destination.target, "natedev")
            with (fixture.state_dir / "queue_times.jsonl").open("rb") as stream:
                event, = (row for row in gate.queue_times_backward(stream)
                    if row.get("kind") == "admitted" and row.get("reservation_id") == answer.grant.reservation)
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=published):
            page = memory_feed.reading()
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        _, table = self.render_assignment_table(payload)
        return output.getvalue().strip(), table, event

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
            ("idle", 0, UNRECORDED_WORDS, blocked + " | nate's words: not recorded"),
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

    def lane_limits_page(self, *, gpu_slots: str = "3", mac_rules_unavailable: bool = False,
                         aws_gpu_running: bool = False, target_switches: bool = False) -> memory_feed.MemoryPage:
        names = ("claude_commands", "hana", "cargo-liner", "bevy_brp", "nateroids", "obsidian_knife")
        settings = conf.path("build_targets")
        original = settings.read_bytes() if settings.exists() else None
        switches = ("enabled.hana-gpu=on\nenabled.natedev=on\nenabled.mac=on\nenabled.mac-linux=off\n"
                    + "enabled.claude-aws=on\nlanes.mac-linux.claude_commands=1\nlanes.hana-gpu.hana=4\n"
                    + "# whole: 0..1\nlanes.mac.hana=1\n"
                    if target_switches else "")
        _ = settings.write_text(switches + "lanes.natedev.cargo-liner=0\nlanes.natedev.claude_commands=1\n"
            + "lanes.natedev.hana=1\nlanes.natedev.bevy_brp=99\n"
            + f"lanes.natedev.hana.gpu_tests={gpu_slots}\nlanes.claude-aws.claude_commands=8\n"
            + "lanes.hana-gpu.hana.gpu_tests=4\nlanes.natedev.nateroids.mac=5\n")
        try:
            base = captured_reading()
            policy = replace(base.explanation.policy,
                gpu_tests=admission_records.GpuTestSlots(4, frozenset({"hana"})),
                repository_runs=admission_records.RepositoryRunLimits({f"natedev.{name}": 1 for name in names[:3]}))
            inputs = replace(base.explanation.decided_from, verify_run_owners={"hana": frozenset({"verified-hana"}),
                "claude_commands": frozenset({"verified-commands"})})
            local = gate.queue_read_from(inputs, policy)
            waits = tuple(admission_records.WaitingStep(200 + index, f"hana-{index}", "builds", "nextest",
                "/fixture/hana", 100 - index, admission_records.GIB, admission_records.RunLimitWait(1, 1, "hana", machine),
                project="hana") for index, machine in enumerate(("natedev", "natedev", "mac")))
            gpu_wait = replace(waits[0], pid=203, reason=admission_records.GpuSlotWait(4, 4))
            local = replace(local, explanation=replace(local.explanation,
                local_occupancy=admission_records.LocalAdmissionOccupancy((), inputs.verify_run_owners)),
                view=replace(local.view, waiting=(*waits, gpu_wait)))
            cloud = cloud_reading(local)
            template = cloud.cloud[0]
            origins = {name: f"https://example.invalid/team/{name}" for name in names}
            cloud_runs = tuple(replace(template, owner=replace(template.owner, pid=template.owner.pid + index),
                identity=replace(template.identity, folder=f"/fixture/{name}", session_id=f"cloud-{index}"))
                for index, name in enumerate(("claude_commands", "cargo-liner")))
            reading = replace(cloud, cloud=cloud_runs, cloud_slots=8, cloud_slots_used=4)
            if aws_gpu_running:
                step = admission_records.RunningStep("hana-gpu-session", "Hana GPU tests", "nextest", "/fixture/hana",
                    0, admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
                    pid=admission_records.PidNotRecorded(), started_at=inputs.now - 60,
                    assignment_host="hana-gpu", assignment_target="hana-gpu")
                clippy = replace(step, session_id="hana-clippy-session", session_name="Hana Clippy", step="clippy")
                steps = (step, clippy)
                runs = tuple(admission_records.ExplainedRunningStep(work, admission_records.AdmissionTimeNotRecorded(),
                    0, 0, 0, owner=work.session_id) for work in steps)
                reading = replace(reading, view=replace(reading.view, running=steps),
                    explanation=replace(reading.explanation, running=runs))
            gpu_claims = int(aws_gpu_running)
            background = limits_view.Background(frozenset(origins.values()),
                limits_view.Metric("money", 2.0, 50.0, "USD"), routes=limits_view.RoutesRead(),
                aws_targets=frozenset({"hana-gpu"}),
                origins=limits_view.Origins(resolved={f"/fixture/{name}": origin for name, origin in origins.items()}),
                hana_gpu=limits_view.HanaGpuCapacity(target_config.CappedLane(4),
                    limits_view.HanaGpuClaims(2 * gpu_claims, gpu_claims)))
            mac_rules = {".claude": 1, "hana": 1, "bevy_brp": 1, "cargo-liner": 1}
            mac = limits_view.MacReading(limits=limits_view.ReadingState.UNAVAILABLE if mac_rules_unavailable else mac_rules,
                                         claims_readable=True)
            snapshots = (snapshot(NATEDEV, targets.Running(())), snapshot(MAC, targets.Free()))
            facts: machine_facts.SavedFacts = {"version": machine_facts.VERSION, "written": inputs.now, "machines": {
                "natedev": machine_facts.facts("read", load=13.8, cpus=32, battery={"percent": 100, "mains": True}),
                "mac": machine_facts.facts("read", link_ms=9, load=2.8, cpus=12, battery={"percent": 81, "mains": False}),
                "aws": machine_facts.facts("box_running")}}
            with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                  mock.patch.object(machine_facts, "read_facts", return_value=facts),
                  mock.patch.object(target_availability, "read_snapshots", return_value=snapshots)):
                return memory_feed.reading(limit_source=lambda _: background, mac_source=lambda _: mac)
        finally:
            if original is None:
                settings.unlink(missing_ok=True)
            else:
                _ = settings.write_bytes(original)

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

    def cloud_owner_page(self, step: str, owner: unit_labels.UnitLabels | None = None, *,
                         identity: wire.Identity | None = None) -> memory_feed.MemoryPage:
        """Use the same identity for running and waiting cloud steps."""
        reading = cloud_reading(reservation_reading())
        rows = tuple(replace(row, identity=identity or replace(row.identity, step=step, unit="")) for row in reading.cloud)
        labels = {row.identity.session_id: owner for row in rows}
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(replace(reading, cloud=rows))):
            if owner is not None:
                with mock.patch.object(unit_labels, "unit_labels_for", return_value=labels):
                    return memory_feed.reading()
            return memory_feed.reading()

    def gate_job_page(self, step: str, argv: tuple[str, ...], *,
                      running_pid: int | admission_records.PidNotRecorded = 700000,
                      showrunner: bool = False, unit_known: bool = True,
                      job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED,
                      owner: unit_labels.UnitLabels | None = None) -> memory_feed.MemoryPage:
        """Render the same gate mode on both machines and in both tables."""
        config = Path(__file__).resolve().parents[2] / "config" / "build_steps.conf"
        _ = shutil.copyfile(config, self.root / "build_steps.conf")
        base = with_wait_reason(reservation_reading(), admission_records.StartSpacingWait(110))
        running = replace(base.view.running[0], step=step, pid=running_pid, job=job)
        waiting = replace(base.view.waiting[0], step=step, job=job)
        reading = cloud_reading(replace(base, view=replace(base.view, running=(running,), waiting=(waiting,)),
            explanation=replace(base.explanation, running=(replace(base.explanation.running[0], step=running),))))
        rows = tuple(replace(row, identity=replace(row.identity, step=step, job=job)) for row in reading.cloud)
        for pid, start in ((running.pid, ""), (waiting.pid, ""), *((row.owner.pid, row.owner.start_time) for row in rows)):
            if isinstance(pid, int):
                process = self.root / "proc" / str(pid)
                cmdline = process / "cmdline"
                if argv:
                    write_process(process.parent, pid, start=start or str(pid))
                    _ = cmdline.write_bytes(("\0".join(argv) + "\0").encode())
                else:
                    cmdline.unlink(missing_ok=True)
        owner = owner or (unit_labels.make_labels("sdlc", unit_labels.RunsProduction("sdlc"), unit_labels.NoDirector())
                 if showrunner else unit_labels.make_labels("impl", unit_labels.UnderShowrunner("sdlc", "sdlc", ""),
                                                            unit_labels.UnderDirector("devtools", "devtools", "")))
        labels = {session: owner for session in
                  (running.session_id, waiting.session_id, *(row.identity.session_id for row in rows))} if unit_known else {}
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(replace(reading, cloud=rows))),
              mock.patch.object(unit_labels, "unit_labels_for", return_value=labels)):
            return memory_feed.reading()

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
                ("--nightly", "--merge-branch", "sdlc"), ("--promote-only",))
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

    def owner_machine_page(self, owner: unit_labels.UnitLabels, *, ci: bool = False,
                           local_what: str = "",
                           limit_background: limits_view.Background | None = None) -> memory_feed.MemoryPage:
        """Use the same owner across the local, Mac, and cloud rows."""
        reading = cloud_reading(with_wait_reason(reservation_reading(), admission_records.ReadyForAdmission()))
        if local_what:
            running = replace(reading.view.running[0], what=local_what)
            reading = replace(reading, view=replace(reading.view, running=(running,)), explanation=replace(
                reading.explanation, running=(replace(reading.explanation.running[0], step=running),)))
        cloud = tuple(replace(row, identity=replace(row.identity, step="nextest",
                      unit=owner.unit if owner.unit != "—" else "")) for row in reading.cloud)
        reading = replace(reading, cloud=cloud)
        labels = {step.session_id: owner for step in (*reading.view.running, *reading.view.waiting)}
        labels.update({row.identity.session_id: owner for row in cloud})
        build = queue_view.MacBuild(90082, "/Users/nate/hana", reading.explanation.now - 45,
            "cargo nextest run --jobs=8", "hana", queue_view.MacTesting(90083), admission_records.GIB,
            origin=queue_view.MacBuildOrigin.CI if ci else queue_view.MacBuildOrigin.NON_CI,
            ci_runner="hana-mac-1" if ci else "", ci_job="test-hana" if ci else "")
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
              mock.patch.object(unit_labels, "unit_labels_for", return_value=labels),
              mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(
                  reading.explanation.now, (build,))),
              mock.patch.object(memory_feed, "mac_build_units", return_value={build.pid: owner})):
            if limit_background is not None:
                return memory_feed.reading(limit_source=lambda _: limit_background, mac_source=lambda _: None)
            return memory_feed.reading()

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

    def merge_group_fixture(self, changes: int = 3, *, keeper: str = "",
                            shared_commit: bool = False, queued: bool = False) -> merge_group_record.GroupRecord:
        members: list[merge_group_record.Member] = []
        for unit, letter, number in (("alpha", "a", 2467), ("beta", "b", 2468), ("gamma", "c", 2469)):
            commit = ("a" if shared_commit and unit == "beta" else letter) * 40
            row = land_queue.BatchCommit(unit, "1", commit)
            item = f"{keeper}/L{number}" if keeper else f"L{number}"
            members.append(merge_group_record.Member(row, f"{unit} 1 {commit}", item, f"Change {unit}",
                                                      "fixture-producer", commit))
        base = "1" * 40
        if queued:
            with mock.patch.object(merge_checkpoint, "validate_queued_checkpoint", return_value=()):
                for member in members[:changes]:
                    land_queue.add(f"{member.row.unit} 1", invocation=f"{member.line} --started __STARTED__",
                                   destination="sdlc", branch="main", policy="full", item=member.item,
                                   approved_by=member.approved_by)
                claim = land_queue.claim_group()
            assert claim is not None
            return merge_group_record.load(claim.group_id).update(main_commit=base, base_commit=base)
        return merge_group_record.create(members[:changes], merge_group_record.Pinned("main", "sdlc", "full", base, base))

    def feed_json(self, reading: admission_records.QueueRead) -> _MergeFeedRows:
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            page = memory_feed.reading(merge_archive=self.merge_archive)
        return cast(_MergeFeedRows, json.loads(memory_feed.page_json(page)))

    def seed_merge_archive(self, group: merge_group_record.GroupRecord, count: int) -> None:
        folder = land_runs.state_dir() / "groups" / "done"
        folder.mkdir(parents=True, exist_ok=True)
        members = tuple(replace(member, outcome=merge_bisect.Outcome.MERGED) for member in group.members)
        for index in range(count):
            archived = replace(group, group_id=f"g-20000101T000000-{index:08x}", members=members,
                               progress=merge_group_record.Step.DONE)
            merge_group_record._write(folder / f"{archived.group_id}.json", archived)  # pyright: ignore[reportPrivateUsage]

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

    def _fixture_list_keeper(self) -> staff.StaffRow:
        keeper = fixture_member("producer", name="fixture producer")
        with (self.root / "console.conf").open("a", encoding="utf-8") as config:
            _ = config.write(f"page.list.owner={keeper.id}\n")
        return keeper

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

    def merge_group_feed(self, group: merge_group_record.GroupRecord, reading: admission_records.QueueRead,
                         *, group_id: str = "", nested_land_pid: int | None = None) -> _MergeFeedRows:
        proc, land_pid = self.root / "proc", 73
        write_process(proc, land_pid, name="merge_checkpoint")
        child_parent = land_pid
        folder = land_runs.lands_dir()
        folder.mkdir(parents=True, exist_ok=True)
        if nested_land_pid is not None:
            write_process(proc, nested_land_pid, parent=land_pid, name="merge_checkpoint")
            nested: land_runs.LandRecord = {"pid": nested_land_pid, "start": str(nested_land_pid), "commits": ["f" * 40]}
            _ = (folder / f"{nested_land_pid}.json").write_text(json.dumps(nested), encoding="utf-8")
            child_parent = nested_land_pid
        for step in (*reading.view.running, *reading.view.waiting):
            if isinstance(step.pid, int):
                write_process(proc, step.pid, parent=child_parent)
            if isinstance(step.run, LiveBuildRun):
                write_process(proc, step.run.pid, parent=child_parent, start=step.run.start_time)
        rows = [member.row for member in group.members]
        record: land_runs.LandRecord = {"pid": land_pid, "start": str(land_pid),
                                      "commits": [row.commit for row in rows],
                                      "owners": [f"{row.unit} {row.phase}" for row in rows]}
        if group_id:
            record["group_id"] = group_id
        _ = (folder / f"{land_pid}.json").write_text(json.dumps(record), encoding="utf-8")
        read_start = functools.partial(process_start.proc_table_start, proc_root=proc)
        with mock.patch.object(land_runs, "process_start", side_effect=read_start):
            return self.feed_json(reading)

    def _assert_merge_group_json(self, rows: list[dict[str, object]], group: merge_group_record.GroupRecord,
                                 *, active: int, pending: int, merged: int = 0, sent_back: int = 0) -> None:
        entry = self.merge_group_json(rows)
        facts = {"id": group.group_id, "subset": group.subset_id, "changes": 3,
                 "active": active, "merged": merged, "sent_back": sent_back, "pending": pending}
        self.assertEqual({key: entry.get(key) for key in facts}, facts)
        members = cast(list[dict[str, object]], entry["members"])
        expected = [{"item": member.item, "title": member.title, "commit": member.row.commit,
                     "outcome": member.outcome.value} for member in group.members]
        self.assertEqual([{key: member.get(key) for key in expected[0]} for member in members], expected)

    def merge_group_json(self, rows: list[dict[str, object]]) -> dict[str, object]:
        entries = [row["merge_group"] for row in rows if "merge_group" in row]
        self.assertEqual(len(entries), 1, rows)
        return cast(dict[str, object], entries[0])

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

    def running_bisect_fixture(self, *, keeper: str = "", group: merge_group_record.GroupRecord | None = None
                               ) -> tuple[merge_group_record.GroupRecord, tuple[land_queue.BatchCommit, ...]]:
        if group is None:
            group = self.merge_group_fixture(keeper=keeper)
        group = group.begin(merge_group_record.Step.GATING)
        base, tip = group.base_commit, "2" * 40
        command = merge_bisect.CommandId(".", ("gate.py",))
        red = merge_bisect.GateResult(tip, tip, (command,), {command: merge_bisect.Failed(frozenset({"test_x"}))})
        evidence = merge_group_record.Evidence(group.subset_id, base, merge_bisect.Purpose.BISECT, red)
        group = group.update(plan=group.start_plan(red), evidence=(evidence,))
        group = group.begin(merge_group_record.Step.GATING)
        plan, progress = group.plan, group.progress
        assert plan is not None and isinstance(progress, merge_group_record.Gating)
        self.assertIs(progress.run.purpose, merge_bisect.Purpose.MAIN)
        green = merge_bisect.GateResult(base, base, (command,), {command: merge_bisect.PASSED})
        evidence = merge_group_record.Evidence(group.subset_id, base, progress.run.purpose, green)
        group = group.update(plan=merge_bisect.observe(plan, progress.run, green), evidence=(*group.evidence, evidence))
        plan = group.plan
        assert plan is not None
        subset = merge_bisect.next_action(plan)
        assert isinstance(subset, merge_bisect.Run)
        self.assertIs(subset.purpose, merge_bisect.Purpose.BISECT)
        active = tuple(member.row for member in group.members_for_run_rows(subset.rows))
        group = group.begin(merge_group_record.Step.GATING)
        self.assertEqual(group.subset_id, f"{group.group_id}/s3")
        self.assertGreater(len(active), 0)
        self.assertLess(len(active), 3)
        return group, active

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
            state(group, view, running=True, line=line({}, "", 0)),
            state(held, view, running=False, line=line(stops, "", 0)),
            state(group, view, running=False, line=line(stops, "linus x", 63)),
            state(group, view, running=False, line=line({group.group_id: {**result, "detail": "copy refused"}}, "", 0)),
            state(group, view, running=False, line=line({group.group_id: {**result, "step": "run"}}, "", 0)),
            state(group, view, running=False, line=line({}, "linus x", 63)),
            state(group, view, running=False, line=line({}, "", 63)),
            state(group, view, running=False, line=line({}, "", 0))], [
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

    def running_bisect_reading(self, group: merge_group_record.GroupRecord,
                               active: tuple[land_queue.BatchCommit, ...]) -> tuple[admission_records.QueueRead,
                                                                                   admission_records.ItemRecord]:
        inputs = reservation_reading().explanation.decided_from
        step, = inputs.running
        member = next(member for member in group.members if member.row == active[0])
        member_item = admission_records.ItemRecord(member.item.rsplit("/", 1)[-1], "SUBMITTED")
        inputs = replace(inputs, running=(replace(step, item=member_item),))
        return gate.queue_read_from(inputs, admission_policy_fixture()), member_item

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

    def _check_item_rows(self, *, old_record: bool) -> None:
        submitted = admission_records.ItemRecord("L2467", "SUBMITTED")
        delivery = admission_records.ItemRecord("L2468", "DELIVERY_RECORD")
        phase = admission_records.ItemRecord("L2469", "PHASE")
        standing = admission_records.ItemRecord("L2470", "STANDING")

        initial = reservation_reading()
        inputs = initial.explanation.decided_from
        running, = inputs.running
        assert isinstance(running.run, LiveBuildRun)
        reading = gate.queue_read_from(replace(inputs, running=(replace(running, item=submitted),)),
                                       admission_policy_fixture())
        reading = with_wait_reason(reading, admission_records.ReadyForAdmission())
        waiting, = reading.view.waiting
        local = replace(reading, view=replace(reading.view, waiting=(replace(waiting, item=delivery),)))
        cloud = cloud_reading(local)
        cloud_running, cloud_waiting = cloud.cloud
        cloud = replace(cloud, cloud=(replace(cloud_running, identity=replace(cloud_running.identity, item=phase)),
                                     replace(cloud_waiting, identity=replace(cloud_waiting.identity, item=standing))))
        reply = wire.encode_reply(wire.ViewReply(cloud))
        if old_record:
            def remove_item(record: dict[str, object]) -> dict[str, object]:
                if record.get("kind") in ("RunningStep", "WaitingStep", "Identity"):
                    _ = record.pop("item", None)
                return record

            reply = json.dumps(cast(object, json.loads(reply, object_hook=remove_item)))
        directory = self.root / "buildlog/admission"
        directory.mkdir(parents=True)
        queue_snapshot.write_view_snapshot(directory, inputs.now, inputs.now + 30, reply.encode())
        page = memory_feed.reading()
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        running_rows = cast(list[dict[str, object]], payload["walk"])
        waiting_rows = cast(list[dict[str, object]], payload["waiters"])
        for pid, expected, rows in ((running.run.pid, submitted, running_rows), (waiting.pid, delivery, waiting_rows),
                                    (cloud_running.owner.pid, phase, running_rows),
                                    (cloud_waiting.owner.pid, standing, waiting_rows)):
            with self.subTest(pid=pid, old_record=old_record):
                row, = [row for row in rows if row["pid"] == pid]
                item = admission_records.MISSING_ITEM if old_record else expected
                self.assertEqual(row["item"], {"kind": "ItemRecord", **item.payload()})

    def caller_selection_page(self, *, stored_caller: str | None = None,
                              reservation_caller: str = "") -> memory_feed.MemoryPage:
        """Decode work rows with both usable and unusable names."""
        initial = with_wait_reason(reservation_reading(), admission_records.ReadyForAdmission())
        inputs = initial.explanation.decided_from
        now = inputs.now
        worker = staff.StaffRow(staff.StaffId("fixed-worker"), "worker", "held caller", staff.StaffRoot(),
                                current_session=staff.StaffId("new-worker-session"))
        absent = admission_records.EndedStepFactNotRecorded()
        facts = admission_records.EndedStepFacts("gate", admission_records.PackageNotRecorded(),
                                                  absent, absent, worker.id, caller_name="$CALLER")
        retained = admission_records.BetweenStepsSlot(LiveBuildRun(301, "301", now - 5), "retained",
                                                      admission_records.GIB, now + 10, facts)
        continued = replace(retained, run=LiveBuildRun(302, "302", now - 5), reservation="continued",
                            identity=replace(facts, staff_id=admission_records.NoEndedStepStaff()))
        ci = replace(inputs.running[0], ci_runner="hana-linux-2", session_name="—")
        local = replace(initial.view.waiting[0], session_name="recorded local", step="gate")
        members = staff.StaffSnapshot((worker,))
        reservations = inputs.reservations
        if stored_caller is not None:
            runner = staff.StaffRow(staff.StaffId("runner"), "showrunner", "fixture showrunner", staff.StaffRoot(),
                                    current_session=staff.StaffId("runner-session"))
            director = staff.StaffRow(staff.StaffId("director"), "unit", "fixture unit", staff.ReportsTo(runner.id),
                                      current_session=staff.StaffId("director-session"))
            worker = replace(worker, name="staff member", parent=staff.ReportsTo(director.id))
            members = staff.StaffSnapshot((runner, director, worker))
            local = replace(local, session_id=worker.current_session, session_name=stored_caller)
            retained = replace(retained, reservation="step", identity=replace(facts, caller_name=stored_caller))
            reservations = tuple({**row, "session_name": reservation_caller} for row in inputs.reservations)
        reading = gate.queue_read_from(replace(inputs, running=(ci,), reservations=reservations,
            slots=(retained, admission_records.ContinuationSlot(continued, "next"))), admission_policy_fixture())
        cloud = cloud_reading(replace(reading, view=replace(reading.view, waiting=(local,))))
        cloud = replace(cloud, cloud=tuple(replace(row, identity=replace(
            row.identity, name="recorded cloud", step="gate")) for row in cloud.cloud))
        running_cloud, waiting_cloud = cloud.cloud
        extra_wait = replace(waiting_cloud, owner=wire.Owner(303, "303"), since=now - 30,
                             identity=wire.Identity("slot-session", "recorded slot", "gate", "/private/widget"))
        if stored_caller is not None:
            cloud = replace(cloud, cloud=tuple(replace(row, identity=replace(
                row.identity, session_id=worker.current_session, name=stored_caller, step="nextest")) for row in cloud.cloud))
            extra_wait = replace(extra_wait, identity=replace(
                extra_wait.identity, session_id=worker.current_session, name=stored_caller, step="nextest"))
            running_cloud, waiting_cloud = cloud.cloud
        message = wire.encode_reply(wire.ViewReply(replace(cloud, cloud=(running_cloud, waiting_cloud, extra_wait))))
        mac = queue_view.MacBuild(304, "/private/hana", now - 45, "cargo nextest run --jobs=8", "hana",
                                   queue_view.MacTesting(305), admission_records.GIB)

        def view(_folder: Path) -> queue_snapshot.PublishedView:
            reply = wire.parse_reply(message)
            assert isinstance(reply, wire.ViewReply) and isinstance(reply.reading, wire.CloudQueueRead)
            return fixture_published_view(reply.reading)

        unknown = unit_labels.UnitLabels("$OWNER")
        labels = {session: unknown for session in (local.session_id, *(row.identity.session_id for row in cloud.cloud))}
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", side_effect=view),
              mock.patch.object(unit_labels, "unit_labels_for", return_value=labels),
              mock.patch.object(staff, "snapshot", return_value=members),
              mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(now, (mac,))),
              mock.patch.object(memory_feed, "mac_build_units", return_value={mac.pid: unknown})):
            return memory_feed.reading()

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

    def ram_fixture(self, *, meminfo: bool = True) -> None:
        """Write private slice, program and kernel readings: agents 5 GiB, desktop 1.5 GiB, Chrome 3 GiB, system 1 GiB.

        The kernel parts are zram 3 GiB, structures 2 GiB and counters 1 GiB; 1 GiB has no counter.
        """
        gib = admission_records.GIB
        user = self.root / "user"
        write_user_slices(user)
        for folder, anonymous in ((user / "app.slice" / "app-com.google.Chrome-41.scope", 2 * gib),
                                  (user / "app.slice" / "app-google\\x2dchrome@0f.service", gib),
                                  (self.root / "cgroup" / "system.slice", gib)):
            folder.mkdir(parents=True, exist_ok=True)
            _ = (folder / "memory.stat").write_text(f"anon {anonymous}\nshmem 0\n")
        fields = {"MemTotal": 64 * gib, "MemFree": 10 * gib, "MemAvailable": 20 * gib, "Buffers": gib,
                  "Cached": 12 * gib, "Shmem": gib, "KReclaimable": 2 * gib, "SUnreclaim": gib,
                  "KernelStack": gib // 4, "PageTables": gib * 3 // 4, "SecPageTables": 0, "Percpu": gib // 4,
                  "VmallocUsed": gib // 2, "Active(anon)": 10 * gib, "Inactive(anon)": 10 * gib, "Active(file)": 6 * gib,
                  "Inactive(file)": 19 * gib, "Unevictable": 0}
        zram = self.root / "sys" / "block" / "zram0"
        zram.mkdir(parents=True, exist_ok=True)
        _ = (zram / "mm_stat").write_text(f"{9 * gib} {2 * gib} {3 * gib} 0 {3 * gib} 0 0 0 0\n")
        _ = (self.root / "proc" / "vmstat").write_text(f"nr_free_pages 1\nnr_memmap_pages {gib // 2 // os.sysconf('SC_PAGE_SIZE')}\n")
        if not meminfo:
            fields = {"MemTotal": 64 * gib}
        _ = (self.root / "proc" / "meminfo").write_text("".join(f"{name}: {amount // 1024} kB\n" for name, amount in fields.items()))

    @staticmethod
    def fixture_room(available: int) -> admission_records.MemoryRoom:
        gib = admission_records.GIB
        signed = available - 4 * gib - 6 * gib - 2 * gib
        return admission_records.MemoryRoom(available, 4 * gib, gib, 6 * gib, signed,
                                            (), total=64 * gib, ci_use=2 * gib, agent_swap_demand=2 * gib)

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

    def tool_process(self, pid: int, command: str, kib: int, *, parent: int = 1,
                     children: tuple[int, ...] = (), shared_kib: int = 0) -> Path:
        proc = self.root / "proc"
        write_process(proc, pid, kib * 1024, parent=parent)
        process = proc / str(pid)
        _ = (process / "cmdline").write_bytes(command.encode().replace(b" ", b"\0") + b"\0")
        _ = (process / "status").write_text(
            f"VmRSS: {kib + 2 * shared_kib} kB\nRssAnon: {kib} kB\nRssShmem: {2 * shared_kib} kB\n")
        _ = (process / "smaps_rollup").write_text(f"Pss_Anon: {kib} kB\nPss_Shmem: {shared_kib} kB\n")
        task = process / "task" / str(pid)
        task.mkdir(parents=True, exist_ok=True)
        _ = (task / "children").write_text(" ".join(map(str, children)))
        return process

    def tool_scope_unit(self, scope: Path, command: str) -> Path:
        unit = self.root / "runtime" / "systemd" / "transient" / scope.name
        unit.parent.mkdir(parents=True, exist_ok=True)
        _ = unit.write_text(f"[Scope]\nDescription=[systemd-run] {command}\n")
        return unit

    def tool_split(self, *waiting: int) -> memory_feed.BuildToolRam:
        waiters: list[admission_records.RankedWaiter] = [
            {"pid": pid, "start_time": str(pid), "need": 1024, "since": 0, "order": admission_records.NormalOrder()}
            for pid in waiting]
        with (mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root / "runtime")}),
              mock.patch.object(memory_feed, "PROC", self.root / "proc"),
              mock.patch.object(memory_feed, "CGROUP", self.root),
              mock.patch.object(gate, "builds_slice_cgroup", return_value=self.root / "builds.slice")):
            return memory_feed.build_tool_ram((), 0, waiters)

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


class PageTextTests(unittest.TestCase):
    def test_the_builds_page_shows_a_list_item_only_in_the_studio_item_overlay(self) -> None:
        """dwight 12-10 (List 2626): one item overlay, the Studio's own; the Builds page holds no copy of it."""
        document = memory_feed.page_document(0)
        self.assertEqual(document.count(page_frame.STUDIO_CARD_HOST), 1)
        own = document.replace(page_frame.STUDIO_CARD_HOST, "")
        for overlay_part in ("data-list-review-dialog", "data-list-linked-overlay", "list-review-heading",
                             "showListCard", "data-list-card-only"):
            self.assertNotIn(overlay_part, own)

    def test_the_builds_template_has_no_local_item_overlay(self) -> None:
        template = PAGE_SOURCE.read_text(encoding="utf-8")
        overlay = r"review-bug-dialog|studio-card-host|studio-item-dialog|(?:builds-)?item-(?:overlay|modal|dialog)"
        self.assertNotRegex(template, rf"(?i)<iframe\b|(?<![\w-])(?:{overlay})\b")

    def test_aws_run_row_shows_the_gpu_bundle_transfer_estimate_next_to_cost(self) -> None:
        html = Path(memory_feed.__file__).with_name("memory_live.html").read_text(encoding="utf-8")
        renderer = html[html.index("const AWS_DAY_MS ="):html.index("function awsRunGroups(")]
        escape = html[html.index("function esc(s)"):html.index("const consoleHidden =")]
        script = renderer + escape + """

const roleLabel = (_role, label) => label;
const runs = JSON.parse(process.argv[1]);
process.stdout.write(awsRunTable(runs, false, [], false));
"""
        home = {"start": AWS_COST_TIME, "kind": "gate", "job": None, "unit": None, "region": "us-east-2",
                "zone": None, "machine": "g6.2xlarge", "mode": "Spot", "seconds": 120, "cost_usd": "0.12"}
        remote = {**home, "region": "eu-south-2",
                  "gpu_bundle_transfer_estimate": {"size_bytes": 10_000_000_000, "usd": "0.20"}}
        result = subprocess.run([node_executable(), "-e", script, json.dumps([remote, home])],
            text=True, capture_output=True, check=False, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('<td class="num">$0.12<span class="aws-dim aws-hint">Transfer estimate $0.20</span></td>',
                      result.stdout)
        self.assertIn('<td class="num">$0.12</td>', result.stdout)
        self.assertEqual(result.stdout.count('Transfer estimate'), 1)

    def test_the_page_and_its_fixtures_use_only_configured_job_names(self) -> None:
        # bob, 2026-11-23 12:59: job names come from config/build_steps.conf (names.gate=gate), so no file shows the retired name.
        retired = " ".join(("merge", "gate"))
        folder = Path(__file__).resolve().parent
        for name in ("memory_live.html", "builds_page_real_rows.json", "memory_page_proof.mjs",
                     "test_memory_feed.py", "test_memory_hover.py", "test_queue_view.py"):
            with self.subTest(file=name):
                self.assertNotIn(retired, (folder / name).read_text(encoding="utf-8").lower())


KILL_CELLS = ("A1", "A2", "A3", "B1", "B2", "B3", "B3-no-offer", "C1", "C2", "C3", "D1", "D2", "D2-retry", "D3",
              "U1", "U2")


def debugger_answers(port: int) -> bool:
    """Return whether a Chrome debugger still accepts connections on the port."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def end_with_this_thread() -> Callable[[], None]:
    """Return a fork hook that ends the child with SIGKILL when the thread that starts it ends.

    PR_SET_PDEATHSIG follows the starting thread, so the caller starts the child from the main thread.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    parent = os.getpid()

    def set_death_signal() -> None:
        # A parent that died before prctl already gave the child to another process; the child ends at once.
        if cast(int, libc.prctl(1, signal.SIGKILL, 0, 0, 0)) != 0 or os.getppid() != parent:
            os._exit(1)

    return set_death_signal


def shared_chrome_debugger(case: type[unittest.TestCase]) -> str:
    """Start one headless Chrome for the class and return its debugger address. Each proof opens its own tab.

    Chrome lives no longer than the test process: it stays in the test's process group, so a group stop
    reaches it, and its parent death signal ends it when the test process dies. Its folders stay under
    the run's TMPDIR, so a stopped run leaves nothing outside its own folder. Only its sockets use the
    short browser socket folder, which the next sweep removes after a stopped run.
    """
    names = ("google-chrome-stable", "google-chrome", "chromium")
    executable = os.environ.get("CHROME") or next((found for name in names if (found := shutil.which(name))), "")
    if not executable:
        raise AssertionError("No Chrome browser found. Set CHROME or put google-chrome-stable, google-chrome, or chromium on PATH.")
    profile = Path(case.enterClassContext(tempfile.TemporaryDirectory(prefix="builds-page-chrome-")))
    environment = case.enterClassContext(browser_socket_environment())
    chrome = subprocess.Popen([executable, "--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                               "--no-first-run", "--disable-extensions", "--disable-background-networking",
                               "--remote-debugging-port=0", f"--user-data-dir={profile / 'profile'}", "about:blank"],
                              env=environment, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                              preexec_fn=end_with_this_thread() if sys.platform == "linux" else None)
    errors: IO[str] | None = chrome.stderr
    assert errors is not None
    case.addClassCleanup(errors.close)
    output: list[str] = []
    for line in errors:
        output.append(line)
        if match := re.search(r"DevTools listening on (ws://\S+)", line):
            break
    else:
        _ = chrome.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        raise AssertionError("Chrome closed before its debugger started.\n" + "".join(output))
    # Read the rest of stderr until Chrome exits, so a full pipe never blocks Chrome.
    drain = threading.Thread(target=errors.read, daemon=True)
    drain.start()
    case.addClassCleanup(drain.join, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
    case.addClassCleanup(chrome.wait, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
    case.addClassCleanup(chrome.terminate)
    return match[1]


class BuildsMergeGroupTests(unittest.TestCase):
    def evaluate(self, browser: Chrome, expression: str) -> object:
        result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                 "returnByValue": True}, browser.session)
        self.assertNotIn("exceptionDetails", result)
        return cast(dict[str, object], result["result"]).get("value")

    def merge_group_browser(self, *, handoff: bool = False, finish: bool = False,
                            shared_commit: bool = False) -> Chrome:
        browser = shared_chrome(self)
        fixture = MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        group = fixture.merge_group_fixture(keeper="fixture-producer", shared_commit=shared_commit, queued=handoff)
        feeds: list[_MergeFeedRows] = []
        idle = captured_reading() if handoff else None
        if idle is not None:
            feeds.append(fixture.feed_json(idle))
        if shared_commit:
            group = group.begin(merge_group_record.Step.GATING)
            active = tuple(member.row for member in group.members)
        else:
            group, active = fixture.running_bisect_fixture(group=group)
        reading, _ = fixture.running_bisect_reading(group, active)
        reading = with_wait_reason(reading, admission_records.ReadyForAdmission())
        waiting = tuple(replace(row, item=admission_records.ItemRecord("L2470", "SUBMITTED")) for row in reading.view.waiting)
        reading = replace(reading, view=replace(reading.view, waiting=waiting))
        decode = None
        if finish:
            fixture.seed_merge_archive(group, 30)
            decode = self.enterContext(mock.patch.object(merge_group_record, "_read",
                wraps=merge_group_record._read))  # pyright: ignore[reportPrivateUsage]
        if idle is not None:
            feeds.append(fixture.merge_group_feed(group, idle, group_id=group.group_id))
        feeds.append(fixture.merge_group_feed(group, reading, group_id=group.group_id))
        if decode is not None:
            for member, outcome in zip(group.members, (merge_bisect.Outcome.MERGED, merge_bisect.Outcome.SENT_BACK,
                                                        merge_bisect.Outcome.MERGED), strict=True):
                group = group.set_outcome(member.row, outcome)
            group = group.update(failure_items=tuple(merge_group_record.FailureItem(key, "L2501")
                                                     for key in group.missing_final_failure_items))
            _ = group.close()
            # The browser can miss the first refresh after the group finishes.
            _ = fixture.feed_json(captured_reading())
            feeds.append(fixture.feed_json(captured_reading()))
            paths = [cast(Path, call.args[0]) for call in decode.call_args_list]
            archived_reads = [path.stem for path in paths if path.parent.name == "done"]
            self.assertEqual(archived_reads, [group.group_id])
        source = memory_feed.page_document(3600)
        setup = "<script>const fixtureReadings = " + json.dumps(feeds).replace("<", "\\u003c") + ";" + """
          let fixtureReading = fixtureReadings[0];
          window.fetch = async url => String(url) === 'memory.json' ? Response.json(fixtureReading) : new Response('', {status:404});
          const studioCalls = [];
          let studioReturn;
          window.studioCard = {
            prepare() { studioCalls.push(['prepare']); },
            release() { studioCalls.push(['release']); },
            open(item, returnTo) { studioCalls.push(['open', item]); studioReturn = returnTo; }
          };
        </script>"""
        path = fixture.root / "builds.html"
        _ = path.write_text(source.replace("<head>", "<head>" + setup, 1), encoding="utf-8")
        browser.navigate(path.as_uri())
        self.assertEqual(self.evaluate(browser, """(async () => {
          await pageRefresh.refresh(true);
          return document.querySelector('#walk table') !== null;
        })()"""), True)
        return browser

    def press_escape(self, browser: Chrome) -> None:
        for event in ("rawKeyDown", "keyUp"):
            _ = browser.command("Input.dispatchKeyEvent", {"type": event, "key": "Escape", "code": "Escape",
                                "windowsVirtualKeyCode": 27}, browser.session)

    def test_the_merge_change_list_retains_focus_on_refresh_and_closes_on_escape(self) -> None:
        browser = self.merge_group_browser()
        self.assertEqual(self.evaluate(browser, """(() => {
          const icon = document.querySelector('#walk .merge-group-icon');
          if (!icon) return null;
          icon.focus();
          icon.click();
          const dialog = document.getElementById(icon.getAttribute('aria-controls'));
          return [dialog.open, dialog.querySelector('h2').textContent,
            dialog.querySelector('#merge-group-round:not([hidden])')?.textContent,
            dialog.querySelector('#merge-group-context').textContent.includes('Round 1 tested all 3 changes and failed.'),
            [...dialog.querySelectorAll('th')].map(cell => cell.textContent.trim()),
            [...dialog.querySelectorAll('tbody tr')].map(row => [...row.cells].map(cell => cell.textContent.trim()))];
        })()"""), [True, "Merge group: 3 changes", "Bisect round 3: this test has 2 of 3 changes.", True,
                    ["Item", "Description", "State"], [["L2467", "Change alpha", "In this test"],
                    ["L2468", "Change beta", "In this test"],
                    ["L2469", "Change gamma", "Waits for the next round"]]])
        self.assertEqual(self.evaluate(browser, """(async () => {
          const dialog = document.querySelector('#merge-group-dialog');
          const link = dialog.querySelector('tbody a');
          link.focus();
          fixtureReading.read_at += 1;
          const group = fixtureReading.walk.find(row => row.merge_group).merge_group;
          group.members[0].title = 'Updated change';
          group.members[2].outcome = 'merged';
          group.merged += 1;
          group.pending -= 1;
          await pageRefresh.refresh(true);
          const row = dialog.querySelector('tbody tr');
          return [dialog.open, row.cells[1].textContent, !link.isConnected,
            document.activeElement === row.querySelector('a'), dialog.querySelector('tbody tr:last-child td:last-child').textContent];
        })()"""), [True, "Updated change", True, True, "Merged"])
        self.press_escape(browser)
        self.assertEqual(self.evaluate(browser, """[
          document.querySelector('#merge-group-dialog').open,
          document.activeElement === document.querySelector('#walk .merge-group-icon'),
          studioCalls
        ]"""), [False, True, [["prepare"], ["release"]]])

    def test_the_merge_icon_shows_the_merge_group_hover(self) -> None:
        browser = self.merge_group_browser()
        center = cast(list[float], self.evaluate(browser, """(() => {
          const icon = document.querySelector('#walk .merge-group-icon');
          icon.scrollIntoView({block: 'center'});
          const box = icon.getBoundingClientRect();
          return [box.x + box.width / 2, box.y + box.height / 2];
        })()"""))
        _ = browser.command("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": center[0], "y": center[1]},
                            browser.session)
        self.assertEqual(self.evaluate(browser, """(() => {
          const icon = document.querySelector('#walk .merge-group-icon');
          const tip = document.getElementById('tip');
          return [icon.dataset.tip.startsWith('merge:row:'), tip.classList.contains('on'),
            tip.textContent.trim().startsWith('Merge group for the tools in ~/.claude'),
            tip.textContent.includes('Test run 3 runs now. It tests 2 of the 3 waiting changes to find the change that fails.')];
        })()"""), [True, True, True, True])

    def test_the_merge_group_hover_has_one_form_for_each_state(self) -> None:
        browser = self.merge_group_browser()
        self.assertEqual(self.evaluate(browser, """(() => {
          const group = {id: "g", repository: "the tools in ~/.claude", runner: "linus", changes: 63, units: 9,
            merged: 25, sent_back: 1, pending: 37, since: 1000, waiting: false, round: 52,
            now: "Test run 52 runs now. It tests main with none of the waiting changes."};
          const rows = value => mergeGroupFields(value, 1000 + 7260).map(line => [line.label, line.value]);
          return [rows(group), rows({...group, units: 1, waiting: true, now: "waits for the merge unit to start test run 53"}),
            mergeGroupLabel(group)];
        })()"""), [
            [["Merge group for the tools in ~/.claude", ""],
             ["Changes", "63 from 9 units"], ["Merged", "25"], ["Sent back", "1"], ["Waiting", "37"],
             ["Started", "2h 1m ago"], ["", "Test run 52 runs now. It tests main with none of the waiting changes."]],
            [["Merge group for the tools in ~/.claude", ""],
             ["Changes", "63 from 1 unit"], ["Merged", "25"], ["Sent back", "1"], ["Waiting", "37"],
             ["Started", "2h 1m ago"], ["Last test run", "52"], ["", "Waits for the merge unit to start test run 53"]],
            "Merge group: 63 changes"])

    def test_a_waiting_merge_group_row_shows_one_short_line(self) -> None:
        browser = self.merge_group_browser()
        self.assertEqual(self.evaluate(browser, """(async () => {
          const group = {...fixtureReading.walk.find(row => row.merge_group).merge_group, id: "g-waiting", changes: 63,
            merged: 34, sent_back: 0, pending: 29, active: 0, waiting: true, part: "preparing", hold: "", round: 52,
            since: fixtureReading.read_at - 90000, now: "stopped, because the copy to the Mac failed at the last step"};
          const state = group.now;
          const row = {...fixtureReading.waiters[0], key: "land-group:g-waiting", place: 0,
            name: "Merge group: 63 changes", unit: "natemerge", showrunner: "linus", pid: 0, need: 0,
            title: {unit: "", step: "Merge group: 63 changes"},
            since: fixtureReading.read_at - 90000, reason: state, why: state, merge_group: group};
          fixtureReading.waiters = [row];
          fixtureReading.read_at += 1;
          await pageRefresh.refresh(true);
          const label = document.querySelector('.wrow[data-tip="wait:land-group:g-waiting"]');
          return [label.textContent.trim(), label.querySelector('[data-inline-wait-reason]') === null,
            tooltipRows("wait:land-group:g-waiting", fixtureReading).map(line => [line.label, line.value]).slice(-3)];
        })()"""), ["natemergelinus", True,
                   [["Started", "1d 1h ago"], ["Last test run", "52"],
                    ["", "Stopped, because the copy to the Mac failed at the last step"]]])


    def test_refresh_keeps_focus_on_the_member_when_two_changes_share_a_commit(self) -> None:
        browser = self.merge_group_browser(shared_commit=True)
        self.assertEqual(self.evaluate(browser, """(async () => {
          const group = fixtureReading.walk.find(row => row.merge_group).merge_group;
          document.querySelector('#walk .merge-group-icon').click();
          const links = () => [...document.querySelectorAll('#merge-group-members a')];
          const second = links()[1];
          second.focus();
          group.members[1].title = 'Updated second change';
          fixtureReading.read_at += 1;
          await pageRefresh.refresh(true);
          return [group.members[0].commit === group.members[1].commit,
            !second.isConnected, document.activeElement === links()[1]];
        })()"""), [True, True, True])

    def test_group_completion_preserves_final_outcomes_and_focus(self) -> None:
        for during_item in (False, True):
            with self.subTest(during_item=during_item):
                browser = self.merge_group_browser(finish=True)
                self.assertEqual(self.evaluate(browser, f"""(async () => {{
                  const duringItem = {json.dumps(during_item)};
                  document.querySelector('#walk .merge-group-icon').click();
                  const dialog = document.querySelector('#merge-group-dialog');
                  const link = () => dialog.querySelector('tbody tr:nth-child(2) a');
                  link().focus();
                  if (duringItem) link().click();
                  const reading = fixtureReadings[1];
                  reading.read_at = fixtureReading.read_at + 1;
                  fixtureReading = reading;
                  await pageRefresh.refresh(true);
                  if (duringItem) {{
                    studioReturn.focus();
                    return [dialog.open, document.activeElement === document.querySelector('#walk-title')];
                  }}
                  return [dialog.open, document.activeElement === link(),
                    [...dialog.querySelectorAll('tbody tr')].map(row => row.cells[2].textContent)];
                }})()"""), [False, True] if during_item else [True, True, ["Merged", "Sent back", "Merged"]])
                if not during_item:
                    self.press_escape(browser)
                self.assertEqual(self.evaluate(browser, """[
                  document.querySelector('#merge-group-dialog').open,
                  document.activeElement === document.querySelector('#walk-title')
                ]"""), [False, True])
        with self.subTest(outcomes_available=False):
            browser = self.merge_group_browser()
            self.assertEqual(self.evaluate(browser, """(async () => {
              const icon = document.querySelector('#walk .merge-group-icon');
              const key = icon.closest('tr').dataset.tip;
              icon.click();
              const dialog = document.querySelector('#merge-group-dialog');
              dialog.querySelector('tbody a').click();
              fixtureReading.walk[0].queued = true;
              for (const row of [...fixtureReading.walk, ...fixtureReading.waiters]) delete row.merge_group;
              fixtureReading.read_at += 1;
              await pageRefresh.refresh(true);
              studioReturn.focus();
              const row = document.querySelector(`#walk tr[data-tip="${CSS.escape(key)}"]`);
              const returnedToRow = row !== null && document.activeElement === row;
              fixtureReading.walk = [];
              fixtureReading.read_at += 1;
              await pageRefresh.refresh(true);
              return [dialog.open, returnedToRow, document.activeElement === document.querySelector('#walk-title')];
            })()"""), [False, True, True])

    def test_clicking_a_merge_member_passes_its_list_key_to_the_shared_item_host(self) -> None:
        browser = self.merge_group_browser()
        self.assertEqual(self.evaluate(browser, """(async () => {
          const icon = document.querySelector('#walk .merge-group-icon');
          if (!icon) return null;
          const queueRow = icon.closest('tr');
          icon.click();
          const dialog = document.querySelector('#merge-group-dialog');
          dialog.querySelector('tbody tr:nth-child(2) td:nth-child(2)').click();
          if (!studioReturn) return [dialog.open, studioCalls];
          document.activeElement.blur();
          fixtureReading.read_at += 1;
          await pageRefresh.refresh(true);
          studioReturn.focus();
          return [dialog.open, studioCalls, !queueRow.isConnected,
            document.activeElement === document.querySelector('#walk .merge-group-icon')];
        })()"""), [False, [["prepare"], ["open", "fixture-producer/L2468"], ["release"]], True, True])

    def test_the_merge_change_fallback_opens_the_list_item_in_studio(self) -> None:
        browser = self.merge_group_browser()
        target = item_links.ItemLinkTarget("fixture-producer", 2467, "Change alpha", closed=False)
        markup = item_links.link_html("L2467", lambda _number: target, item_links.ItemLinkLocation.STUDIO_PAGE)
        expected = unescape(markup.split(' href="', 1)[1].split('"', 1)[0])
        self.assertEqual(self.evaluate(browser, """(() => {
          window.studioCard = undefined;
          document.querySelector('#walk .merge-group-icon').click();
          const dialog = document.querySelector('#merge-group-dialog');
          let navigation;
          document.addEventListener('click', event => {
            if (event.target.matches('a[target="_top"]')) {
              navigation = event.target.getAttribute('href');
              event.preventDefault();
            }
          });
          const row = dialog.querySelector('tbody tr');
          const href = row.querySelector('a').getAttribute('href');
          row.cells[1].click();
          return [href, navigation, dialog.open];
        })()"""), [expected, expected, False])

    def test_the_open_change_list_follows_the_group_from_claim_to_running_step(self) -> None:
        browser = self.merge_group_browser(handoff=True)
        self.assertEqual(self.evaluate(browser, """(async () => {
          const button = () => document.querySelector('#walk .merge-group-icon');
          const rowKey = () => button()?.closest('tr').dataset.tip.split(':')[0];
          const dialog = document.querySelector('#merge-group-dialog');
          const initial = rowKey();
          button()?.click();
          const results = [initial];
          for (const reading of fixtureReadings.slice(1)) {
            reading.read_at = fixtureReading.read_at + 1;
            fixtureReading = reading;
            await pageRefresh.refresh(true);
            results.push([rowKey(), dialog.open,
              dialog.querySelector('#merge-group-context').textContent.includes('starts')]);
          }
          return results;
        })()"""), ["wait", ["wait", True, True], ["row", True, False]])
        self.press_escape(browser)
        self.assertEqual(self.evaluate(browser, """[
          document.querySelector('#merge-group-dialog').open,
          document.activeElement === document.querySelector('#walk tr[data-tip^="row:"] .merge-group-icon')
        ]"""), [False, True])

    def test_build_rows_show_the_merge_icon_without_item_numbers_or_an_item_column(self) -> None:
        browser = self.merge_group_browser()
        self.assertEqual(self.evaluate(browser, r"""(() => {
          const queue = document.querySelector('#walk');
          return [queue.querySelector('.merge-group-icon')?.textContent.trim(),
            [...queue.querySelectorAll('th')].some(cell => cell.textContent.trim() === 'Item'),
            /\bL(?:2467|2468|2469|2470)\b/.test(queue.innerText),
            !!queue.querySelector('tr[data-tip^="wait:"]')];
        })()"""), ["3", False, False, True])


class BuildsPageProofTests(unittest.TestCase):
    kill_cell_results: ClassVar[dict[str, str] | None] = None
    chrome_debugger: ClassVar[str] = ""

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.chrome_debugger = shared_chrome_debugger(cls)

    def test_only_a_nightly_lease_selects_all_page_proof_views(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory) / "checkout"
            checkout.mkdir()
            lease = build_folders.lease_path(checkout)
            self.assertFalse(needs_all_page_proof_views(checkout))
            _ = lease.write_text(json.dumps({"work": "test-all"}), encoding="utf-8")
            self.assertFalse(needs_all_page_proof_views(checkout))
            _ = lease.write_text(json.dumps({"work": "test-nightly"}), encoding="utf-8")
            self.assertTrue(needs_all_page_proof_views(checkout))

    def run_page_proof(self, *, gate: bool, mode: str | None = None,
                       kill_cell: str = "") -> tuple[Path, dict[str, object]]:
        source = Path(__file__).resolve()
        executable = node_executable()
        proof = source.with_name("memory_page_proof.mjs")
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="builds-page-proof-")))
        command = [executable, str(proof), *(["--gate"] if gate else []), str(directory)]
        if mode is not None:
            command.append(mode)
        if kill_cell:
            command.append(kill_cell)
        environment = {**os.environ, "PYTHON": sys.executable, "PAGE_PROOF_FIXTURE": str(page_proof_fixture()),
                       "CHROME_DEBUGGER": self.chrome_debugger}
        for setting in ("MEMORY_PAGE_SHOT", "SWAP_BEFORE_PAGE", "STEADY_BASELINE"):
            _ = environment.pop(setting, None)
        write_private_build_roots(directory / "build_folders.conf", directory, FIXTURE_MACHINE)
        _ = write_config_fixture(directory / "review_links.conf")
        _ = write_config_fixture(directory / "user_zone.conf")
        try:
            result = run_process_group(command,
                env={**environment, "CONF_DIR": str(directory), "TMPDIR": str(directory)},
                timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        except subprocess.TimeoutExpired as stopped:
            # The proof names its open DevTools requests on the guard's stop; the failure keeps that text.
            self.fail(f"{stopped}\n{stopped.stdout or ''}{stopped.stderr or ''}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        verdict = cast(dict[str, object], json.loads(result.stdout.splitlines()[-1]))
        self.assertIs(verdict.get("pass"), True)
        return directory, verdict

    def test_builds_page_renders_the_queue_and_tooltips_in_chrome(self) -> None:
        all_views = needs_all_page_proof_views(Path(__file__).resolve().parents[2])
        directory, verdict = self.run_page_proof(gate=not all_views)
        self.assertEqual(verdict.get("views"), 6 if all_views else 1)
        self.assertEqual(list(directory.glob("*.png")), [])
        for report in ("proof.json", "steady-refresh.json"):
            self.assertFalse((directory / report).exists())

    def test_stage_shows_the_next_planned_step(self) -> None:
        _, verdict = self.run_page_proof(gate=True, mode="--step-count-shot")
        self.assertEqual(verdict.get("stage"), "step 2 of 4")

    def test_builds_saves_one_lane_limit_and_disables_cells_without_settings(self) -> None:
        _, verdict = self.run_page_proof(gate=True, mode="--lane-limits")
        self.assertEqual(verdict.get("proof"), "Build limits")

    def test_builds_updates_keep_the_new_item_draft(self) -> None:
        _, verdict = self.run_page_proof(gate=True, mode="--new-item-focus")
        self.assertEqual(verdict.get("proof"), "New item focus")

    def test_builds_cap_refresh_eases_the_chart_and_table(self) -> None:
        _, verdict = self.run_page_proof(gate=True, mode="--cap-motion")
        self.assertEqual(verdict.get("proof"), "Cap motion")

    def test_builds_updates_restore_focus_to_a_replaced_swap_button(self) -> None:
        _, verdict = self.run_page_proof(gate=True, mode="--swap-focus")
        self.assertEqual(verdict.get("proof"), "Swap focus")

    def test_builds_ignores_parent_space_after_focus_moves_to_a_control(self) -> None:
        _, verdict = self.run_page_proof(gate=True, mode="--parent-space")
        self.assertEqual(verdict.get("proof"), "Parent Space")

    def test_builds_shows_the_refusal_after_a_long_queue_drag(self) -> None:
        _, verdict = self.run_page_proof(gate=True, mode="--queue-conflict")
        self.assertEqual(verdict.get("proof"), "Queue conflict")

    def test_both_builds_tables_use_the_same_kill_control(self) -> None:
        directory, verdict = self.run_page_proof(gate=True, mode="--kill-control")
        self.assertEqual(verdict.get("proof"), "Kill control")
        self.assertEqual(list(directory.glob("*.png")), [])

    def test_every_running_test_run_row_with_a_stop_route_shows_kill(self) -> None:
        # The Mac and GPU Verify rows use the same control. CI needs a job cancellation route.
        _, verdict = self.run_page_proof(gate=True, mode="--kill-every-row")
        self.assertEqual(verdict.get("rows"), [["row:every-verify", "Kill this run"], ["row:every-aws", "Kill this run"],
                                               ["row:every-guest", "Kill this run"], ["row:every-gpu", "Kill this run"],
                                               ["row:every-mac", "Kill this run"], ["row:every-ci-linux", None],
                                               ["row:every-ci-mac", None], ["outside:ffff", "Kill this run"]])

    def check_kill_cell(self, cell: str) -> None:
        # One browser checks every Kill cell, each on a fresh page. Each test reads the result of its own cell.
        results = BuildsPageProofTests.kill_cell_results
        if results is None:
            _, verdict = self.run_page_proof(gate=True, mode="--kill-cell", kill_cell=",".join(KILL_CELLS))
            results = cast(dict[str, str], verdict.get("cells"))
            BuildsPageProofTests.kill_cell_results = results
        self.assertEqual(results.get(cell), "pass", results.get(cell))

    def test_failed_kill_read_without_submission_shows_unavailable(self) -> None:
        self.check_kill_cell("A1")

    def test_failed_kill_read_with_open_post_shows_unavailable(self) -> None:
        self.check_kill_cell("A2")

    def test_failed_kill_read_hides_the_submission_error(self) -> None:
        self.check_kill_cell("A3")

    def test_kill_row_with_only_an_offer_shows_the_button(self) -> None:
        self.check_kill_cell("B1")

    def test_first_kill_shows_stopping_before_the_save(self) -> None:
        self.check_kill_cell("B2")

    def test_kill_error_without_a_record_survives_a_redraw(self) -> None:
        self.check_kill_cell("B3")

    def test_kill_strip_shows_the_same_status_as_the_table(self) -> None:
        _, verdict = self.run_page_proof(gate=True, mode="--kill-strip")
        self.assertEqual(verdict.get("cells"), ["B2", "B3", "C1", "C2", "C3", "D1", "D2", "D3"])

    def test_kill_error_without_an_offer_stays_without_a_button(self) -> None:
        self.check_kill_cell("B3-no-offer")

    def test_saved_unconfirmed_kill_without_an_item_shows_the_result(self) -> None:
        self.check_kill_cell("C1")

    def test_kill_retry_with_the_old_record_shows_stopping(self) -> None:
        self.check_kill_cell("C2")

    def test_kill_retry_error_overrides_the_old_record(self) -> None:
        self.check_kill_cell("C3")

    def test_new_saved_kill_without_an_item_shows_the_result(self) -> None:
        self.check_kill_cell("D1")

    def test_new_saved_kill_overrides_a_stalled_post(self) -> None:
        self.check_kill_cell("D2")

    def test_new_unconfirmed_kill_permits_retry_while_the_first_post_is_open(self) -> None:
        self.check_kill_cell("D2-retry")

    def test_new_saved_kill_hides_the_refused_post_error(self) -> None:
        self.check_kill_cell("D3")

    def test_undo_of_a_held_kill_keeps_the_run(self) -> None:
        self.check_kill_cell("U1")

    def test_a_held_kill_leaves_after_the_undo_time(self) -> None:
        self.check_kill_cell("U2")

    def test_gate_flag_keeps_the_queue_rows_proof_mode(self) -> None:
        directory, verdict = self.run_page_proof(gate=True, mode="--queue-rows")
        self.assertIn("rows", verdict)
        self.assertTrue((directory / "after-edge.png").is_file())
        self.assertTrue((directory / "after.png").is_file())

    def test_outside_queue_page_renders_the_command_table(self) -> None:
        directory, verdict = self.run_page_proof(gate=True, mode="--outside-queue")
        self.assertEqual(verdict.get("rows"), 2)
        self.assertTrue((directory / "i390-page-after-dark.png").is_file())


def machine_icons(row: str) -> list[tuple[str, str]]:
    """Return the state and name of each machine in the Machine cell of one rendered table row.

    An icon has the state "run" or "dim" and its name as its accessible name. An unknown machine is text, with no state.
    """
    cell = re.search(r'<td class="machine"(?: colspan="\d+")?>(.*?)</td>', row, flags=re.S)
    assert cell is not None
    machines = cast(list[tuple[str, str, str]], re.findall(
        r'<span class="machine(?: machine-icon (run|dim))?" data-machine="([^"]+)"(?:[^>]* role="img" aria-label="([^"]+)")?>',
        cell.group(1)))
    assert all(label == (name if state else "") for state, name, label in machines), machines
    return [(state, name) for state, name, _ in machines]


def icons_as_names(html: str) -> str:
    """Return the HTML with each machine icon in a line of words replaced by "[name]"."""
    return re.sub(r'<span class="machine machine-icon" data-machine="[^"]+"[^>]* role="img" aria-label="([^"]+)">.*?</span>',
                  r"[\1]", html, flags=re.S)


def write_user_slices(user: Path, *, agents: bool = True, guarantee: str = "2147483648") -> None:
    """Write private session.slice and app-agents.slice readings: 1.5 GiB desktop, 6 GiB agents with 1 GiB inactive cache."""
    gib = admission_records.GIB
    (user / "session.slice").mkdir(parents=True, exist_ok=True)
    _ = (user / "session.slice" / "memory.min").write_text(f"{guarantee}\n")
    _ = (user / "session.slice" / "memory.current").write_text(f"{gib * 3 // 2}\n")
    _ = (user / "session.slice" / "memory.stat").write_text(f"anon {gib * 3 // 2}\nshmem 0\ninactive_file 0\n")
    if agents:
        agents_slice = user / "app.slice" / "app-agents.slice"
        agents_slice.mkdir(parents=True, exist_ok=True)
        _ = (agents_slice / "memory.current").write_text(f"{6 * gib}\n")
        _ = (agents_slice / "memory.stat").write_text(f"anon {5 * gib}\nshmem 0\ninactive_file {gib}\n")
        _ = (agents_slice / "memory.swap.current").write_text(f"{4 * gib}\n")


_page_proof_fixture: list[Path] = []


def page_proof_fixture() -> Path:
    """Build the browser proof fixture once for this module; each proof run copies it."""
    if not _page_proof_fixture:
        folder = Path(tempfile.mkdtemp(prefix="builds-page-fixture-"))
        unittest.addModuleCleanup(shutil.rmtree, folder, ignore_errors=True)
        write_private_build_roots(folder / "build_folders.conf", folder, FIXTURE_MACHINE)
        _ = write_config_fixture(folder / "review_links.conf")
        builder = ("import sys; from pathlib import Path; "
                   "from scripts.build_queue.test_memory_hover import write_page_proof_fixture; "
                   "write_page_proof_fixture(Path(sys.argv[1]))")
        result = subprocess.run([sys.executable, "-c", builder, str(folder)], cwd=Path(__file__).resolve().parents[2],
            env={**os.environ, "HOME": str(folder), "CONF_DIR": str(folder), "HERDR_BIN": "/nonexistent/herdr"},
            capture_output=True, text=True, check=False, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        if result.returncode:
            raise AssertionError("The browser proof fixture failed:\n" + result.stdout + result.stderr)
        _page_proof_fixture.append(folder)
    return _page_proof_fixture[0]


def planned_hold_reading() -> admission_records.QueueRead:
    inputs = captured_reading().explanation.decided_from
    run = LiveBuildRun(101, "retained-run", inputs.now - 240)
    facts = admission_records.EndedStepFacts("test hana", admission_records.PackageNotRecorded(),
        "hana", "/fixture/hana", admission_records.NoEndedStepStaff(), caller_name="queue")
    lifetime = admission_records.PlannedHold(inputs.now - 20, admission_records.StepPlan(1, 4))
    slot = admission_records.BetweenStepsSlot(run, "previous", 10 * admission_records.GIB, lifetime, facts)
    return gate.queue_read_from(replace(inputs, slots=(slot,)), admission_policy_fixture())


def write_browser_fixture(folder: Path) -> None:
    """Publish private feed readings for the browser proof."""
    fixture = MemoryFeedTests()
    fixture.setUp()
    _ = cast(object, fixture.enterContext(mock.patch.dict(os.environ, {"USER_ZONE": "America/New_York"})))
    write_user_slices(fixture.root / "user")
    pressure_missing = memory_feed.PressureNotRecorded("Pressure is unreadable: /private/proc/pressure/memory")
    _ = cast(object, fixture.enterContext(mock.patch.object(memory_feed, "read_stalls",
        return_value={"some": pressure_missing, "full": pressure_missing})))
    try:
        folder.mkdir(parents=True, exist_ok=True)
        configuration = replace(memory_feed.read_configuration(), output_folder=folder)
        memory_feed.publish_page(configuration)
        base = reservation_reading()
        inputs = base.explanation.decided_from
        live = leftover_step(30)
        memory = live.measured
        assert isinstance(memory, admission_records.UnownedSliceMemory)
        activity = memory.activity
        assert isinstance(activity, ScopeProcesses)
        live = replace(live, pid=70, measured=replace(memory,
            activity=replace(activity, run=LiveBuildRun(70, "live", 199_000))))
        compiler = replace(live, pid=80, measured=admission_records.CompilerServiceMemory(admission_records.GIB, pid=80))
        inputs = replace(inputs, now=200_000, running=(*inputs.running, leftover_step(45,
            members=(ScopeProcess(45, "python3"), ScopeProcess(46, "helper"))),
            leftover_step(19 * 60, small=True), leftover_step(2 * 24 * 60, small=True), live, compiler))
        base = gate.queue_read_from(inputs, admission_policy_fixture())
        readings: dict[str, admission_records.QueueRead] = {"good": base}
        readings["step_count"] = planned_hold_reading()
        for name, available, swapped in (("head_memory", 8, 0), ("head_shortfall", 2, 0), ("head_swap_shortfall", 4, 6)):
            held = gate.queue_read_from(replace(inputs, pressure=admission_records.NoPressureHold(),
                host=admission_records.HostMemory(available * admission_records.GIB, 60 * admission_records.GIB,
                    8 * admission_records.GIB, (8 - swapped) * admission_records.GIB,
                    swap_in_window_bytes=swapped * admission_records.GIB)),
                admission_policy_fixture())
            held = with_wait_reason(held, admission_records.NeedsMemory())
            held = replace(held, view=replace(held.view,
                waiting=(replace(held.view.waiting[0], need=20 * admission_records.GIB),)))
            held_room = held.explanation.room
            assert isinstance(held_room, admission_records.MemoryRoom)
            check = admission_records.RoomCheck(20 * admission_records.GIB, held_room.signed_room, False,
                                               basis=admission_records.DoesNotFit())
            head = admission_records.HeadExplanation(held.view.waiting[0], admission_records.NeedSourceNotRecorded(),
                admission_records.AdmissionDecision("hold", 0, 0, 0, 0), check,
                admission_records.FreeCheck(held_room.available, check.need, 0, 0, 0, False), False,
                cause=admission_records.NeedsMemory())
            readings[name] = replace(held, explanation=replace(held.explanation, head=head))
        for name, reason in (
            ("pressure", admission_records.PressureUnavailable("cannot read /private/proc/pressure/memory")),
            ("spacing", admission_records.StartSpacingWait(110)),
            ("cargo_folder", placement.CargoFolderWait()),
            ("head", admission_records.BehindHead("first", 1, "head-session")),
        ):
            readings[name] = with_wait_reason(base, reason)
        _ = (fixture.root / "cloud_gate.conf").write_text(
            "[cloud_gate]\n# range: 5e-324..\nlog_push_s=5\n")
        cloud = cloud_reading(with_wait_reason(base, admission_records.StartSpacingWait(110)))
        readings["cloud"] = cloud
        first = cloud.cloud[0]
        assert isinstance(first.progress, cloud_progress.CloudProgress)
        for name, stage, region, zone in (
            ("cloud_stage", "tools ready", "", ""),
            ("cloud_region", "tests start", "eu-south-2", "eu-south-2a"),
            ("cloud_zone", "", "eu-south-2", "us-east-1b"),
            ("cloud_empty", "", "", ""),
        ):
            readings[name] = replace(cloud, cloud=(replace(first, progress=replace(
                first.progress, stage=stage, region=region, zone=zone)), *cloud.cloud[1:]))
        readings["cloud_zero"] = replace(cloud, cloud=(replace(first,
            progress=replace(first.progress, updated_at=0.0, failed_modules=123456),
            counter=progress_profile.ProgressCounter("modules", 123456, 999999)), *cloud.cloud[1:]))
        room = base.explanation.room
        assert isinstance(room, admission_records.MemoryRoom)
        missing = replace(room.runs[0].memory, use=admission_records.RunUseUnavailable("private memory.stat is missing"))
        missing_room = replace(room, runs=(replace(room.runs[0], memory=missing),))
        readings["missing_cap"] = readings["missing_use"] = replace(
            base, explanation=replace(base.explanation, room=missing_room))
        pages: dict[str, object] = {}
        pages["lane_limits"] = json.loads(memory_feed.page_json(fixture.lane_limits_page()))
        pages["lane_target_switches"] = json.loads(memory_feed.page_json(fixture.lane_limits_page(target_switches=True)))
        pages["lane_limits_gpu_active"] = json.loads(memory_feed.page_json(
            fixture.lane_limits_page(gpu_slots="0", aws_gpu_running=True)))
        pages["lane_limits_mac_unavailable"] = json.loads(memory_feed.page_json(
            fixture.lane_limits_page(mac_rules_unavailable=True)))
        pages["handler_tip"] = json.loads(memory_feed.page_json(fixture.handler_mac_page()))
        pages["handler_tip_unknown"] = json.loads(memory_feed.page_json(
            fixture.owner_machine_page(unit_labels.UnitLabels("director", unit="handler"))))
        pages["handler_tip_same_step"] = json.loads(memory_feed.page_json(fixture.handler_mac_page(
            caller_production="release.service", fixed_kind="worker", fixed_unit="infra", what="handler")))
        pages["handler_tip_compound"] = json.loads(memory_feed.page_json(fixture.handler_mac_page(
            caller_production="release.service · builds", fixed_production="infra")))
        pages["caller_selection"] = json.loads(memory_feed.page_json(fixture.caller_selection_page()))
        reports: dict[str, memory_feed.ReportFile] = {}
        names = read_step_names()
        for version in ("before", "after"):
            named_pages: list[memory_feed.MemoryPage] = []
            # The stored caller names before and after the owner names: a unit, then a showrunner.
            for step, prefix in (("test-affected", "panes"), ("gate", "showrunner")):
                name = names.shown(step) if version == "before" else f"{prefix} {names.shown(step)}"
                named_pages.append(fixture.cloud_owner_page(step, identity=wire.Identity("", name, step, "")))
            comparison = named_pages[0]
            comparison["walk"] = [row for page in named_pages for row in page["walk"] if row.get("kind") == "cloud"]
            comparison["waiters"] = [row for page in named_pages for row in page["waiters"] if row.get("kind") == "cloud"]
            pages[f"owner_names_{version}"] = json.loads(memory_feed.page_json(comparison))
        owner = unit_labels.make_labels("impl", unit_labels.UnderShowrunner("hana", "hana", ""),
                                        unit_labels.UnderDirector("research", "research", ""))
        research_director = staff.StaffRow(staff.StaffId("research"), "unit", "research", staff.StaffRoot(),
                                           current_session=staff.StaffId("research"))
        with mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((research_director,))):
            pages["step_owners"] = json.loads(memory_feed.page_json(fixture.owner_machine_page(owner)))
        cast(dict[str, object], pages["step_owners"])["swap_by"] = fixture.owner_swap_reading(owner).rows
        _ = write_config_fixture(fixture.root / "build_admission.conf", "ci_label=hana CI · {runner} · {job}\n")
        ci_page = fixture.owner_machine_page(owner, ci=True)
        ci_row, = [row for row in ci_page["walk"] if row.get("kind") == "mac-build"]
        ci_waiter = ci_page["waiters"][0]
        ci_waiter["name"] = ci_row["name"]
        ci_waiter["title"] = ci_row["title"]
        ci_waiter["showrunner"] = ci_row.get("showrunner", "")
        ci_waiter["unit"] = ""
        ci_waiter["detail"] = ""
        ci_waiter["ci_label"] = ci_row.get("ci_label", "")
        pages["step_ci"] = json.loads(memory_feed.page_json(ci_page))
        pages["step_unknown"] = json.loads(memory_feed.page_json(fixture.owner_machine_page(
            unit_labels.UnitLabels("unknown", "—", "owner not recorded"))))
        verify_page = fixture.verify_call_page()
        builder = staff.StaffRow(staff.StaffId("builder"), "unit", "builder", staff.StaffRoot(),
                                 current_session=staff.StaffId("builder"))
        builds = staff.StaffRow(staff.StaffId("builds"), "showrunner", "builds", staff.StaffRoot(),
                                current_session=staff.StaffId("builds"))
        hana = staff.StaffRow(staff.StaffId("hana"), "showrunner", "hana", staff.StaffRoot(),
                            current_session=staff.StaffId("hana"))
        units = tuple(staff.StaffRow(staff.StaffId(name), "unit", name, staff.ReportsTo(builds.id),
                                     current_session=staff.StaffId(name))
                      for name in ("queue", "natest", "admin-console"))
        verify_page["staff_names"] = staff_names.StaffNames(staff.StaffSnapshot((builder, builds, hana, *units))).registry()
        verified_waiter, = [row for row in verify_page["waiters"] if "verify" in row]
        builder_unit = memory_feed.StaffUnitName(builder.name)
        verified_waiter["unit"] = builder_unit
        verified_waiter["title"]["unit"] = builder_unit
        verified_waiter["detail"] = builder.name
        verify_page["walk"].extend(row for row in fixture.mac_verify_call_page()["walk"]
                                   if row.get("kind") == "mac-build" and "verify" in row)
        # Give Chrome fixed seven-digit PIDs after the admission checks use the real processes.
        for pid, row in enumerate((*verify_page["walk"], *verify_page["waiters"]), start=4_000_100):
            if "kind" in row and row["kind"] == "mac-unavailable":
                continue
            if isinstance(row["pid"], int):
                row["pid"] = pid
        pages["verify_calls"] = json.loads(memory_feed.page_json(verify_page))
        gpu_page, _ = fixture.remote_verify_kill_page("hana-gpu")
        mac_page, _ = fixture.remote_verify_kill_page("mac")
        gpu_page["walk"].extend(row for row in mac_page["walk"] if row.get("kind") == "mac-build")
        gpu_page.setdefault("staff_names", {}).update(mac_page.get("staff_names", {}))
        ci_inputs = reservation_reading(project="hana").explanation.decided_from
        ci_step = replace(ci_inputs.running[0], ci_runner="hana-linux-2")
        ci_reading = gate.queue_read_from(replace(ci_inputs, running=(ci_step,)), admission_policy_fixture())
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(ci_reading)),
              mock.patch.object(memory_feed, "host_name", return_value="natedev")):
            ci_page = memory_feed.reading(configuration)
        gpu_page["walk"].extend(row for row in ci_page["walk"] if row.get("ci_label"))
        pages["remote_verify_kill"] = json.loads(memory_feed.page_json(gpu_page))
        pages["guest_gate"] = json.loads(memory_feed.page_json(fixture.guest_gate_page(memory_age=2.25, vcpus=8)))
        pages["three_target_gate_wait"] = json.loads(memory_feed.page_json(
            fixture.gate_wait_page(placement.AllowedHost())))
        machine_waits_before, machine_waits_after, machine_waits_empty = fixture.machine_wait_pages()
        pages["machine_waits_before"] = json.loads(memory_feed.page_json(machine_waits_before))
        pages["machine_waits_after"] = json.loads(memory_feed.page_json(machine_waits_after))
        pages["machine_waits_empty"] = json.loads(memory_feed.page_json(machine_waits_empty))
        machine_move_before, machine_move_confirmed = fixture.machine_move_pages()
        pages["machine_move_before"] = json.loads(memory_feed.page_json(machine_move_before))
        pages["machine_move_confirmed"] = json.loads(memory_feed.page_json(machine_move_confirmed))
        pages["aws_slot_wait"] = json.loads(memory_feed.page_json(
            fixture.aws_slot_wait_page(reserve_first=True, include_placement=True)))
        pages["macroute_held"] = json.loads(memory_feed.page_json(fixture.macroute_page(mac_state="hold")))
        pages["macroute_hold_fallback"] = json.loads(memory_feed.page_json(fixture.macroute_page(
            mac_state="free", placement_reason="blocked by fixture owner until released")))
        pages["macroute_other_repository"] = json.loads(memory_feed.page_json(fixture.macroute_page(claim_matches=False)))
        pages["macroute"] = json.loads(memory_feed.page_json(fixture.macroute_page()))
        pages["mac_wait_during_local_pressure"] = json.loads(memory_feed.page_json(
            fixture.mac_wait_during_local_pressure_page()))
        pages["macroute_reason"] = json.loads(memory_feed.page_json(fixture.macroute_page(
            local_reason="it edits the merged checkout on natedev with mend and fmt, and the push goes from there")))
        for name, reading in readings.items():
            with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
                pages[name] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(base)):
            old_cap = memory_feed.reading(configuration)
        old_cap["cap"] = admission_records.CapUnavailable(())
        old_cap["cap_text"] = "Cap unavailable because memory use is unavailable for a running build"
        pages["old_cap"] = json.loads(memory_feed.page_json(old_cap))
        for name, units in (("queued_none", ()), ("queued_one", ("research",)),
                            ("queued_two", ("research", "cables"))):
            with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(queued_reading(base, units))):
                pages[name] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
        readings["priority"] = with_queue_priority(base)
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(readings["priority"])):
            pages["priority_unmatched"] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
        labels = {base.view.running[0].session_id: unit_labels.UnitLabels("fixture", "fixture-production", "research")}
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(readings["priority"])),
              mock.patch.object(unit_labels, "unit_labels_for", return_value=labels)):
            pages["priority"] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
        _ = write_idle_config(fixture.root)
        _ = write_idle_alert(fixture.root / "mac-idle", base.explanation.now)
        live = write_live_mac_state(fixture.root / "mac-state", block=True)
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(base)), \
             mock.patch.object(time, "time", return_value=base.explanation.now), \
             mock.patch.dict(os.environ, {"MAC_TEST_STATE_DIR": str(live)}):
            pages["mac_idle"] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
        (fixture.root / "mac-idle" / "alert.json").unlink()
        for name, report in (("empty_report", report_fixture(empty=True)),
                             ("missing_report", charts.IndexUnavailable("private index is missing"))):
            with (mock.patch.object(charts, "page_data", return_value=report),
                  mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(base))):
                pages[name] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
                reports[name] = memory_feed.report_file(memory_feed.report_reading(configuration.history_days))
        # The second build has a unit. The others have no staff owner.
        mac_builds = tuple(queue_view.MacBuild(pid, path, base.explanation.now - 120 + index,
            command, repository, queue_view.MacBuilding(), int(used * admission_records.GIB),
            queue_view.mac_command_jobs(command), progress_profile.ProgressCounter("build:1", done, 1000), unit)
            for index, (pid, path, command, repository, used, done, unit) in enumerate((
                (30081, "/private/tmp/trunk-p172-assembly-rows", "cargo build --release -p hana", "hana", 0.6, 604, "trunk"),
                (34606, "/Users/nate/.local/state/mac-test/mirror/hana", "cargo nextest run --test-threads 12", "hana", 0.3, 647, "verify"),
                (42846, "/Users/nate/.local/state/mac-test/mirror/cargo-liner", "cargo nextest run --jobs=6", "cargo-liner", 0.3, 983, "handler"))))
        mac_reading = queue_view.MacBuildReading(base.explanation.now - 5, mac_builds)
        from scripts.mac_test import claim_state
        mac_claim: claim_state.RemoteJobClaim = {"claim_id": "fixture", "episode": "fixture", "attempt": "fixture",
            "submitting_session": "claim-owner", "pid": 900, "proc_start": "start", "what": "nextest hana",
            "worktree": mac_builds[1].folder, "since": "2026-11-12T18:00:00+00:00", "remote_host": "mac", "repo_name": "hana"}
        claim = claim_state.HeldClaim(claim_state.RepositoryScope("hana"), fixture.root / "claim.json", mac_claim)
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(base)),
              mock.patch.object(queue_view, "read_mac_builds", return_value=mac_reading),
              mock.patch.object(target_availability, "mac_claims", return_value=(claim,)),
              mock.patch.object(remote_copy_records, "held_remote_mirrors", return_value=()),
              mock.patch.object(unit_labels, "unit_labels_for", return_value={"claim-owner": unit_labels.UnitLabels("worker", "hana", "trunk")})):
            pages["mac_three"] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
        for name, read_at in (("mac_failed", base.explanation.now - 540), ("mac_not_read", 0)):
            with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(base)),
                  mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(
                      read_at, mac_builds, "awk: private raw error"))):
                pages[name] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
        call_id = "v20261115T234230-2719419-21122"
        index_file = index.index_path()
        index_file.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(index_file)) as database, database:
            index.create_schema(database)
            index.add_call(database, {"id": call_id, "tool": "verify.sh", "worktree": "/fixture/fps"}, "verify-fixture.jsonl")
        placed = queue_view.MacBuild(710001, "/Mac/fps", base.explanation.now - 600,
            "cargo nextest run -p fps", "hana", queue_view.MacTesting(710002),
            int(2.1 * admission_records.GIB), gate_label=queue_view.MacGateLabel.PLACEMENT,
            gate_placement=f"{call_id}-step-1/24e0cf9c4113402abff80a3dfa0edcdb2")
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(base)),
              mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(
                  base.explanation.now, (placed,)))):
            pages["macroute_running"] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
        staff_members = write_outside_queue_fixture(fixture.root)
        set_outside_launcher(fixture.root)
        detached = write_outside_detached_fixture(fixture.root)
        write_user_slices(fixture.root / "cgroup/user")
        _ = (fixture.root / "proc/meminfo").write_text(
            "MemTotal: 62914560 kB\nMemAvailable: 31457280 kB\nMemFree: 27262976 kB\n"
            + "Buffers: 524288 kB\nCached: 4194304 kB\nShmem: 262144 kB\nKReclaimable: 262144 kB\n"
            + "SUnreclaim: 524288 kB\nKernelStack: 131072 kB\nPageTables: 131072 kB\n"
            + "SecPageTables: 0 kB\nPercpu: 32768 kB\nVmallocUsed: 32768 kB\n"
            + "Active(anon): 12582912 kB\nInactive(anon): 12582912 kB\n"
            + "Active(file): 2097152 kB\nInactive(file): 2097152 kB\nUnevictable: 0 kB\n")
        _ = (fixture.root / "proc/vmstat").write_text("nr_memmap_pages 32768\n")
        cpu = memory_feed.OutsideCpuReadings()
        with (mock.patch.dict(os.environ, outside_queue_fixture_groups(fixture.root)),
              mock.patch.object(staff, "snapshot", return_value=staff_members),
              mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(base)),
              mock.patch.object(time, "clock_gettime", return_value=400.0),
              mock.patch.object(time, "monotonic", return_value=10.0) as now):
            pages["outside_first"] = json.loads(memory_feed.page_json(memory_feed.reading(configuration, outside_cpu=cpu)))
            set_outside_cpu(fixture.root, 8102, (43, 18, 23, 7), parent=8101)
            _ = (detached / "cpu.stat").write_text("usage_usec 152500000\n")
            now.return_value = 14.0
            pages["outside_queue"] = json.loads(memory_feed.page_json(memory_feed.reading(configuration, outside_cpu=cpu)))
            write_scope(detached)
            write_scope(fixture.root / "cgroup/user/app.slice/app-agents.slice/run-p8100.scope", members=(8100, 8101))
            pages["outside_empty"] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
        # The proof serves each reading's report as report.json and shows it with its reading.
        default_report = memory_feed.report_file(memory_feed.report_reading(configuration.history_days))
        for name, page in pages.items():
            report = reports.get(name, default_report)
            cast(dict[str, object], page).update(report_version=report.version, report=cast(object, json.loads(report.text)))
        _, running_header_remote = fixture.unitless_gpu_and_scaler_pages()
        pages["running_header_remote"] = json.loads(memory_feed.page_json(running_header_remote))
        _ = (folder / "fixtures.json").write_text(json.dumps(pages))
    finally:
        _ = fixture.doCleanups()


class LocalMemoryWaitTextTest(unittest.TestCase):
    """List 2603: a waiting run names the machine and the memory it waits for, one time."""

    @staticmethod
    def memory_waiter(reason: admission_records.WaitingStepReason) -> GatePlacementWaiter:
        scope = RepositoryScope("hana")
        candidates = (
            placement.CandidateEligibility(placement.PlacementDestination("local", "natedev", "natedev", scope),
                                           placement.AllowedHost()),
            placement.CandidateEligibility(placement.PlacementDestination("mac", "mac", "mac", scope),
                                           placement.TemporaryExclusion("busy")),
        )
        return GatePlacementWaiter(200, "fixture", "assembly", "nextest", "/fixture", 10, admission_records.GIB,
                                   reason, placement_candidates=candidates)

    def test_the_row_reason_names_the_need_and_the_free_memory(self) -> None:
        self.assertEqual(memory_feed.local_memory_wait_text(15.2, 9.5),
                         "natedev: needs 15.2 GiB of memory; 9.5 GiB is free")

    def test_the_machine_line_leaves_out_the_natedev_memory_wait(self) -> None:
        self.assertEqual(memory_feed.waiting_candidate_reasons(self.memory_waiter(admission_records.NeedsMemory())),
                         "mac: busy")

    def test_the_machine_line_keeps_natedev_for_another_wait(self) -> None:
        self.assertEqual(memory_feed.waiting_candidate_reasons(self.memory_waiter(admission_records.MemoryPressure(30.0))),
                         "natedev: memory pressure · mac: busy")

    def test_a_follower_says_the_head_waits_for_memory_on_natedev(self) -> None:
        self.assertEqual(admission_records.reason_phrase(admission_records.NeedsMemory(), ()), "memory on natedev")
