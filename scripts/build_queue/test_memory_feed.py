"""Check feed configuration and publication with private queue readings."""
from __future__ import annotations
from scripts.build_queue import admission_state, approved_moves
from scripts.copies import remote_copy_records
from scripts.review_links.browser_test_support import Chrome, assert_status_states, shared_chrome
from scripts.build_queue import admission_alerts
from scripts.build_queue import admission_records, admission_service, execution_identity, limits_view, placement
from scripts.build_queue.remote_use import BoxCpu, CpuNotReported
from scripts.build_queue import snapshot_codec as codec
from scripts.build_queue.test_queue_view import with_converted_executions
import json
import io
from html import unescape
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Callable
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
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
import time
import unittest
from typing import cast
from unittest import mock
from zoneinfo import ZoneInfo
from scripts.aws_target import gpu_trial_records
from scripts.aws_target import aws_cli, config as aws_config, ledger
from scripts.buildlog import charts, index, store
from scripts.buildlog.mac_idle_test_support import write_idle_alert, write_idle_config, write_live_mac_state
from scripts.build_queue import (
    admission_client, admission_protocol as wire, cloud_progress, memory_feed, progress_profile, queue_view,
    queue_snapshot, target_availability,
)
from scripts.build_queue.admission_wire import ReservedCloudSlot
from scripts.build_queue import ci_runs, kill_action, memory_trace, program_memory_feed, rustc_cpu
from scripts.build_queue.memory_files import PAGE_SOURCE
from scripts.build_queue.test_program_memory_feed import TRACE_POLICY
from scripts.build_queue.test_queue_view import cloud_reading
from scripts.build_targets import target_config, targets
from scripts.build_queue.queue_view import refresh_mac_builds
from scripts.build_queue.admission_test_support import (
    AdmissionFixture, NOW as ADMISSION_NOW, only_admitted, publish_fixture_view,
)
from scripts.build_queue.queue_fixture import fixture_reservation, write_process, write_scope
from scripts.build_queue.scope_activity import (
    RunningServiceJob, IdleService, LiveBuildRun, NoLiveBuildRun, ScopeProcess, ScopeProcesses,
)
from scripts.herdr import pane_reader
from scripts.herdr.place import HerdrPlace
from scripts.lint import test_memory_admit as memory_tests
from scripts.mac_test import eligibility, mac_cpu
from scripts.lib import build_folders, conf, journal_files, process_start, process_stop, socket_test_support, test_hang_guard, waits
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.process_group import run_process_group, send_process_group, stop_process_group
from scripts.review_links import page_frame, review_link, test_page_frame, test_serve
from scripts.build_queue.admission_jobs import HAND_MADE, StepJob
from scripts.lib.proc_text import read_proc_text
from scripts.lib.build_steps import OTHER_COMMAND, command_job, live_process_arguments, read_step_names
from scripts.message import sessions, unit_labels
from scripts.production import land_queue, land_runs, merge_bisect, merge_group_record, staff
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id
from scripts.review_links import item_links, staff_names
from scripts.lint import memory_admit as gate
from scripts.lint.memory_test_support import admission_policy_fixture, write_config_fixture
from scripts.mac_test.claim_state import WHOLE_MAC, RepositoryScope
from scripts.build_queue.test_memory_feed_render import page_proof_fixture
from scripts.build_queue.memory_feed_test_support import (
    AWS_COST_TIME, FIXTURE_GUEST_START_LIMIT, FIXTURE_MACHINE, FeedStopped, GatePlacementStep,
    GatePlacementWaiter, MemoryFeedFixture, UNIT_LABELS_FOR, MergeFeedRows as _MergeFeedRows, captured_reading as captured_reading,
    fixture_published_view as fixture_published_view, gate_candidates, icons_as_names as icons_as_names,
    leftover_step, node_executable as node_executable, queued_reading as queued_reading,
    report_fixture, reservation_reading as reservation_reading, setUpModule as setUpModule,
    with_wait_reason,
    write_outside_queue_fixture, write_user_slices,
)


REQUEST_TOKEN_DUMP = memory_feed.request_token_dump


STEVIE_OUTPUT = memory_feed.stevie_output


STEVE_JOURNAL = memory_feed.steve_journal


STEVIE = Path("/fixture/bin/stevie")
CHART_STARTED = 10 * 86_400 - 600
CHART_POLICY = replace(TRACE_POLICY, max_samples_per_run=512, max_bytes_per_run=65_536, points_per_phase=128)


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


