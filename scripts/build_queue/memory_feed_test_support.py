"""Shared fixtures for memory feed."""
from __future__ import annotations
from scripts.build_queue import admission_state
from scripts.build_targets import execution_transport
from scripts.copies import remote_copy_records
from scripts.build_queue import admission_records, admission_service, execution_identity, limits_view, placement
from scripts.build_queue.remote_use import BoxCpu, CpuNotReported, NOT_READ, PidNotReported, RemoteUse, UnknownUse
import ctypes
import functools
import json
import io
import os
import re
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import redirect_stderr
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import IO, ClassVar, Literal, TypedDict, cast, override
from unittest import mock
from scripts.aws_target import aws_cli, gate_dispatch, ledger
from scripts.build_hold.owning_session import NoOwningSession
from scripts.buildlog import aws_costs, charts, cost_actions, costs, machine_facts, store
from scripts.build_queue import (
    admission_client, admission_protocol as wire, memory_feed, person_actions, step_estimator, progress_profile,
    queue_view, queue_snapshot, target_availability,
)
from scripts.build_queue.admission_wire import ReservedCloudSlot
from scripts.build_queue import kill_action, memory_trace, scheduled_runs
from scripts.build_queue.test_scheduled_runs import READ_AT, SYNC
from scripts.build_queue.test_queue_view import cloud_reading
from scripts.build_queue.test_target_availability import MAC, NATEDEV, snapshot
from scripts.build_targets import build_targets, target_config, targets
from scripts.build_queue.admission_test_support import (
    AdmissionFixture, NOW as ADMISSION_NOW, only_admitted, publish_fixture_view,
)
from scripts.build_queue.queue_fixture import write_process, write_scope
from scripts.build_queue.scope_activity import (
    RunningServiceJob, LiveBuildRun, NoLiveBuildRun, ScopeProcess, ScopeProcesses,
)
from scripts.lint import test_memory_admit as memory_tests
from scripts.lib import atomic_file, conf, process_start, test_hang_guard
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lib.build_copies_test_support import write_private_build_roots
from scripts.lib.process_group import run_process_group
from scripts.lib.socket_test_support import browser_socket_environment
from scripts.review_links import console_theme
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, GateJobNotRecorded, StepJob
from scripts.lib.build_steps import read_step_names
from scripts.message import unit_labels
from scripts.production import land_queue, land_runs, merge_bisect, merge_checkpoint, merge_group_record, staff
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id
from scripts.review_links import staff_names
from scripts.lint import memory_admit as gate
from scripts.lint.memory_test_support import admission_policy_fixture, write_config_fixture
from scripts.mac_test.claim_state import WHOLE_MAC, RepositoryScope
from scripts.message.session_send_test_support import forbid_real_sender


def setUpModule() -> None:
    forbid_real_sender()


class MergeFeedRows(TypedDict):
    walk: list[dict[str, object]]
    waiters: list[dict[str, object]]


FIXTURE_GUEST_REPORT_SECONDS = 2


FIXTURE_GUEST_START_LIMIT = execution_transport.MAC_LINUX_TRANSFER_ALLOWANCE_SECONDS + FIXTURE_GUEST_REPORT_SECONDS


FIXTURE_GUEST_CPU_NOT_REPORTED = CpuNotReported()


UNIT_LABELS_FOR = unit_labels.unit_labels_for


FIXTURE_MACHINE = "fixture"


@functools.cache
def node_executable() -> str:
    """Find node once for the module. Each glob of /nix/store costs about 15 ms of CPU."""
    return shutil.which("node") or str(next(Path("/nix/store").glob("*nodejs*/bin/node")))


class FeedStopped(Exception):
    """The fixture stops the feed after its recorded cycles."""


AWS_COST_TIME = int(datetime(2026, 1, 2, 12, tzinfo=UTC).timestamp())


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


class MemoryFeedFixture(unittest.TestCase):
    root: Path = Path()
    output: Path = Path()
    configuration: Path = Path()

    @functools.cached_property
    def merge_archive(self) -> memory_feed.MergeArchive:
        return memory_feed.MergeArchive()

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

    def write_view_file(self, written_at: float, pass_interval: float = 30) -> None:
        publish_fixture_view(self.root / "buildlog" / "admission", captured_reading(), written_at, pass_interval)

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

    def cgroup(self, name: str, swapped: int) -> Path:
        path = self.root / "cgroup" / name
        path.mkdir(parents=True, exist_ok=True)
        _ = (path / "memory.swap.current").write_text(str(swapped))
        return path

    def host_swap(self, total: int, used: int) -> None:
        _ = (self.root / "proc/meminfo").write_text(
            f"SwapTotal: {total // 1024} kB\nSwapFree: {(total - used) // 1024} kB\n")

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
            _ = write_config_fixture(path, "lanes.natedev.claude_commands=1\nlanes.exempt_unit=00000000-0000-4000-8000-0000000000e1\n")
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

    def feed_json(self, reading: admission_records.QueueRead) -> MergeFeedRows:
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            page = memory_feed.reading(merge_archive=self.merge_archive)
        return cast(MergeFeedRows, json.loads(memory_feed.page_json(page)))

    def seed_merge_archive(self, group: merge_group_record.GroupRecord, count: int) -> None:
        folder = land_runs.state_dir() / "groups" / "done"
        folder.mkdir(parents=True, exist_ok=True)
        members = tuple(replace(member, outcome=merge_bisect.Outcome.MERGED) for member in group.members)
        for index in range(count):
            archived = replace(group, group_id=f"g-20000101T000000-{index:08x}", members=members,
                               progress=merge_group_record.Step.DONE)
            merge_group_record._write(folder / f"{archived.group_id}.json", archived)  # pyright: ignore[reportPrivateUsage]

    def _fixture_list_keeper(self) -> staff.StaffRow:
        keeper = fixture_member("producer", name="fixture producer")
        with (self.root / "console.conf").open("a", encoding="utf-8") as config:
            _ = config.write(f"page.list.owner={keeper.id}\n")
        return keeper

    def merge_group_feed(self, group: merge_group_record.GroupRecord, reading: admission_records.QueueRead,
                         *, group_id: str = "", nested_land_pid: int | None = None) -> MergeFeedRows:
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

    def running_bisect_reading(self, group: merge_group_record.GroupRecord,
                               active: tuple[land_queue.BatchCommit, ...]) -> tuple[admission_records.QueueRead,
                                                                                   admission_records.ItemRecord]:
        inputs = reservation_reading().explanation.decided_from
        step, = inputs.running
        member = next(member for member in group.members if member.row == active[0])
        member_item = admission_records.ItemRecord(member.item.rsplit("/", 1)[-1], "SUBMITTED")
        inputs = replace(inputs, running=(replace(step, item=member_item),))
        return gate.queue_read_from(inputs, admission_policy_fixture()), member_item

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


class BuildsPageProofFixture(unittest.TestCase):
    chrome_debugger: ClassVar[str] = ""

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.chrome_debugger = shared_chrome_debugger(cls)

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
        unittest.addModuleCleanup(_page_proof_fixture.clear)
        _page_proof_fixture.append(folder)
    return _page_proof_fixture[0]