class MemoryFeedTests(MemoryFeedFixture):
    def merge_checkout(self, repository: str, branch: str) -> staff.LiveDoc:
        checkout = self.root / f"checkout-{repository}"
        environment = fixture_git_environment(self.root)
        for args in (["init", "-q", "-b", branch, str(checkout)],
                     ["-C", str(checkout), "remote", "add", "origin", f"https://example.invalid/{repository}.git"]):
            _ = subprocess.run(["git", *args], env=environment, check=True, capture_output=True,
                               timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        doc = checkout / "production.md"
        _ = doc.write_text("## Production Context\n")
        return staff.LiveDoc(FIXTURE_MACHINE, doc)

    def test_merge_repository_follows_the_document_when_a_production_name_is_reused(self) -> None:
        owner = fixture_member("showrunner", name="sdlc", doc=self.merge_checkout("claude", "main"))
        archive = self.merge_archive
        self.assertEqual(archive.repository_label(owner.name, staff.StaffSnapshot((owner,))), "the tools in ~/.claude")
        doc = self.merge_checkout("cargo-liner", "main")
        members = staff.StaffSnapshot((replace(owner, doc=doc),))
        self.assertEqual(archive.repository_label(owner.name, members), "cargo-liner")
        doc.path.unlink()
        self.assertEqual(archive.repository_label(owner.name, members), "an unknown repository")
        self.assertEqual(archive.repository_label(owner.name, staff.StaffSnapshot(())), "an unknown repository")

    def test_merge_group_names_the_order_or_main_fix(self) -> None:
        group = self.merge_group_fixture(queued=True)
        row = land_queue.LineItem(label="alpha 2", batch="", commits=["d" * 40], added="now",
                                  destination=group.pinned.production, branch=group.pinned.merge_branch)
        with mock.patch.object(land_queue, "_waiting_urgents", return_value=[land_queue.UrgentClaim(row=row, merged=False)]):
            def reason() -> object:
                return self.merge_group_json(self.feed_json(captured_reading())["waiters"])["now"]

            self.assertEqual(reason(), "waits for the fix of main alpha 2")
            for kind, title in ((land_queue.OrderKind.FIRST, "Merge first"), (land_queue.OrderKind.BYPASS, "Bypass")):
                row["order"] = land_queue.UrgentOrder(kind=kind, words="now", tab="test", at="now", session="me")
                self.assertEqual(reason(), f"waits for {title} of alpha 2")
                row["destination"] = "other"
                missing = land_queue.LineItem(label="gone", batch="", commits=[], added="now",
                                             destination="missing", branch=group.pinned.merge_branch, order=row["order"])
                with (mock.patch.object(land_queue, "_waiting_urgents", return_value=[
                          land_queue.UrgentClaim(row=waiting, merged=False) for waiting in (missing, row)]),
                      mock.patch.object(staff, "snapshot"),
                      mock.patch.object(land_queue, "merge_unit_of", side_effect=[OSError("missing document"), "unit", "unit"])):
                    self.assertEqual(reason(), f"waits for {title} of alpha 2")
                with mock.patch.object(staff, "snapshot"), mock.patch.object(land_queue, "merge_unit_of", return_value="shared"):
                    self.assertEqual(reason(), f"waits for {title} of alpha 2")
                    row["branch"] = "other-branch"
                    self.assertNotIn(title, str(reason()))
                row["branch"] = group.pinned.merge_branch
                row["destination"] = group.pinned.production

    def test_move_notice_ends_with_its_waiting_run_after_restart(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            request = fixture.request(owner=fixture.fixture_owner(200, "200"))
            _ = fixture.server.handle_request(request)
            directory = fixture.state_dir

            def notices() -> list[memory_feed.MoveNotice]:
                return memory_feed.move_notices(directory, UTC, memory_feed.approved_progress(directory))

            refused = fixture.approve_move(200, unit="demo", approval=approved_moves.GrantApproval("missing"))
            self.assertEqual(refused.refusals[0].step_key, fixture.server.waiters[request.episode].row.get("move_id"))
            expected = [{"unit": "demo", "detail": "Not applied: no grant missing"}]
            self.assertEqual(notices(), expected)
            fixture.restart()
            self.assertEqual(notices(), expected)
            fixture.end_fixture_owner(200)
            _ = fixture.server.run_pass()
            self.assertEqual(notices(), [])

    def test_a_saved_move_refusal_without_a_queue_key_expires_on_restart(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(0)
            request = fixture.request()
            _ = fixture.server.handle_request(request)
            _ = fixture.approve_move(request.owner.pid, approval=approved_moves.GrantApproval("missing"))
            path = fixture.state_dir / "state.json"
            state = cast(dict[str, object], json.loads(path.read_bytes()))
            moves = cast(dict[str, object], state["moves"])
            refusal, = cast(list[dict[str, object]], moves["refusals"])
            self.assertTrue(refusal.pop("step_key"))
            _ = path.write_text(json.dumps(state))
            saved, = admission_state.read_state(fixture.state_dir).moves.refusals
            self.assertEqual(saved.step_key, "")
            fixture.restart()
            self.assertEqual(admission_state.read_state(fixture.state_dir).moves.refusals, ())

    def test_report_reuses_only_an_unchanged_index_before_the_deadline(self) -> None:
        path = index.index_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as writer, closing(memory_feed.ReportRefresh(7)) as reports, (
            mock.patch.object(memory_feed, "report_reading", wraps=memory_feed.report_reading)
        ) as read:
            _ = writer.execute("CREATE TABLE events (at INTEGER)")
            first, read_again = reports.current(scheduled=True)
            self.assertTrue(read_again)
            self.assertIn('"top":', first)
            self.assertEqual(reports.current(scheduled=False), (first, False))
            read.assert_called_once()
            _ = writer.execute("INSERT INTO events VALUES (1)")
            writer.commit()
            _ = reports.current(scheduled=False)
            self.assertEqual(read.call_count, 2)
            _ = reports.current(scheduled=True)
            self.assertEqual(read.call_count, 3)
            replacement = path.with_suffix(".new")
            with closing(sqlite3.connect(replacement)) as other:
                _ = other.execute("CREATE TABLE replacement (at INTEGER)")
            _ = replacement.replace(path)
            _ = reports.current(scheduled=False)
            self.assertEqual(read.call_count, 4)

    def test_report_reads_the_older_index_until_the_new_one_is_complete(self) -> None:
        path = index.index_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)").close()
            writer.execute("INSERT INTO meta VALUES ('updated_at', '100')").close()
        changed = {"fixture_rows": ([("src", "TEXT", "source")], "", "fixture")}
        with mock.patch.dict(index.TABLES, changed), closing(memory_feed.ReportRefresh(7)) as reports:
            first, _ = reports.current(scheduled=True)
            self.assertIn('"top":', first)
            self.assertEqual(reports.current(scheduled=False), (first, False))
            self.assertFalse(index.index_path().exists())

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
            for command in ("/bin/python3\0/fixture/relaunch.py", "/bin/python3\0/fixture/start_session.py",
                            "bash\0-p\0/fixture/relaunch_wait.sh\0/bin/python3\0/fixture/relaunch.py\0run"):
                with self.subTest(command=command):
                    _ = (self.root / "proc/8100/cmdline").write_text(f"{command}\0")
                    row, = memory_feed.outside_queue_processes(inputs, owners)
                    self.assertEqual((row["pid"], row["command"], row["cpu_seconds"]), (8102, "gate.py", 136.0))

    def test_outside_queue_is_empty_for_a_launcher_and_its_agent(self) -> None:
        owners = memory_feed.FeedStaff(write_outside_queue_fixture(self.root))
        set_outside_launcher(self.root)
        scope = self.root / "cgroup/user/app.slice/app-agents.slice/run-p8100.scope"
        write_scope(scope, members=(8100, 8101))
        with mock.patch.dict(os.environ, outside_queue_fixture_groups(self.root)):
            self.assertEqual(memory_feed.outside_queue_processes(captured_reading().explanation.decided_from, owners), [])

    def test_outside_queue_excludes_a_detached_verify_between_steps(self) -> None:
        members, step = self.outside_verify_fixture(detached=True)
        self.assertFalse(admission_records.running_has_reservation(step))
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
            self.assertEqual(memory_feed.live_outside_kill_targets(kill_action.LiveReads()), {})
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
        ranked = gate.rank_waiter(waiter)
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
            (target,) = memory_feed.live_outside_kill_targets(kill_action.LiveReads()).values()
            self.assertEqual((target.candidate.reference, target.recipient_name), (reference, "test"))
            self.assertEqual(target.route, route)
            resolve_stop.assert_called_once_with(target.candidate, target.recipient)
            resolve_stop.return_value = kill_action.NoStopRoute()
            self.assertEqual(memory_feed.live_outside_kill_targets(kill_action.LiveReads()), {})
            resolve_stop.return_value = route
            for current in (waiting, admitted):
                snapshot.return_value = fixture_published_view(current)
                live.return_value = current
                self.assertEqual(memory_feed.reading()["outside_queue"], [])
                self.assertEqual(memory_feed.live_outside_kill_targets(kill_action.LiveReads()), {})
            write_scope(scope, members=(*original_members, *extra))
            expected = [pid for pid, (_, is_test) in zip(extra, commands, strict=True) if is_test]
            self.assertEqual([row["pid"] for row in memory_feed.reading()["outside_queue"]], expected)
            test_targets = memory_feed.live_outside_kill_targets(kill_action.LiveReads()).values()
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
            self.assertEqual({row["pid"] for row in rows if "kill_ref" in row}, {8102, 8200, 8201, 8203})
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
            targets = memory_feed.live_outside_kill_targets(kill_action.LiveReads())
            self.assertEqual({target.candidate.row_pid: target.recipient for target in targets.values()},
                             {8102: staff.StaffId("test-worker"), 8200: staff.StaffId("queue"), 8201: staff.StaffId("")})
            rows = memory_feed.outside_queue_processes(reading.explanation.decided_from,
                                                       memory_feed.FeedStaff(members), for_table=True)
            orphan = next(row for row in rows if row["pid"] == 8201)
            self.assertIn("kill_ref", orphan)
            with mock.patch.object(kill_action, "outside_stop_route", return_value=kill_action.NoStopRoute()):
                fallback = memory_feed.live_outside_kill_targets(kill_action.LiveReads())
            self.assertEqual(set(fallback), {orphan.get("kill_ref")})
            self.assertTrue(all(isinstance(target, kill_action.ProcessTarget) for target in fallback.values()))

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
            target, = memory_feed.live_outside_kill_targets(kill_action.LiveReads()).values()
            self.assertEqual(target.recipient, inner.id)
            _ = inner_command.write_text("/bin/codex\0")
            set_outside_cpu(self.root, 8101, (200, 0, 0, 0), parent=1)
            (self.root / "proc/8100/stat").unlink()
            unnamed, = memory_feed.live_outside_kill_targets(kill_action.LiveReads()).values()
            self.assertIsInstance(unnamed, kill_action.ProcessTarget)
            self.assertFalse(unnamed.recipient)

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
            unnamed, = memory_feed.live_outside_kill_targets(kill_action.LiveReads()).values()
            self.assertIsInstance(unnamed, kill_action.ProcessTarget)
            self.assertFalse(unnamed.recipient)
            inputs = reading.explanation.decided_from
            owners = memory_feed.FeedStaff(members)
            scan = memory_feed.OutsideQueueScan(inputs, memory_feed.outside_process_table(), owners,
                                                self.root / "cgroup/user/builds.slice", for_table=True)
            self.assertIsInstance(scan.codex_session(8101), memory_feed.OutsideIdentityUnreadable)
            rows = memory_feed.outside_queue_processes(inputs, owners, for_table=True)
            row, = rows
            self.assertEqual(row["pid"], 8102)
            self.assertIn("kill_ref", row)
            pane["session_id"] = worker.current_session
            target, = memory_feed.live_outside_kill_targets(kill_action.LiveReads()).values()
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
            self.assertIn("kill_ref", unproved_command)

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

    def test_outside_detached_kill_keeps_the_reference_without_a_registered_agent(self) -> None:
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
            self.assertIn("kill_ref", detached)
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
        with (mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess((), 0, "", "")) as run,
              mock.patch.object(journal_files, "JOURNAL_ROOTS", ())):
            _ = STEVIE_OUTPUT(STEVIE)
            _ = REQUEST_TOKEN_DUMP()
            _ = STEVE_JOURNAL(20)
        self.assertEqual([cast(float, call.kwargs["timeout"]) for call in run.call_args_list], [0.75, 7, 7])

    def test_steve_journal_reads_all_files_after_a_named_file_fails(self) -> None:
        folder = self.root / "journal/fixture-machine"
        folder.mkdir(parents=True)
        (folder / "system.journal").touch()
        machine = self.root / "machine-id"
        _ = machine.write_text("fixture-machine\n")
        replies = [subprocess.CompletedProcess((), 1, "", "Failed to open files"),
                   subprocess.CompletedProcess((), 0, "steve lines\n", "")]
        with (mock.patch.object(subprocess, "run", side_effect=replies) as run,
              mock.patch.object(journal_files, "MACHINE_ID", machine),
              mock.patch.object(journal_files, "JOURNAL_ROOTS", (folder.parent,))):
            self.assertEqual(STEVE_JOURNAL(20), "steve lines\n")
        named, full = (cast(tuple[str, ...], call.args[0]) for call in run.call_args_list)
        self.assertEqual(named, (*full, f"--file={folder / 'system.journal'}"))

    def test_token_command_timeouts_keep_the_feed_reasons(self) -> None:
        reload_timeout = subprocess.TimeoutExpired(memory_feed.STEVE_DUMP_COMMAND, 8)
        with mock.patch.object(subprocess, "run", side_effect=reload_timeout):
            self.assertEqual(REQUEST_TOKEN_DUMP(), f"systemctl reload steve did not finish: {reload_timeout}")

        journal_timeout = subprocess.TimeoutExpired("journalctl", 8)
        with (mock.patch.object(subprocess, "run", side_effect=journal_timeout),
              mock.patch.object(journal_files, "JOURNAL_ROOTS", ()),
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

    def test_a_systemd_line_inside_a_steve_dump_does_not_hide_its_holders(self) -> None:
        steve_lines = (
            "1763270010.000000 natedev steve[1304]: steve: currently 26 tokens available out of 31\n",
            "1763270010.000001 natedev steve[1304]:   PID 60 (cargo build) holds 3 tokens:\n",
            "1763270010.000003 natedev steve[1304]:   PID 61 holds 2 tokens:\n",
        )
        systemd_line = "1763270010.000002 natedev systemd[1]: Reloaded Share build slots among every cargo on the machine.\n"

        def journalctl(command: tuple[str, ...], **_options: object) -> subprocess.CompletedProcess[str]:
            lines = steve_lines if "--identifier=steve" in command else (*steve_lines[:2], systemd_line, *steve_lines[2:])
            return subprocess.CompletedProcess(command, 0, "".join(lines), "")

        with (mock.patch.object(subprocess, "run", side_effect=journalctl),
              mock.patch.object(journal_files, "JOURNAL_ROOTS", ()),
              mock.patch.object(memory_feed, "steve_journal", STEVE_JOURNAL)):
            self.assertEqual(memory_feed.newest_token_holders(10), memory_feed.TokenHolders({60: 3, 61: 2}))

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

    def start_chart_trace(self, name: str) -> memory_trace.TraceWriter:
        store = memory_trace.TraceStore(self.root / "buildlog" / "admission" / "memory_traces", CHART_POLICY)
        writer = store.start(memory_trace.TraceHeader(name, "a" * 64, CHART_STARTED * 1000, 2000, 10))
        _ = writer.append(memory_trace.CompileSample(0, 7 * admission_records.GIB, memory_trace.CargoProgress(1, 2), "hana"))
        return writer

    def publish_charts(self, *running: str, remote: tuple[admission_records.RunningStep, ...] = ()) -> dict[str, Path]:
        """Publish one reading with these runs. Return the chart file that each row names."""
        reservations: list[admission_records.Reservation] = []
        steps: list[admission_records.RunningStep] = []
        local_runs = dict(enumerate(running, 101))
        for pid, name in local_runs.items():
            reservations.append({
                **fixture_reservation(pid, 10, step="nextest"), "repo": "hana", "reservation_id": name,
                "scoped": True, "admitted_at": datetime.fromtimestamp(CHART_STARTED, UTC).isoformat()})
            memory = admission_records.MeasuredMemory(8, anonymous=admission_records.AnonymousRunUse(8))
            steps.append(admission_records.RunningStep("", "fixture", "nextest", "/fixture", 10, memory,
                pid=pid, run=LiveBuildRun(pid, name, CHART_STARTED), started_at=CHART_STARTED))
        steps.extend(remote)
        queue = gate.queue_read_from(admission_records.QueueInputs([], tuple(steps), tuple(reservations),
            admission_records.HostMemory(30 * admission_records.GIB, 60 * admission_records.GIB),
            admission_records.NO_PRESSURE_HOLD, admission_records.ReadyToStart(), CHART_STARTED + 600), admission_policy_fixture())
        with (mock.patch.object(memory_trace, "read_policy", return_value=CHART_POLICY),
              mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(queue))):
            self.assertEqual(memory_feed.main(["--once"]), 0)
        page = cast(memory_feed.MemoryPage, json.loads((self.output / "memory.json").read_text()))
        self.assertTrue(page["ok"])
        self.assertNotIn("read_error", page)
        charts: dict[str, Path] = {}
        if any(step.mac_placement for step in remote):
            self.assertEqual({row["pid"]: row.get("program_memory") for row in page["walk"] if row.get("kind") == "mac-build"},
                             {801: "program_memory/native.json", 802: "program_memory/native.json"})
        for row in page["walk"]:
            if "program_memory" not in row:
                continue
            path = self.output / row["program_memory"]
            pid = row["pid"]
            if row.get("kind") == "mac-build":
                step, = (step for step in remote if step.mac_placement)
                expected = step.trace_id
            elif row.get("scaler_run"):
                step, = (step for step in remote if not step.mac_placement)
                expected = step.trace_id
            else:
                assert isinstance(pid, int)
                expected = local_runs[pid]
            self.assertEqual(path, self.output / "program_memory" / f"{expected}.json")
            charts[expected] = path
        return charts

    def test_each_running_row_names_its_own_chart_file(self) -> None:
        writer = self.start_chart_trace("run-0")
        for index in range(1, 128):
            _ = writer.append(memory_trace.CompileSample(index * 2000, 7 * admission_records.GIB + index,
                                                         memory_trace.CargoProgress(1, 2), "hana"))
        _ = writer.append(memory_trace.TestStarted(256_000, 10))
        for index in range(128):
            _ = writer.append(memory_trace.TestSample(256_000 + index * 2000, 7 * admission_records.GIB + index))
        names = [f"run-{index}" for index in range(12)]
        for name in names[1:]:
            _ = writer.path.with_stem(name).write_text(writer.path.read_text().replace("run-0", name))
        folder = self.output / "program_memory"
        shape = memory_trace.GeneralTraceShape("claude-aws/16", "fixture", "test-all", ())
        store = memory_trace.TraceStore(self.root / "buildlog" / "admission" / "memory_traces", CHART_POLICY)
        now = CHART_STARTED + 600
        gate_start = now - 10
        mac_start = now - 100
        gate_writer = store.start(memory_trace.TraceHeader("aws", memory_trace.shape_key(shape),
                                  gate_start * 1000, 7000, 0, shape))
        _ = gate_writer.append(memory_trace.CompileSample(5000, 13, memory_trace.CargoProgressUnavailable(),
                                                         memory_trace.CompilingCrateUnavailable()))
        candidate = placement.CandidateEligibility(placement.PlacementDestination(
            "scaler", "claude-aws", "claude-aws", RepositoryScope("fixture")), placement.AllowedHost())
        step = admission_records.RunningStep("gate-session", "fixture", "gate", "/fixture", 0,
            admission_records.RemoteMemoryUnavailable("remote"), pid=admission_records.PidNotRecorded(),
            started_at=gate_start, assignment_host="claude-aws", assignment_target="claude-aws",
            placement_candidates=(candidate,), job=StepJob("test-all"), trace_id="aws")
        mac_shape = memory_trace.GeneralTraceShape("mac", "fixture", "nextest", ("cargo", "nextest", "run"))
        mac_writer = store.start(memory_trace.TraceHeader("native", memory_trace.shape_key(mac_shape),
                                 mac_start * 1000, 30000, 0, mac_shape))
        _ = mac_writer.append(memory_trace.CompileSample(30000, 20, memory_trace.CargoProgressUnavailable(),
                                                        memory_trace.CompilingCrateUnavailable()))
        _ = mac_writer.append(memory_trace.TestStarted(60000, memory_trace.TestReserveUnavailable()))
        mac = admission_records.RunningStep("mac-session", "fixture", "nextest", "/fixture", 0,
            admission_records.RemoteMemoryUnavailable("remote"), pid=admission_records.PidNotRecorded(),
            started_at=mac_start, assignment_host="mac", assignment_target="mac",
            mac_placement="episode/native", trace_id="native")
        builds = [queue_view.MacBuild(pid, "/fixture", mac_start, "cargo nextest run", resident_bytes=10,
                  gate_label=queue_view.MacGateLabel.PLACEMENT, gate_placement=mac.mac_placement) for pid in (801, 802)]
        _ = (self.root / "mac-builds.json").write_text(json.dumps({"read_at": now,
            "builds": [queue_view.mac_build_record(build) for build in builds]}))
        with mock.patch.object(time, "time", return_value=now):
            charts = self.publish_charts(*names, remote=(step, mac))
        self.assertEqual(set(charts), {*names, "aws", "native"})
        self.assertEqual(set(folder.iterdir()), set(charts.values()))
        native = cast(program_memory_feed.ProgramMemoryView, json.loads(charts.pop("native").read_text()))
        self.assertNotIn("whole_machine", native)
        self.assertEqual((native["compile_reserve"], native["part_name"], native["live"]["compile"]["peak"]),
                         (None, "Compile", [30000, 20]))
        self.assertEqual(native["live"]["compile"]["duration_ms"], 60000)
        tests = native["live"]["test"]
        assert tests is not None
        self.assertEqual((tests["state"], tests["duration_ms"]), ("no_samples", 40000))
        aws = cast(program_memory_feed.ProgramMemoryView, json.loads(charts.pop("aws").read_text()))
        self.assertEqual((aws.get("whole_machine"), aws["compile_reserve"], aws["part_name"],
                          aws["live"]["compile"]["peak"]), (True, None, "Test", [5000, 13]))
        self.assertEqual(aws["live"]["compile"]["duration_ms"], 10000)
        for name, path in charts.items():
            with self.subTest(name=name):
                view = cast(program_memory_feed.ProgramMemoryView, json.loads(path.read_text()))
                self.assertNotIn("whole_machine", view)
                self.assertEqual(view["compile_reserve"], {"bytes": 10, "source": "live"})
                self.assertEqual(view["live"]["compile"]["peak"], [254_000, 7 * admission_records.GIB + 127])
        written = charts["run-0"].stat()
        _ = mac_writer.append(memory_trace.TestSample(90000, 15))
        with mock.patch.object(time, "time", return_value=now):
            updated = self.publish_charts(*names, remote=(step, mac))
        tests = cast(program_memory_feed.ProgramMemoryView, json.loads(updated["native"].read_text()))["live"]["test"]
        assert tests is not None
        self.assertEqual((tests["duration_ms"], tests["peak"]), (40000, [30000, 15]))
        with mock.patch.object(time, "time", return_value=now + 3):
            later = self.publish_charts(*names, remote=(step, mac))
        gate_view = cast(program_memory_feed.ProgramMemoryView, json.loads(later["aws"].read_text()))
        self.assertEqual(gate_view["live"]["compile"]["duration_ms"], 13000)
        # The other runs ended. The chart of the last run did not change, so the feed does not write it.
        kept = self.publish_charts("run-0")["run-0"].stat()
        self.assertEqual((kept.st_ino, kept.st_mtime_ns), (written.st_ino, written.st_mtime_ns))
        self.assertEqual(list(folder.iterdir()), [charts["run-0"]])

    def test_a_chart_that_cannot_be_written_costs_only_its_own_row(self) -> None:
        for name in ("damaged", "blocked"):
            _ = self.start_chart_trace(name)
        folder = self.output / "program_memory"
        (folder / "blocked.json").mkdir(parents=True)
        _ = (folder / "damaged.json").write_bytes(b"\xff")
        errors = io.StringIO()
        with redirect_stderr(errors):
            charts = self.publish_charts("damaged", "blocked")
        self.assertEqual(charts, {"damaged": folder / "damaged.json"})
        self.assertIn("live", cast(dict[str, object], json.loads((folder / "damaged.json").read_text())))
        for action in ("write", "remove"):
            self.assertEqual(errors.getvalue().count(f"builds: cannot {action} a program memory chart:"), 1)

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

    def test_the_mac_watch_reports_each_build_with_no_placement_one_time(self) -> None:
        """List 6231: the Mac watch sees commands that the queue never refused, so it sends no refusal alert."""
        from scripts.buildlog import mac_idle

        _ = (self.root / "mac_test.conf").write_text("host=private-mac\n# range: 5e-324..\nconnect_timeout_s=2\n")
        script = queue_view.MacScriptSource("/bin/tmux")
        for case, command, label, source, reported in (
            ("a launchd or tmux build", "cargo build", "user", script, True),
            ("a build that both lists name", "cargo build", "unplaced", script, True),
            ("a terminal build", "cargo build", "user", None, False),
            ("cargo fmt under launchd", "cargo fmt", "user", script, False),
            ("cargo fmt with no placement", "cargo fmt", "unplaced", None, False),
        ):
            with self.subTest(case=case):
                build = queue_view.MacBuild(410, "/Mac/hana", 100, command, "hana", terminal=source is None,
                                            gate_label=queue_view.parse_gate_label(label), script_source=source)
                unplaced = [queue_view.unplaced_run_record(queue_view.UnplacedMacRun(410, 100, command))]
                answer = json.dumps({"builds": [{**queue_view.mac_build_record(build), "progress_tail": ""}],
                                     "unplaced_runs": unplaced if label == "unplaced" else []})
                notified: set[tuple[int, float]] = set()
                with (mock.patch.object(queue_view, "refresh_mac_builds", new=refresh_mac_builds),
                      mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                          [], 0, answer + "\nrc=0\n", "")),
                      mock.patch.object(mac_idle, "notify_build_queue", return_value=True) as send,
                      mock.patch.object(admission_alerts, "send_admission_alert") as refusal):
                    memory_feed.check_mac_builds(notified)
                    memory_feed.check_mac_builds(notified)
                seen = queue_view.read_mac_builds()
                self.assertEqual((seen.error, [run.command for run in seen.builds]), ("", [command]))
                refusal.assert_not_called()
                self.assertEqual([call.args[0] for call in send.call_args_list],
                    ["Mac runs have no queue placement:\npid 410; cargo build\n"
                     + "Use mac_queue_run.py for agent and SSH commands."] if reported else [])
                with mock.patch.object(queue_snapshot, "read_view_snapshot",
                                       return_value=fixture_published_view(captured_reading())):
                    page = memory_feed.reading()
                self.assertEqual("Mac unplaced run: pid 410; cargo build" in page["mac_idle_alert"], reported)
                self.assertNotIn("cargo fmt", page["mac_idle_alert"])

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
        positions = [main.index(f'id="{element}"') for element in ("pill", "targets", "barwrap")]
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

    def test_builds_page_and_feed_have_no_build_limits(self) -> None:
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(captured_reading())):
            feed = cast(dict[str, object], json.loads(memory_feed.page_json(memory_feed.reading())))
        self.assertNotIn('id="build-limits"', memory_feed.page_document(1))
        self.assertNotIn("build_limits", feed)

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
            # A machine that can never take the run is not a machine that is off.
            self.assertNotIn("off_targets", main)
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

        _ = write_config_fixture(self.root / "build_targets.conf",
                                 "targets=claude-aws,mac,mac-linux,natedev\nenabled.claude-aws=off\n")
        rows = self.aws_slot_wait_page(reserve_first=True, include_placement=True)["waiters"]
        self.assertEqual([row["pid"] for row in rows], [8100, 700001, 700002, 700003, 8101])
        for row in rows:
            self.assertEqual((row.get("targets"), row.get("runs_on"), row["machine_waits"]), ([], "", []))
            self.assertIn("aws: the target is off", row["reason"])
            self.assertEqual(row.get("off_targets"), ["aws"])
            if row.get("kind") == "cloud":
                self.assertEqual(row.get("chart_status"), "")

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

    def test_kept_mac_run_shows_the_queue_reason_during_a_block(self) -> None:
        for reason in ("", "busy"):
            with self.subTest(kept_reason=reason):
                page = self.macroute_page(mac_state="hold", mac_only=True, recorded_scope=True, placement_reason=reason)
                rows = cast(list[dict[str, object]], json.loads(memory_feed.page_json(page))["waiters"])
                kept = next(row for row in rows if row["pid"] == 8100)
                self.assertNotIn("fixture owner", json.dumps(kept))
                self.assertNotIn("build hold", json.dumps(kept))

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
        self.assertIn("claude-aws: the daily spending limit has no room for this gate now", row.get("candidate_reasons", ""))
        self.assertIn("aws: the daily spending limit has no room for this gate now", row.get("because", ""))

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
        self.assertEqual(row.get("because"), "mac-linux: the target is busy · aws: the daily spending limit has no room for this gate now")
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
                expected = (["natedev", "hana-gpu"] if guest.reason == "the Mac does not answer"
                            else ["natedev", "mac-linux", "hana-gpu"])
                self.assertEqual(row.get("targets"), expected)
        page = self.gate_wait_page(placement.TemporaryExclusion("backoff until 15:30 EST"))
        payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
        tips, _table = self.render_assignment_table(payload)
        self.assertIn("mac-linux: backoff until 15:30 EST", "\n".join(tips["waiters"][0]))
        waiters = cast(list[dict[str, object]], payload["waiters"])
        waiters[0]["head_room"] = {"unavailable": True}
        unavailable_tips, _table = self.render_assignment_table(payload)
        self.assertIn("mac-linux: backoff until 15:30 EST", "\n".join(unavailable_tips["waiters"][0]))

        for reason, expected in (
            ("the guest is off", ["natedev", "hana-gpu"]),
            ("the guest is in retry backoff", ["natedev", "hana-gpu"]),
            ("backoff", ["natedev", "hana-gpu"]),
            ("the guest backoff record is unreadable or invalid", ["natedev", "mac-linux", "hana-gpu"]),
            ("mac_linux_off", ["natedev", "hana-gpu"]),
            (placement.MAC_LINUX_NO_ANSWER, ["natedev", "hana-gpu"]),
            ("busy", ["natedev", "mac-linux", "hana-gpu"]),
            (placement.TARGET_HELD, ["natedev", "mac-linux", "hana-gpu"]),
        ):
            with self.subTest(reason=reason):
                row, = self.placement_wait_page("/fixture/claude_commands",
                    gate_candidates(placement.TemporaryExclusion(reason)),
                    remote=("natedev", "mac-linux", "hana-gpu"))["waiters"]
                self.assertEqual(row.get("targets"), expected)
                self.assertEqual(row.get("runs_on"), " or ".join(expected))
                self.assertEqual(list(row.get("target_providers", {})), expected)
                self.assertEqual([wait["machine"] for wait in row["machine_waits"]], expected)
                self.assertIn(placement.candidate_reason_words(reason), row.get("because", ""))

    def test_waiting_step_follows_the_live_switch_without_a_new_queue_reading(self) -> None:
        base = with_wait_reason(captured_reading(), admission_records.NeedsMemory())
        first, = base.view.waiting
        mac = placement.PlacementDestination("mac", "mac", "mac", RepositoryScope("hana"))

        def waiting(pid: int, reason: str) -> admission_records.WaitingStep:
            candidate = placement.CandidateEligibility(mac, placement.TemporaryExclusion(reason))
            return replace(first, pid=pid, step="build", route=target_config.MAC_ONLY,
                           placement_candidates=(candidate,), placement_targets=("mac",))

        waits = (waiting(8100, "unreachable"), waiting(8101, "off"), waiting(8102, "busy"))
        reading = replace(base, view=replace(base.view, waiting=waits))
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)):
            for switch in ("on", "off", "on"):
                with self.subTest(switch=switch):
                    _ = write_config_fixture(self.root / "build_targets.conf", f"enabled.mac={switch}\n")
                    page = memory_feed.reading()
                    self.assertEqual([row["pid"] for row in page["waiters"]], [8100, 8101, 8102])
                    # The first row keeps the "unreachable" reason of the queue, so the legend shows the Mac as its row does.
                    self.assertIn("mac", page.get("off_targets", []))
                    payload = cast(dict[str, object], json.loads(memory_feed.page_json(page)))
                    tips, table = self.render_assignment_table(payload)
                    self.assertNotIn("data-inline-wait-reason", table.split('data-tip="wait:', 2)[1])
                    if switch == "off":
                        self.assertNotIn("data-inline-wait-reason", table)
                        cells = dict(cast(list[tuple[str, str]], re.findall(
                            r'<tr[^>]*data-tip="wait:([^"]+)"[^>]*>(.*?)</tr>', table, flags=re.S)))
                        for row in page["waiters"]:
                            self.assertEqual(machine_icons(cells[str(row.get("key"))]), [("off", "mac")])
                        self.assertEqual(table.count('class="machine-off"'), 3)
                        for tip in tips["waiters"]:
                            self.assertEqual("\n".join(tip).count("the target is off"), 1, tip)
                    for index, row in enumerate(page["waiters"]):
                        if switch == "off" or index == 0:
                            self.assertEqual(row.get("targets"), [])
                            self.assertEqual(row.get("runs_on"), "")
                            self.assertEqual(row["machine_waits"], [])
                            self.assertEqual(row.get("off_targets"), ["mac"])
                            reason = "the target is off" if switch == "off" else "the target does not answer"
                            self.assertIn(f"mac: {reason}", row["reason"])
                            self.assertEqual(row.get("why"), "target")
                            self.assertEqual(row.get("because"), row["reason"])
                        else:
                            self.assertEqual(row.get("targets"), ["mac"])
                            self.assertNotIn("off_targets", row)
                            self.assertEqual(row.get("runs_on"), "mac")
                            self.assertEqual([wait["place"] for wait in row["machine_waits"]], [index])
                            self.assertNotIn("is off", str(row))

        mac_target = target_config.SshTarget("mac", "macos", self.root / "mac.conf")
        step = waiting(8100, "busy")
        reading = replace(base, view=replace(base.view, waiting=(step,)))
        probes: tuple[tuple[tuple[targets.TargetState, ...], eligibility.BackoffState, list[str]], ...] = (
            ((targets.Unreachable("retry backoff"),), eligibility.NO_BACKOFF, []),
            ((targets.Free(), targets.Unreachable("failed probe")), eligibility.NO_BACKOFF, []),
            ((targets.Free(),), eligibility.ACTIVE_BACKOFF, []),
            ((targets.StateUnreadable("retry backoff: invalid"),), eligibility.UnreadableBackoff("invalid"), ["mac"]),
        )
        for states, backoff, expected in probes:
            snapshot = targets.TargetSnapshot(mac_target, states, (), backoff)
            with (self.subTest(states=states, backoff=backoff),
                  mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                  mock.patch.object(target_availability, "read_snapshots", return_value=(snapshot,))):
                page = memory_feed.reading()
                row, = page["waiters"]
                self.assertEqual(row.get("targets"), expected)
                self.assertEqual(row.get("off_targets", []), [] if expected else ["mac"])
                self.assertEqual("mac" in page.get("off_targets", []), not expected)
                self.assertEqual([wait["machine"] for wait in row["machine_waits"]], expected)

    def test_off_machines_leave_out_a_machine_that_can_never_take_the_step(self) -> None:
        base = with_wait_reason(captured_reading(), admission_records.NeedsMemory())
        first, = base.view.waiting
        off = limits_view.TargetSwitch("enabled", "off", True)
        machines = memory_feed.WaitingMachines({"mac": off, "claude-aws": off}, {}, ("claude-aws",))
        repo = placement.FixedExclusion("repo")
        cases = ((placement.TemporaryExclusion("busy"), ("mac",)), (repo, ()))
        for state, expected in cases:
            candidate = placement.CandidateEligibility(
                placement.PlacementDestination("mac", "mac", "mac", RepositoryScope("hana")), state)
            for cause in (first.reason, placement.AllTargetsExcluded((placement.TargetExclusion("mac", "off"),))):
                with self.subTest(state=state, cause=cause):
                    _step, excluded = machines.display_step(replace(first, reason=cause, placement_candidates=(candidate,)))
                    available = machines.available(("mac",), excluded)
                    self.assertEqual((available.targets, available.off), ((), expected))
        self.assertEqual(machines.off_targets(), ["mac", "claude-aws", "aws"])

    def test_a_mac_permission_with_no_effect_changes_only_the_reason(self) -> None:
        # List 6427: the Mac is not in the names of the step, so it does not become a target or an off machine.
        switches = {"natedev": limits_view.TargetSwitch("enabled", "off", True)}
        excluded = {"natedev": "off", "mac": placement.MAC_PERMISSION_WITHOUT_PLACE}
        off = memory_feed.WaitingMachines(switches, {}, ()).available(("natedev",), excluded)
        self.assertEqual(off, memory_feed.RunsOn(
            (), "natedev: the target is off · mac: " + placement.MAC_PERMISSION_WITHOUT_PLACE, ("natedev",)))
        ready = memory_feed.WaitingMachines({}, {}, ()).available(("natedev",), {**excluded, "natedev": ""})
        self.assertEqual((ready.targets, ready.off), (("natedev",), ()))

    def test_restored_candidates_count_named_and_unnamed_waits(self) -> None:
        base = with_wait_reason(captured_reading(), admission_records.NeedsMemory())
        first, = base.view.waiting
        local, guest, scaler = gate_candidates(placement.TemporaryExclusion("the guest is off"))
        aws = replace(scaler, destination=replace(scaler.destination, target="claude-aws"))
        off = replace(local, eligibility=placement.TemporaryExclusion("the target is off"))
        scaler = replace(scaler, destination=replace(scaler.destination, target="extra-scaler"))
        mac = placement.CandidateEligibility(placement.PlacementDestination("mac", "mac", "mac",
            RepositoryScope("hana")), placement.AllowedHost())
        for candidates, names, refusal in (
            ((off, mac), ["natedev", "mac"], admission_records.NoAwsGateRefusal()),
            ((guest, scaler), ["mac-linux", "extra-scaler"], admission_records.NoAwsGateRefusal()),
            ((local, aws), ["natedev", "claude-aws"], admission_records.AwsGateOff()),
        ):
            step = replace(first, pid=8100, step="build", folder="/fixture/hana", project="hana",
                           placement_candidates=candidates, placement_targets=(names[1],), aws_gate_refusal=refusal)
            unnamed = replace(step, pid=8101, step="", project="", folder="/", run=NoLiveBuildRun())
            reading = replace(base, view=replace(base.view, waiting=(unnamed, step)))
            for switch in ("off", "on"):
                with (self.subTest(names=names, switch=switch),
                      mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading))):
                    _ = write_config_fixture(self.root / "build_targets.conf",
                        "targets=natedev,mac,mac-linux,claude-aws,extra-scaler\nkind.extra-scaler=scaler\n"
                        + "settings.extra-scaler=cloud_gate.conf\n"
                        + "".join(f"enabled.{name}={switch}\n" for name in names))
                    row, = memory_feed.reading()["waiters"]
                    expected = names if switch == "on" else []
                    self.assertEqual(row.get("targets"), expected)
                    self.assertEqual([(wait["machine"], wait["place"]) for wait in row["machine_waits"]],
                                     [(name, 2) for name in expected])
                    if switch == "on":
                        self.assertNotIn("is off", str(row))
                        self.assertNotIn("AWS: off", str(row))

    def test_gate_wait_row_gives_one_reason_for_each_refused_target(self) -> None:
        aws = placement.TemporaryExclusion("daily_limit")
        memory = admission_records.NeedsMemory()
        pressure = admission_records.MemoryPressure(30.0)
        pressure_wait = placement.TemporaryExclusion("memory pressure on natedev")
        allowed = placement.AllowedHost()
        busy = placement.TemporaryExclusion("busy")
        spending = "aws: the daily spending limit has no room for this gate now"
        for cause, local, guest, because in (
            (memory, (allowed,), busy, f"mac-linux: the target is busy · {spending}"),
            (memory, (allowed,), allowed, spending),
            (memory, (placement.TemporaryExclusion("memory on natedev"),), busy,
             f"mac-linux: the target is busy · {spending}"),
            (pressure, (pressure_wait,), allowed, spending),
            (pressure, (pressure_wait, placement.TemporaryExclusion("AWS is on")), allowed,
             f"natedev: AWS is on · {spending}"),
        ):
            with self.subTest(cause=cause, local=local, guest=guest):
                host, mac, scaler = gate_candidates(guest)
                hosts = tuple(replace(host, eligibility=state) for state in local)
                candidates = (*hosts, mac, replace(scaler, eligibility=aws))
                row, = self.placement_wait_page("/fixture/claude_commands", candidates, reason=cause)["waiters"]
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

    def test_verified_gate_children_keep_kill(self) -> None:
        rows = [row for row in kill_running_page()["walk"] if row.get("queued") or row.get("scaler_run")
                or row.get("guest_unconfirmed")]
        self.assertEqual(len(rows), 3, rows)
        self.assertEqual(len({ref for row in rows if (ref := row.get("kill_ref"))}), 3)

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

    def test_each_running_row_below_a_merge_run_has_the_kill_of_that_run(self) -> None:
        # List 1010: one Kill stops the whole merge test, so each of its rows has the same reference.
        inputs = reservation_reading().explanation.decided_from
        now, policy = inputs.now, admission_policy_fixture()
        director = staff.StaffRow(staff.StaffId("panes"), "unit", "panes", staff.StaffRoot(),
                                  current_session=staff.StaffId("director-session"))
        facts = admission_records.EndedStepFacts("check", admission_records.PackageNotRecorded(),
            admission_records.EndedStepFactNotRecorded(), "/fixture", director.id)
        hold = admission_records.BetweenStepsSlot(LiveBuildRun(101, "101", now - 60), "previous",
                                                  admission_records.GIB, now + 10, facts)
        reading = with_wait_reason(gate.queue_read_from(replace(inputs, slots=(hold,)), policy),
                                   admission_records.ReadyForAdmission())
        aws = aws_gate_step(now)
        mac = admission_records.RunningStep("mac-session", "fixture", "nextest", "/fixture/hana", 0,
            admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
            pid=admission_records.PidNotRecorded(), started_at=now - 30, project="hana",
            owner_run=LiveBuildRun(102, "102", 0.0), assignment_target="mac", assignment_host="mac",
            mac_placement="episode/attempt", verify=admission_records.VerifyCall("test", "verify test hana", 1, 1),
            job=StepJob("test"), remote_claim=placement.ProviderClaimReference("mac", "mac", WHOLE_MAC,
                execution_identity.assigned_claim_id("episode", "attempt"), "episode", "attempt"))
        extra = tuple(admission_records.ExplainedRunningStep(step, admission_records.AdmissionTimeNotRecorded(),
                      0, 0, 0, owner=step.session_id) for step in (aws, mac))
        reading = replace(reading, view=replace(reading.view, running=(*reading.view.running, aws, mac)),
                          explanation=replace(reading.explanation, running=(*reading.explanation.running, *extra)))
        build = queue_view.MacBuild(710001, "/Users/nate/hana", now - 20, "cargo nextest run", "hana",
            queue_view.MacBuilding(), gate_label=queue_view.MacGateLabel.PLACEMENT, gate_placement=mac.mac_placement)

        def verify_owner(run: LiveBuildRun, session: str, *_: object) -> kill_action.GateKillTarget:
            return kill_gate_target(kill_action.GateRunCandidate(run.pid, run.start_time, session, "verify.sh"))

        local = kill_action.candidate(inputs.running[0], inputs.reservations[0], "natedev")
        assert isinstance(local, kill_action.KillCandidate)
        own = {
            "local": local.reference,
            "hold": kill_action.GateRunCandidate(101, "101", "director-session", "verify.sh").reference,
            "aws": kill_action.GateRunCandidate(8102, "8102", "runner-session", "test affected").reference,
            "mac": kill_action.GateRunCandidate(102, "102", "mac-session", "verify.sh").reference,
        }
        shared = dict.fromkeys(own, kill_action.MergeTestCandidate(73, "73", "").reference)
        group = self.merge_group_fixture().begin(merge_group_record.Step.GATING)
        proc, lands = self.root / "proc", land_runs.lands_dir()
        self.assertTrue(lands.is_relative_to(self.root))
        lands.mkdir(parents=True, exist_ok=True)
        write_process(proc, 73, name="merge_checkpoint")

        def fixture_start(pid: int) -> process_start.ProcessStart:
            return process_start.proc_table_start(pid, proc)

        for case, group_id, parent, expected in (("a land with a group", group.group_id, 73, shared),
                                                 ("a land without a group", "", 73, shared),
                                                 ("rows below no land", "", 1, own)):
            land: land_runs.LandRecord = {"pid": 73, "start": "73", "commits": ["f" * 40]}
            if group_id:
                land["group_id"] = group_id
            _ = (lands / "73.json").write_text(json.dumps(land), encoding="utf-8")
            for pid in (50, 101, 102, 200, 8102):
                write_process(proc, pid, parent=parent)
            with (self.subTest(case=case),
                  mock.patch.object(land_runs, "process_start", side_effect=fixture_start),
                  mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                  mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(now, (build,))),
                  mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((director,))),
                  mock.patch.object(memory_feed, "host_name", return_value="natedev"),
                  mock.patch.object(kill_action, "gate_target", side_effect=kill_gate_target),
                  mock.patch.object(kill_action, "verify_owner_target", side_effect=verify_owner)):
                page = memory_feed.reading(merge_archive=self.merge_archive)
                self.assertEqual({("mac" if row.get("machine") == "mac" else "hold" if row.get("between_steps")
                                   else "aws" if row.get("scaler_run") else "local"): row.get("kill_ref")
                                  for row in page["walk"]}, expected)
                self.assertTrue(page["waiters"])
                self.assertFalse(any("kill_ref" in waiter for waiter in page["waiters"]))

    def test_the_rows_of_one_github_run_have_the_kill_of_that_run(self) -> None:
        # List 1010: a local CI step and a Mac CI build of one GitHub run share one Kill.
        self.assertTrue(land_runs.lands_dir().is_relative_to(self.root))
        _ = write_config_fixture(self.root / "build_admission.conf", "ci_label=hana CI · {runner} · {job}\n")
        inputs = reservation_reading(project="hana").explanation.decided_from
        now = inputs.now
        github = admission_records.GitHubRun("hanallc/hana", 4242, 2)
        run = kill_action.CiRunCandidate(50, "", github, "hana-linux-2", "natedev", now - 30)
        cases: tuple[tuple[admission_records.CiGitHubRun, str | None], ...] = (
            (github, run.reference), (admission_records.GITHUB_RUN_NOT_RECORDED, None))
        for recorded, expected in cases:
            step = replace(inputs.running[0], ci_runner="hana-linux-2", github_run=recorded, started_at=now - 30)
            reading = gate.queue_read_from(replace(inputs, running=(step,)), admission_policy_fixture())
            build = queue_view.MacBuild(710001, "/Users/nate/hana", now - 20, "cargo nextest run", "hana",
                queue_view.MacBuilding(), origin=queue_view.MacBuildOrigin.CI, ci_runner="hana-mac-1", github_run=recorded)
            with (self.subTest(recorded=recorded),
                  mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                  mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(now, (build,))),
                  mock.patch.object(memory_feed, "host_name", return_value="natedev")):
                page = memory_feed.reading()
                self.assertEqual({row["pid"]: row.get("kill_ref") for row in page["walk"]},
                                 {50: expected, 710001: expected})

    def test_a_ci_row_without_a_recorded_run_asks_github_until_its_job_is_known(self) -> None:
        # List 1010: the pinned copy on natedev sends no run, and the Mac row of the user hana-ci has no runner either.
        _ = write_config_fixture(self.root / "build_admission.conf", "ci_label=hana CI · {runner} · {job}\n")
        inputs = reservation_reading(project="hana").explanation.decided_from
        now = inputs.now
        github = admission_records.GitHubRun("hanallc/hana", 4242, 2)
        run = kill_action.CiRunCandidate(50, "", github, "hana-linux-2", "natedev", now - 30)
        known = ci_runs.RunnerJobs(now, (ci_runs.RunnerJob(github, "hana-linux-2", "natedev", now - 60),
                                         ci_runs.RunnerJob(github, "hana-macos", "mac", now - 60)))
        step = replace(inputs.running[0], ci_runner="hana-linux-2", started_at=now - 30)
        build = queue_view.MacBuild(710001, "", now - 20, "cargo nextest run", "hana",
                                    queue_view.MacBuilding(), gate_label=queue_view.MacGateLabel.CI)
        cases: tuple[tuple[str, admission_records.RunningStep, tuple[queue_view.MacBuild, ...], ci_runs.RunnerJobs,
                           bool, dict[int, str | None]], ...] = (
            ("no answer", step, (build,), ci_runs.RunnerJobs(), True, {50: None, 710001: None}),
            ("known job", step, (build,), known, False, {50: run.reference, 710001: run.reference}),
            ("no CI row", inputs.running[0], (), ci_runs.RunnerJobs(), False, {}))
        for name, row, builds, jobs, asks, expected in cases:
            reading = gate.queue_read_from(replace(inputs, running=(row,)), admission_policy_fixture())
            with (self.subTest(name),
                  mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
                  mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(now, builds)),
                  mock.patch.object(ci_runs, "saved_answer", return_value=jobs),
                  mock.patch.object(ci_runs.RunnerJobsRefresh, "update") as update,
                  mock.patch.object(memory_feed, "host_name", return_value="natedev")):
                page = memory_feed.reading(ci_jobs_refresh=ci_runs.RunnerJobsRefresh())
                self.assertEqual(update.called, asks)
                if expected:
                    self.assertEqual({entry["pid"]: entry.get("kill_ref") for entry in page["walk"]}, expected)

    def test_a_cargo_step_of_a_copies_command_has_the_kill_of_that_command(self) -> None:
        # List 1010: Cargo runs in a shell command of copies.py, so Kill stops copies.py.
        inputs = reservation_reading().explanation.decided_from
        step, reservation = inputs.running[0], inputs.reservations[0]
        caller = staff.StaffRow(staff.StaffId("panes"), "unit", "panes", staff.StaffRoot(),
                                current_session=staff.StaffId(step.session_id))
        own = kill_action.candidate(step, reservation, "natedev")
        assert isinstance(own, kill_action.KillCandidate)
        copies = kill_action.GateRunCandidate(40, "40", step.session_id, step.step)
        proc = self.root / "proc"
        for command, expected in (("run", copies.reference), ("list", own.reference)):
            for pid, parent, words in (
                (40, 1, ("/bin/python3", "/fixture/scripts/copies/copies.py", command, "--", "bash", "-c", "cargo nextest run")),
                (41, 40, ("/bin/bash", "-c", "cargo nextest run")),
                (reservation["pid"], 41, ("/bin/cargo", "nextest", "run")),
            ):
                write_process(proc, pid, parent=parent)
                _ = (proc / str(pid) / "cmdline").write_text("\0".join(words) + "\0")
            with (self.subTest(command=command),
                  mock.patch.object(queue_snapshot, "read_view_snapshot",
                                    return_value=fixture_published_view(gate.queue_read_from(inputs, admission_policy_fixture()))),
                  mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((caller,))),
                  mock.patch.object(memory_feed, "host_name", return_value="natedev"),
                  mock.patch.object(process_stop, "supported", return_value=True),
                  mock.patch.object(kill_action, "PROC", proc)):
                row, = memory_feed.reading()["walk"]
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
        reading = queued_reading(reservation_reading())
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

        _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=off\n")
        updated, = memory_feed.reading()["held_places"]
        self.assertEqual((updated["position"], updated["targets"]), (2, ("natedev",)))
        self.assertNotIn("off_targets", updated)
        _ = write_config_fixture(self.root / "build_targets.conf", "enabled.mac=off\nenabled.natedev=off\n")
        page = memory_feed.reading()
        updated, = page["held_places"]
        self.assertEqual((updated["targets"], updated.get("off_targets")), ((), ["natedev", "mac"]))
        _tips, table = self.render_assignment_table(cast(dict[str, object], json.loads(memory_feed.page_json(page))))
        cell = table.split(f'data-tip="held:{row["key"]}" tabindex="0"', 1)[1].split("</tr>", 1)[0]
        self.assertEqual(machine_icons(cell), [("off", "natedev"), ("off", "mac")])

    def test_failed_run_replacement_shows_the_full_wait_and_its_parts(self) -> None:
        base = queued_reading(reservation_reading())
        now = base.explanation.now
        first, second = base.view.waiting[:2]
        retry = replace(first, since=now - 32 * 60, took_place="failed")
        ordinary = replace(second, since=retry.since)
        earlier = now - 77 * 60
        ordered: list[tuple[Path, admission_records.RankedWaiter]] = [
            (Path(f"/fixture/wait-{step.pid}"), {"pid": step.pid, "start_time": str(step.pid), "need": step.need,
                "since": step.since, "order_since": earlier})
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
        from scripts.build_queue import build_move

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
            self.assertEqual(gate.waiter_order(ordered[1])[0], now - 30)
            self.assertEqual(ordered[1]["since"], now)

        publish_fixture_view(self.root / "buildlog" / "admission", published.reading, published.written_at)
        page = memory_feed.reading()
        kept, = page["held_places"]
        ci_row, = page["waiters"]
        self.assertEqual((ci_row["since"], ci_row.get("order_since")), (now, now - 30))
        self.assertEqual((ci_row.get("place"), kept["position"]), (1, 2))
        self.assertEqual([(number, step.pid) for number, step in build_move.waiting_positions(published.reading).items()],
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

    def test_priced_scaler_launch_reports_its_region_without_remote_use(self) -> None:
        reading, dispatch = self.scaler_type_fixture()
        now = reading.explanation.now
        region, zone, size = "eu-south-2", "eu-south-2b", "c7a.4xlarge"
        folder = self.root / "launched-gate"
        folder.mkdir()
        _ = (folder / "launch.json").write_text(json.dumps({"instance": "i-scaler", "region": region,
            "zone": zone, "arguments": {"InstanceType": size}, "launched_at": now - 24}))
        _ = dispatch.binding.journal.write_text(wire.encode_record(replace(dispatch, folders=(folder,))))
        _ = write_config_fixture(self.root / "aws_target.conf", "price_max_age_seconds=3600\ncredentials_profile=fixture\n")
        ledger.write_spot_prices(dispatch.binding.directory,
                                 (ledger.RegionalSpotPrice(region, zone, size, Decimal("0.4"), int(now)),))

        page = self.read_aws_rows_without_processes(reading)
        linked, unlinked = (row for row in page["walk"] if row.get("scaler_run"))
        self.assertEqual(linked.get("aws_region"), region)
        self.assertEqual(linked.get("spot_price"), {"usd_per_hour": "0.4", "source": ledger.SAVED_SPOT_PRICE, "zone": zone})
        self.assertNotIn("aws_region", unlinked)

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
                    "since": waiter.since, "need": waiter.need, "move_id": "hana-wait", "order_since": waiter.since}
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
        download = {"size_bytes": 10_415_295_693, "usd": "0.20830591386"}
        _ = (box / "request.json").write_text(json.dumps({"instance_type": size, "attempt": attempt, "download": download}))
        _ = (first_box / "request.json").write_text(json.dumps({"instance_type": size, "attempt": "refused",
                                                                "download": {"size_bytes": 1, "usd": "9"}}))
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
                    self.assertEqual(row.get("download"), download)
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

            request = {"instance_type": size, "attempt": attempt}
            for case, saved in (("older request", {}), ("no price", {"download": {"size_bytes": 1}}),
                                ("wrong size", {"download": {"size_bytes": -1, "usd": "0"}})):
                with self.subTest(case=case):
                    _ = (box / "request.json").write_text(json.dumps({**request, **saved}))
                    page = self.read_aws_rows_without_processes(reading)
                    row, = (row for row in page["walk"] if row.get("machine") == target)
                    self.assertNotIn("download", row)
                    self.assertIn("spot_price", row)
            read_book.reset_mock()

            with book.transaction() as evidence:
                evidence.gate_reservations[0] = replace(evidence.gate_reservations[0],
                    state=ledger.GateTerminated(int(now), instance))
            launch_path.unlink()
            page = self.read_aws_rows_without_processes(reading)
            self.assertEqual(read_book.call_count, 1)
            row, = (row for row in page["walk"] if row.get("machine") == target)
            self.assertEqual(row.get("machine_name"), "—")
            self.assertNotIn("launch", row)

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
                      + '</span></td><td class="machine-region">', table)
        self.assertIn('<td class="machine-label"><span class="machine" data-machine="mac-linux">mac-linux</span> starting</td>', table)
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
                        self.assertIn('<td class="machine" colspan="6">', cell)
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
            (["--types-only"], StepJob("test-nightly", branch="sdlc")),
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
            (["gate.py", "--types-only", "--merge-branch", "sdlc"], StepJob("test-nightly", branch="sdlc")),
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
            (["python3", "-mscripts.production.gate", "--types-only", "--merge-branch=sdlc"],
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
            (["python3", "-Xdev", "-mscripts.production.gate", "--types-only"], StepJob("test-nightly")),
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

    def test_remote_verify_rows_show_the_verified_kill(self) -> None:
        for target in ("hana-gpu", "mac"):
            for verified in (True, False):
                with self.subTest(target=target, verified=verified):
                    page, reference = self.remote_verify_kill_page(target, verified=verified)
                    row, = (row for row in page["walk"] if row.get("machine") == target
                            and (target != "mac" or row.get("kind") == "mac-build"))
                    self.assertEqual(row.get("kill_ref"), reference if verified else None)

    def test_direct_cloud_gate_has_no_kill(self) -> None:
        page = self.cloud_owner_page("gate")
        row, = (row for row in page["walk"] if row.get("kind") == "cloud")
        self.assertIsNone(row.get("kill_ref"))
        self.assertFalse(any("kill_ref" in waiter for waiter in page["waiters"]))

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
            ({"script_source": {"program": "/usr/local/bin/nightly"}}, "script · nightly"),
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

    def test_page_proof_removes_chrome_files_after_exit_a_killed_child_and_a_killed_proof(self) -> None:
        executable = node_executable()
        chrome = self.root / "chrome"
        report = self.root / "chrome-report.json"
        _ = chrome.write_text(f"#!{sys.executable}\n" + textwrap.dedent(r"""
            import base64, hashlib, json, os, signal, socket, subprocess, sys, tempfile
            from pathlib import Path
            profile = next(argument.split('=', 1)[1] for argument in sys.argv if argument.startswith('--user-data-dir='))
            allocated = tempfile.mkdtemp(prefix='url_fetcher_')
            record = {'profile': profile, 'temporary': os.environ['TMPDIR'], 'allocated': allocated}
            report = Path(os.environ['CHROME_REPORT'])
            report.write_text(json.dumps(record))
            if os.environ['CHROME_END'] in ('request', 'hold', 'killed proof'):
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
                        # Chrome holds its answer; the stop comes as the hang guard sends it.
                        stops = {'hold': signal.SIGTERM, 'killed proof': signal.SIGKILL}
                        if os.environ['CHROME_END'] in stops:
                            # The proof is the parent of the process that holds Chrome.
                            proof = subprocess.check_output(['ps', '-o', 'ppid=', '-p', str(os.getppid())], text=True)
                            os.kill(int(proof), stops[os.environ['CHROME_END']])
                            stream.read()
                        if os.environ['CHROME_END'] == 'killed proof':
                            # The run folder goes only after this process ends.
                            signal.pause()
                        os.kill(os.getpid(), signal.SIGKILL)
            if os.environ['CHROME_END'] == 'kill':
                os.kill(os.getpid(), signal.SIGKILL)
            sys.exit(1)
        """))
        chrome.chmod(0o755)
        proof = self.root / "proof"
        for ending, options in (("exit", ()), ("kill", ("--kill-control",)), ("request", ()), ("hold", ()),
                                ("killed proof", ())):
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
                elif ending == 'killed proof':
                    self.assertEqual(result.returncode, -signal.SIGKILL)
                else:
                    self.assertIn("Chrome closed before its debugger started", result.stderr)
                record = cast(dict[str, str], json.loads(report.read_text()))
                if ending in ('request', 'hold', 'killed proof'):
                    self.assertEqual(record['request'], 'Target.createTarget')
                profile, temporary, allocated = (Path(record[key]) for key in ("profile", "temporary", "allocated"))
                with mock.patch.dict(os.environ, {"TMPDIR": str(caller)}):
                    system_root = Path(conf.read_or_repository("build_folders").text("roots.system")).expanduser()
                # The fixture has its own build root, so the run folder of the proof is below the caller's TMPDIR.
                run = profile.parents[1]
                self.assertEqual(run.parent, caller / build_folders.TEST_RUNS_NAME)
                self.assertEqual(temporary.parent, system_root / socket_test_support.PARENT)
                self.assertTrue(allocated.is_relative_to(temporary))
                # A killed proof leaves the removal to the process that holds Chrome.
                deadline = time.monotonic() + test_hang_guard.TEST_HANG_GUARD_SECS
                while (list(caller.rglob("*")) != [run.parent] or temporary.exists()) and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.assertEqual(list(caller.rglob("*")), [run.parent])
                self.assertFalse(temporary.exists())

    @unittest.skipUnless(sys.platform == "linux", "the parent death signal is Linux only")
    def test_a_stopped_test_process_ends_its_shared_chrome_and_keeps_its_profile_in_its_temporary_folder(self) -> None:
        # The holder outlives SIGTERM, so a group SIGTERM shows whether Chrome is in its group.
        holder_source = textwrap.dedent("""
            import signal, sys, unittest
            from scripts.build_queue.test_memory_feed_render import shared_chrome_debugger
            class Holder(unittest.TestCase):
                pass
            address = shared_chrome_debugger(Holder).address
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

    def test_aws_bill_change_during_recovery_keeps_both_days_until_refresh(self) -> None:
        from scripts.build_queue import aws_bill_categories
        from scripts.build_queue.test_memory_feed_history import write_aws_cost_fixture

        book = write_aws_cost_fixture(self.root)
        bill, = book.read_bills()
        older = replace(bill, day=datetime.fromtimestamp(bill.period_start - 86400, UTC).date().isoformat(),
                        period_start=bill.period_start - 86400, period_end=bill.period_start,
                        actual_usd=Decimal("14"), usage_types=(ledger.UsageTypeCost("EBS:Disk", Decimal("14")),))
        path = book.directory / "charges" / (older.day + ".json")
        _ = path.write_text(json.dumps(ledger.charge_record(older)))
        saved = cast(aws_bill_categories.CostReport, memory_feed.refresh_aws_costs(AWS_COST_TIME, None))
        self.assertEqual([row["amount_usd"] for row in saved["days"][-2:]], ["12.00", "14.00"])
        self.assertCountEqual(saved["bill_days"], [bill.day, older.day])
        changed = ledger.SpendingInputsChanged("bill changed")
        with (mock.patch.object(ledger.CostLedger, "report_day_inputs", side_effect=changed) as attempts,
              mock.patch.object(ledger.GateSpendingReader, "_read_bills", side_effect=changed),
              redirect_stderr(io.StringIO())):
            current = memory_feed.refresh_aws_costs(AWS_COST_TIME, saved)
        self.assertEqual(attempts.call_count, 2)
        self.assertIs(current, saved)
        updated = replace(older, actual_usd=Decimal("15"), usage_types=(ledger.UsageTypeCost("EBS:Disk", Decimal("15")),))
        _ = path.write_text(json.dumps(ledger.charge_record(updated)))
        fresh = cast(aws_bill_categories.CostReport, memory_feed.refresh_aws_costs(AWS_COST_TIME, current))
        self.assertEqual(fresh["days"][-1]["amount_usd"], "15.00")
        self.assertEqual(fresh["bill_days"][older.day]["amount_usd"], "15")

    def test_aws_bill_categories_include_the_first_bill_during_refresh(self) -> None:
        from scripts.build_queue import aws_bill_categories
        from scripts.build_queue.test_memory_feed_history import write_aws_cost_fixture

        book = write_aws_cost_fixture(self.root)
        paths = book.bill_paths()
        first = True

        def arriving() -> tuple[Path, ...]:
            nonlocal first
            if first:
                first = False
                return ()
            return paths

        with mock.patch.object(ledger.CostLedger, "bill_paths", side_effect=arriving):
            costs = cast(aws_bill_categories.CostReport, aws_bill_categories.read_report(AWS_COST_TIME))
        self.assertEqual(costs["days"][-1]["amount_usd"], "12.00")
        self.assertEqual(costs["bill_days"][paths[0].stem]["amount_usd"], "12")

    def test_aws_bill_recovery_reads_each_bill_once_for_amount_and_state(self) -> None:
        from scripts.aws_target.ledger_test_support import account_fixture_path, numeric_settings
        from scripts.build_queue import aws_bill_categories
        from scripts.build_queue.test_memory_feed_history import write_aws_cost_fixture

        book = write_aws_cost_fixture(self.root)
        numeric_settings(account_fixture_path(self.root), {"cost_explorer_unchanged_reads": "2"})
        path, = book.bill_paths()
        with (mock.patch.object(ledger.CostLedger, "report_day_inputs", side_effect=ledger.LedgerUnavailable("cache")),
              mock.patch.object(Path, "open", autospec=True, side_effect=Path.open) as reads):
            costs = cast(aws_bill_categories.CostReport, aws_bill_categories.read_report(AWS_COST_TIME))
        self.assertEqual(sum(call.args[0] == path for call in reads.call_args_list), 1)
        self.assertEqual(costs["days"][-1]["state"], "estimate")
        self.assertEqual(costs["bill_days"][path.stem]["amount_usd"], "12")

    def test_aws_bill_categories_survive_report_failures(self) -> None:
        from scripts.build_queue import aws_bill_categories
        from scripts.build_queue.test_memory_feed_history import write_aws_cost_fixture
        from scripts.buildlog import aws_costs

        book = write_aws_cost_fixture(self.root)
        for method, error in (
            ("kept_build_report", ledger.LedgerUnavailable("cache")),
            ("require_current_report_inputs", ledger.SpendingInputsChanged("bill")),
            ("report_launch_rows", OSError("journal")),
            ("read_settings", ValueError("settings")),
            ("read_account_evidence", ledger.LedgerUnavailable("ledger")),
        ):
            with self.subTest(method=method):
                if method == "read_account_evidence":
                    book.path.unlink()
                owner = aws_config if method == "read_settings" else ledger.CostLedger
                with mock.patch.object(owner, method, side_effect=error):
                    expected = aws_costs.read_saved_costs(AWS_COST_TIME)
                    costs = cast(aws_bill_categories.CostReport, aws_bill_categories.read_report(AWS_COST_TIME))
                self.assertEqual(costs["days"], expected["days"])
                billed = next(row for row in costs["days"] if row["state"] == "final")
                self.assertEqual(costs["bill_days"][billed["day"]]["amount_usd"], "12")

    def test_aws_bill_categories_use_the_completed_day_when_the_read_is_later(self) -> None:
        from scripts.build_queue import aws_bill_categories
        from scripts.build_queue.test_memory_feed_history import write_aws_cost_fixture

        book = write_aws_cost_fixture(self.root)
        path, = book.bill_paths()
        bill = replace(ledger.read_charge(path), at=AWS_COST_TIME + 1)
        _ = path.write_text(json.dumps(ledger.charge_record(bill)))
        costs = cast(aws_bill_categories.CostReport, aws_bill_categories.read_report(AWS_COST_TIME))
        self.assertEqual(costs["days"][-1]["amount_usd"], "12.00")
        self.assertEqual(costs["bill_days"][bill.day]["amount_usd"], "12")

    def test_aws_bill_categories_keep_similar_unknown_names_separate(self) -> None:
        from scripts.build_queue import aws_bill_categories
        from scripts.build_queue.test_memory_feed_history import write_aws_cost_fixture

        book = write_aws_cost_fixture(self.root)
        bill, = book.read_bills()
        names = ("NewUsage", "New-Usage", "AmazonCloudWatch-AlarmMonitorUsage", "AmazonCloudWatch-DashboardsUsage")
        charges = tuple(ledger.UsageTypeCost("USE2-" + name, Decimal(3)) for name in names)
        rows = aws_bill_categories.category_day(replace(bill, usage_types=charges))["categories"]
        self.assertCountEqual([row["name"] for row in rows], ["AWS service · New usage", "AmazonCloudWatch"] * 2)
        self.assertCountEqual([row["parts"][0]["name"] for row in rows], names)
        self.assertCountEqual([row.get("usage") for row in rows], names)

    def test_aws_bill_categories_put_kms_requests_of_all_regions_in_one_row(self) -> None:
        from scripts.build_queue import aws_bill_categories
        from scripts.build_queue.test_memory_feed_history import write_aws_cost_fixture

        bill, = write_aws_cost_fixture(self.root).read_bills()
        charges = tuple(ledger.UsageTypeCost(name, Decimal(amount)) for name, amount in (
            ("eu-north-1-KMS-Requests", ".02"), ("us-east-2-KMS-Requests", ".004"), ("USW2-KMS-Requests", ".006")))
        row, = aws_bill_categories.category_day(replace(bill, usage_types=charges))["categories"]
        self.assertEqual((row["name"], row["amount_usd"], row.get("usage")), ("KMS requests", "0.030", None))
        self.assertEqual({part["location"]: part["name"] for part in row["parts"]},
                         {region: "KMS-Requests" for region in ("eu-north-1", "us-east-2", "us-west-2")})

    def test_aws_bill_categories_match_history_before_and_after_the_cache_read(self) -> None:
        from scripts.build_queue import aws_bill_categories
        from scripts.build_queue.test_memory_feed_history import write_aws_cost_fixture
        from scripts.buildlog import aws_costs

        _ = write_aws_cost_fixture(self.root)
        first = cast(aws_bill_categories.CostReport, aws_bill_categories.read_report(AWS_COST_TIME))
        expected = aws_costs.read_saved_costs(AWS_COST_TIME)
        self.assertEqual({key: value for key, value in first.items() if key != "bill_days"}, expected)
        self.assertEqual(aws_bill_categories.read_report(AWS_COST_TIME), first)
        _, billed = first["days"]
        day = first["bill_days"][billed["day"]]
        self.assertEqual(day["state"], billed["state"])
        self.assertEqual(aws_bill_categories.history_amount(Decimal(day["amount_usd"])), billed["amount_usd"])

    def test_aws_bill_categories_keep_unknown_usage_and_the_saved_total(self) -> None:
        from scripts.build_queue import aws_bill_categories
        from scripts.build_queue.test_memory_feed_history import write_aws_cost_fixture

        book = write_aws_cost_fixture(self.root)
        path, = book.bill_paths()
        bill = ledger.read_charge(path)
        usage = (
            ("USE2-SpotUsage:m7a.8xlarge", "6.75"),
            ("USE2-BoxUsage:m7a.8xlarge", "2.25"),
            ("USE1-BoxUsage:c7a.4xlarge", "1.27"),
            ("USE2-EBS:SnapshotUsage", "2.20"),
            ("USE2-Requests-Tier2", "1.34"),
            ("USE2-PublicIPv4:InUseAddress", ".62"),
            ("EUS1-USE2-AWS-Out-Bytes", ".72"),
            ("USE1-APIRequest", "31.77"),
            ("USE2-TimedStorage-ByteHrs", ".39"),
            ("USE2-AmazonCloudWatch-AlarmMonitorUsage", "3.11"),
            ("USE2-NewUsage", ".01"),
        )
        charges = tuple(ledger.UsageTypeCost(name, Decimal(amount)) for name, amount in usage)
        saved = replace(bill, actual_usd=Decimal("50.43"), usage_types=charges, provisional=True)
        _ = path.write_text(json.dumps(ledger.charge_record(saved)))
        read_text = Path.read_text
        with (mock.patch.object(Path, "read_text", autospec=True, side_effect=read_text) as reads,
              mock.patch.object(subprocess, "run", side_effect=AssertionError("Use only the saved bill.")),
              mock.patch.object(subprocess, "Popen", side_effect=AssertionError("Use only the saved bill."))):
            costs = cast(aws_bill_categories.CostReport, aws_bill_categories.read_report(AWS_COST_TIME))
            report = memory_feed.report_file(charts.IndexUnavailable("no index"), costs)
        self.assertEqual(cast(dict[str, object], json.loads(report.text))["aws_costs"], costs)
        self.assertEqual(sum(call.args[0] == path for call in reads.call_args_list), 1)
        self.assertNotIn(costs["today"], costs["bill_days"])
        day = costs["bill_days"][bill.day]
        self.assertEqual((day["state"], day["amount_usd"]), ("billed", "50.43"))
        categories = {row["name"]: row["parts"] for row in day["categories"]}
        self.assertEqual(categories["Machines"], [
            {"name": "c7a.4xlarge", "location": "us-east-1", "amount_usd": "1.27"},
            {"name": "m7a.8xlarge", "location": "us-east-2", "amount_usd": "9.00"},
        ])
        self.assertEqual(categories["Data transfer"], [
            {"name": "eu-south-1", "location": "us-east-2", "amount_usd": "0.72"},
        ])
        self.assertEqual(categories["AmazonCloudWatch"], [
            {"name": "AmazonCloudWatch-AlarmMonitorUsage", "location": "us-east-2", "amount_usd": "3.11"},
        ])
        self.assertEqual(categories["AWS service · New usage"], [
            {"name": "NewUsage", "location": "us-east-2", "amount_usd": "0.01"},
        ])
        self.assertEqual({name: sum(Decimal(part["amount_usd"]) for part in parts) for name, parts in categories.items()},
                         {"Machines": Decimal("10.27"), "Disks": Decimal("2.20"), "S3 requests": Decimal("1.34"),
                          "IPv4 addresses": Decimal(".62"), "Data transfer": Decimal(".72"),
                          "AWS API requests": Decimal("31.77"), "S3 storage": Decimal(".39"),
                          "AmazonCloudWatch": Decimal("3.11"), "AWS service · New usage": Decimal(".01")})
        self.assertEqual(sum(Decimal(part["amount_usd"]) for parts in categories.values() for part in parts),
                         Decimal(day["amount_usd"]))

    def test_live_aws_cost_proof_starts_chrome_without_python_fixture_setup(self) -> None:
        executable = shutil.which("node") or str(next(Path("/nix/store").glob("*nodejs*/bin/node")))
        source = self.root / "live"
        source.mkdir()
        _ = (source / "memory_live.html").write_text("<html></html>")
        _ = (source / "memory.json").write_text("{}")
        _ = (source / "report.json").write_text("{}")
        python = self.root / "python"
        _ = python.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "$PYTHON_REPORT"\nexec {sys.executable} "$@"\n')
        python.chmod(0o755)
        chrome = self.root / "chrome"
        caller = self.root / "caller"
        caller.mkdir()
        for stage, output, status, expected in (
            ("startup", "", 1, ("Chrome closed before its debugger started",)),
            ("debugger", "DevTools listening on ws://127.0.0.1:1/browser\nfixture crash\n", 17,
             ("Chrome debugger connection closed", "ended with status 17", "fixture crash")),
        ):
            with self.subTest(stage=stage):
                _ = chrome.write_text(f'#!/bin/sh\ntouch "$CHROME_REPORT"\nprintf "%s" "{output}" >&2\nexit {status}\n')
                chrome.chmod(0o755)
                python_report = self.root / f"python-started-{stage}"
                chrome_report = self.root / f"chrome-started-{stage}"
                environment = {**os.environ, "TMPDIR": str(caller), "PYTHON": str(python), "PYTHON_REPORT": str(python_report),
                               "CHROME": str(chrome), "CHROME_REPORT": str(chrome_report)}
                result = run_process_group([executable, str(Path(memory_feed.__file__).with_name("memory_page_proof.mjs")),
                                            str(self.root / "proof"), "--aws-cost-shots", str(source)],
                                           env=environment, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                # The only Python program is the one that holds Chrome.
                self.assertEqual(python_report.read_text(), textwrap.dedent("""\
                    -c
                    from scripts.build_queue.test_memory_feed_render import hold_proof_chrome; hold_proof_chrome()
                    """))
                self.assertTrue(chrome_report.is_file(), result.stderr)
                for message in expected:
                    self.assertIn(message, result.stderr)

    def test_an_interrupted_page_publication_preserves_the_previous_page(self) -> None:
        self.output.mkdir()
        target = self.output / "memory_live.html"
        _ = target.write_text("previous page")
        with mock.patch("scripts.lib.atomic_file.os.replace", side_effect=OSError("publication interrupted")):
            with self.assertRaisesRegex(OSError, "publication interrupted"):
                memory_feed.publish_page(memory_feed.read_configuration())
        self.assertEqual(target.read_text(), "previous page")
        self.assertEqual(list(self.output.iterdir()), [target])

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
                     "test_memory_feed.py", "test_memory_feed_history.py", "test_memory_feed_render.py",
                     "test_memory_feed_controls.py", "memory_feed_test_support.py", "test_memory_hover.py", "test_queue_view.py"):
            with self.subTest(file=name):
                self.assertNotIn(retired, (folder / name).read_text(encoding="utf-8").lower())


def debugger_answers(port: int) -> bool:
    """Return whether a Chrome debugger still accepts connections on the port."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


class BuildsMergeGroupTests(unittest.TestCase):
    def evaluate(self, browser: Chrome, expression: str) -> object:
        result = browser.command("Runtime.evaluate", {"expression": expression, "awaitPromise": True,
                                 "returnByValue": True}, browser.session)
        self.assertNotIn("exceptionDetails", result)
        return cast(dict[str, object], result["result"]).get("value")

    def merge_group_browser(self, *, handoff: bool = False, finish: bool = False,
                            shared_commit: bool = False, repository: str = "") -> Chrome:
        browser = shared_chrome(self)
        fixture = MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        group = fixture.merge_group_fixture(keeper="fixture-producer", shared_commit=shared_commit, queued=handoff)
        if repository:
            doc = fixture.merge_checkout(repository, group.pinned.merge_branch)
            _ = fixture_member("showrunner", name=group.pinned.production, doc=doc)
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
        browser = self.merge_group_browser(repository="claude")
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
          const paragraph = tip.querySelector('dd.long.wide:has(+ dd.merge-tree)');
          return [icon.dataset.tip.startsWith('merge:row:'), tip.classList.contains('on'),
            getComputedStyle(paragraph).marginTop,
            tip.textContent.trim().startsWith('Merge group for the tools in ~/.claude'),
            tip.textContent.includes('This row tests changes 1 to 2 together.')];
        })()"""), [True, True, "8px", True, True])

    def test_row_and_icon_show_the_full_tree_with_the_chip_on_the_label_line(self) -> None:
        browser = self.merge_group_browser()
        points = cast(list[list[float]], self.evaluate(browser, """(() => {
          const icon = document.querySelector('#walk .merge-group-icon');
          const row = icon.closest('tr');
          const group = stepRow(row.dataset.tip, latest).merge_group;
          group.tests = ['All 3 changes', 'Changes 1 to 2', 'Change 1, L5655',
            'L5655 alone, after the merges', 'L5655 alone, on the original main'].map((label, i) => ({
              label, parent: i ? i - 1 : null, current: i === 4, state: i === 4 ? 'in test' : 'failed',
              description: 'This row tests L5655, one more time, alone on the original main.'
            }));
          row.scrollIntoView({block: 'center'});
          const bounds = row.getBoundingClientRect(), y = bounds.y + bounds.height / 2;
          const button = icon.getBoundingClientRect();
          const x = [...row.cells].map(cell => cell.getBoundingClientRect())
            .map(rect => rect.x + rect.width / 2)
            .find(x => document.elementFromPoint(x, y)?.closest('[data-tip]') === row);
          return [[x, y], [button.x + button.width / 2, y]];
        })()"""))
        for target, (x, y) in zip(("row", "icon"), points, strict=True):
            with self.subTest(target=target):
                _ = browser.command("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, browser.session)
                self.assertEqual(self.evaluate(browser, """(() => {
                  const tree = document.querySelector('#tip.on .merge-tree');
                  const label = tree.querySelector('[aria-current] .test-label');
                  const range = document.createRange();
                  range.selectNodeContents(label.firstChild);
                  const text = range.getBoundingClientRect();
                  const chip = label.querySelector('.this-row').getBoundingClientRect();
                  return [tips.key().startsWith('merge:') ? 'icon' : 'row', tree.querySelectorAll('.merge-node').length,
                    tree.offsetWidth === tree.previousElementSibling.offsetWidth,
                    range.getClientRects().length, chip.top < text.bottom && chip.bottom > text.top,
                    tree.scrollWidth <= tree.clientWidth];
                })()"""), [target, 5, True, 1, True, True])

    def test_the_merge_tree_marks_only_the_current_subset(self) -> None:
        browser = self.merge_group_browser()
        self.assertEqual(self.evaluate(browser, """(() => {
          const row = fixtureReading.walk.find(row => row.merge_group);
          const box = document.createElement('div');
          box.innerHTML = tipRowsHtml(mergeGroupFields(row.merge_group, fixtureReading.read_at));
          return [box.querySelector('.merge-tree strong').textContent,
            [...box.querySelectorAll('.merge-node')].map(node => [
              node.querySelector('.test-label').firstChild.textContent, node.querySelector('.test-state').textContent,
              node.querySelector('.test-mark').classList[1], !!node.closest('ul ul')]),
            box.querySelectorAll('.this-row').length, box.querySelector('[aria-current] .this-row').textContent,
            box.querySelector('dd:last-child').textContent];
        })()"""), ["Search for the change that fails",
                    [["All 3 changes", "failed", "fail", False], ["main, without the changes", "passed", "pass", True],
                     ["Changes 1 to 2", "in test", "run", True]], 1, "this row", "No action is needed from you."])

    def test_the_merge_tree_has_a_search_heading_only_while_a_search_runs(self) -> None:
        browser = self.merge_group_browser()
        self.assertEqual(self.evaluate(browser, """(() => {
          const group = fixtureReading.walk.find(row => row.merge_group).merge_group;
          const heading = (tests, hold = '') => {
            const box = document.createElement('div');
            box.innerHTML = tipRowsHtml(mergeGroupFields({...group, tests, hold}, fixtureReading.read_at));
            return [box.querySelector('.merge-tree strong')?.textContent ?? null, box.querySelectorAll('.merge-node').length];
          };
          const root = {label: 'All 3 changes', parent: null, current: true, state: 'in test', description: ''};
          const failed = {...root, state: 'failed', current: false};
          return [heading([root]), heading([failed, {...root, label: 'Changes 1 to 2', parent: 0}]),
            heading([failed, {...failed, label: 'main', parent: 0}], 'main fails its tests')];
        })()"""), [[None, 1], ["Search for the change that fails", 2], [None, 2]])

    def test_the_merge_group_hover_has_one_form_for_each_state(self) -> None:
        for repository, title in (("claude", "Merge group for the tools in ~/.claude"),
                                  ("cargo-liner", "Merge group for cargo-liner"),
                                  ("", "Merge group for an unknown repository")):
            with self.subTest(repository=repository):
                browser = self.merge_group_browser(handoff=True, repository=repository)
                self.check_merge_group_hover(browser, title)

    def check_merge_group_hover(self, browser: Chrome, title: str) -> None:
        self.assertEqual(self.evaluate(browser, """(() => {
          const waiting = fixtureReadings[0].waiters.find(row => row.merge_group).merge_group;
          const running = fixtureReadings.at(-1).walk.find(row => row.merge_group).merge_group;
          const group = {id: "g", repository: running.repository, runner: "linus", changes: 63, units: 9,
            merged: 25, sent_back: 1, pending: 37, since: 1000, waiting: false, round: 52,
            now: "Test run 52 runs now. It tests main with none of the waiting changes."};
          const rows = value => mergeGroupFields(value, 1000 + 7260).map(line => [line.label, line.value]);
          return [rows(group), rows({...group, repository: waiting.repository, units: 1, waiting: true, now: "waits for the merge unit to start test run 53"}),
            mergeGroupLabel(group)];
        })()"""), [
            [[title, ""],
             ["Changes", "63 from 9 units"], ["Merged", "25"], ["Sent back", "1"], ["Waiting", "37"],
             ["Started", "2h 1m ago"], ["", "Test run 52 runs now. It tests main with none of the waiting changes."]],
            [[title, ""],
             ["Changes", "63 from 1 unit"], ["Merged", "25"], ["Sent back", "1"], ["Waiting", "37"],
             ["Started", "2h 1m ago"], ["Last test run", "52"], ["", "Waits for the merge unit to start test run 53"]],
            "Merge group: 63 changes"])

    def test_a_waiting_merge_group_row_shows_one_short_line(self) -> None:
        browser = self.merge_group_browser()
        self.assertEqual(self.evaluate(browser, """(async () => {
          const group = {...fixtureReading.walk.find(row => row.merge_group).merge_group, id: "g-waiting", changes: 63,
            merged: 34, sent_back: 0, pending: 29, active: 0, waiting: true, part: "preparing", hold: "", round: 52,
            tests: [{label: "All 63 changes", state: "failed", parent: null, current: false}],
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
            tooltipRows("wait:land-group:g-waiting", fixtureReading).map(line => [line.label, line.value]).slice(-5)];
        })()"""), ["natemergelinus", True,
                   [["Started", "1d 1h ago"], ["Last test run", "52"],
                    ["", "Stopped, because the copy to the Mac failed at the last step"],
                    ["Search for the change that fails", "All 63 changes failed"], ["", "No action is needed from you."]]])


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
        markup = item_links.link_html("L2467", item_links.LinkTargets({2467: target}, frozenset()),
                                      item_links.ItemLinkLocation.STUDIO_PAGE)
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


def machine_icons(row: str) -> list[tuple[str, str]]:
    """Return the state and name of each machine in the Machine cell of one rendered table row.

    An icon has the state "run", "dim" or "off". Its accessible name is its name, and an "off" icon adds "(not available)".
    An unknown machine is text, with no state.
    """
    cell = re.search(r'<td class="machine"(?: colspan="\d+")?>(.*?)</td>', row, flags=re.S)
    assert cell is not None
    machines = cast(list[tuple[str, str, str]], re.findall(
        r'<span class="machine(?: machine-icon (run|dim|off))?" data-machine="([^"]+)"(?:[^>]* role="img" aria-label="([^"]+)")?>',
        cell.group(1)))
    assert all(label == (f"{name} (not available)" if state == "off" else name if state else "") for state, name, label in machines), machines
    return [(state, name) for state, name, _ in machines]


def planned_hold_reading() -> admission_records.QueueRead:
    inputs = captured_reading().explanation.decided_from
    run = LiveBuildRun(101, "retained-run", inputs.now - 240)
    facts = admission_records.EndedStepFacts("test hana", admission_records.PackageNotRecorded(),
        "hana", "/fixture/hana", admission_records.NoEndedStepStaff(), caller_name="queue")
    lifetime = admission_records.PlannedHold(inputs.now - 20, admission_records.StepPlan(1, 4))
    slot = admission_records.BetweenStepsSlot(run, "previous", 10 * admission_records.GIB, lifetime, facts)
    return gate.queue_read_from(replace(inputs, slots=(slot,)), admission_policy_fixture())


def kill_gate_target(run: kill_action.GateRunCandidate, *_: object) -> kill_action.GateKillTarget:
    return kill_action.GateKillTarget(run, kill_action.GateChild(9102, "9102"), staff.StaffId("builds"),
                                      "builds, a showrunner", "builds", "showrunner")


def aws_gate_step(now: float) -> GatePlacementStep:
    """A test run on AWS. The service names its owner run and no local process."""
    aws = placement.CandidateEligibility(placement.PlacementDestination(
        "scaler", "claude-aws", "claude-aws", RepositoryScope("claude_commands")), placement.AllowedHost())
    return GatePlacementStep("runner-session", "fixture gate", "gate", "/fixture/claude_commands", 0,
        admission_records.RemoteMemoryUnavailable("remote memory is unavailable"),
        pid=admission_records.PidNotRecorded(), started_at=now - 30, assignment_host="claude-aws",
        job=StepJob("test-affected"), owner_run=LiveBuildRun(8102, "8102", 0.0),
        execution=execution_identity.ExecutionEvidenceUnavailable("execution evidence is unavailable", now),
        placement_candidates=(aws,))


def kill_running_page() -> memory_feed.MemoryPage:
    inputs = reservation_reading().explanation.decided_from
    verify = replace(inputs.running[0], verify=admission_records.VerifyCall("final", "verify final", 1, 1))
    reading = gate.queue_read_from(replace(inputs, running=(verify,)), admission_policy_fixture())
    remote = aws_gate_step(reading.explanation.now)
    guest = replace(remote, session_id="guest-session", assignment_host="guest", assignment_target="mac-linux",
                    owner_run=LiveBuildRun(8103, "8103", 0.0), placement_candidates=gate_candidates(placement.AllowedHost()))
    extra = tuple(admission_records.ExplainedRunningStep(step, admission_records.AdmissionTimeNotRecorded(),
                  0, 0, 0, owner=step.session_id) for step in (remote, guest))
    reading = replace(reading, view=replace(reading.view, running=(verify, remote, guest)),
                      explanation=replace(reading.explanation, running=(*reading.explanation.running, *extra)))
    with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(reading)),
          mock.patch.object(memory_feed, "host_name", return_value="natedev"),
          mock.patch.object(gate, "process_table", return_value={}),
          mock.patch.object(kill_action, "gate_target", side_effect=kill_gate_target),
          mock.patch.object(kill_action, "queued_target", return_value=kill_gate_target(
              kill_action.GateRunCandidate(8101, "8101", "session", "verify.sh")))):
        return memory_feed.reading()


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
                admission_records.FreeCheck(held_room.available, check.need, 0, 0, 0, False),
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
        pages["kill_running"] = json.loads(memory_feed.page_json(kill_running_page()))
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
        with mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(queued_reading(base))):
            pages["queued_none"] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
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
        plain = replace(placed, gate_placement="episode/attempt")
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(base)),
              mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(
                  base.explanation.now, (plain,)))):
            pages["mac_plain"] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
        unplaced = replace(placed, gate_label=queue_view.MacGateLabel.UNPLACED, gate_placement="")
        with (mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=fixture_published_view(base)),
              mock.patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(
                  base.explanation.now, (unplaced,)))):
            pages["mac_unplaced"] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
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
            aws_stop = kill_gate_target(kill_action.GateRunCandidate(8102, "8102", "runner-session", "test affected"))
            with mock.patch.object(kill_action, "gate_targets", return_value={aws_stop.candidate.reference: aws_stop}):
                pages["outside_gate"] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
            with mock.patch.object(memory_feed.OutsideQueueScan, "agent_owner", return_value=None):
                pages["outside_unknown"] = json.loads(memory_feed.page_json(memory_feed.reading(configuration)))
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
    def memory_waiter(reason: admission_records.WaitingStepReason,
                      local: placement.HostEligibility) -> GatePlacementWaiter:
        scope = RepositoryScope("hana")
        candidates = (
            placement.CandidateEligibility(placement.PlacementDestination("local", "natedev", "natedev", scope), local),
            placement.CandidateEligibility(placement.PlacementDestination("mac", "mac", "mac", scope),
                                           placement.TemporaryExclusion("busy")),
        )
        return GatePlacementWaiter(200, "fixture", "assembly", "nextest", "/fixture", 10, admission_records.GIB,
                                   reason, placement_candidates=candidates,
                                   gate_targets=placement.GateTargets(("natedev", "mac"), ()))

    def test_the_row_reason_names_the_need_and_the_free_memory(self) -> None:
        for cause, expected in (
            (admission_records.NeedsMemory(), "natedev: needs 15.2 GiB of memory; 9.5 GiB is free"),
            (admission_records.MemoryPressure(30.0), "natedev: memory pressure"),
        ):
            with self.subTest(cause=cause):
                self.assertEqual(memory_feed.local_memory_wait_text(cause, 15.2, 9.5), expected)

    def test_the_machine_line_leaves_out_the_natedev_memory_wait(self) -> None:
        for cause, phrase in (
            (admission_records.NeedsMemory(), "memory on natedev"),
            (admission_records.MemoryPressure(30.0), "memory pressure on natedev"),
        ):
            for local in (placement.AllowedHost(), placement.TemporaryExclusion(phrase)):
                with self.subTest(cause=cause, local=local):
                    self.assertEqual(memory_feed.waiting_candidate_reasons(self.memory_waiter(cause, local)), "mac: busy")

    def test_the_machine_line_keeps_natedev_for_another_wait(self) -> None:
        gpu = self.memory_waiter(admission_records.GpuSlotWait(1, 1), placement.AllowedHost())
        self.assertEqual(memory_feed.waiting_candidate_reasons(gpu), "natedev: GPU slot · mac: busy")
        waiter = self.memory_waiter(admission_records.MemoryPressure(30.0), placement.TemporaryExclusion("AWS is on"))
        self.assertEqual(memory_feed.waiting_candidate_reasons(waiter), "natedev: AWS is on · mac: busy")

    def test_a_follower_says_the_head_waits_for_memory_on_natedev(self) -> None:
        for cause, expected in (
            (admission_records.NeedsMemory(), "memory on natedev"),
            (admission_records.MemoryPressure(30.0), "memory pressure on natedev"),
        ):
            with self.subTest(cause=cause):
                self.assertEqual(admission_records.reason_phrase(cause, ()), expected)
