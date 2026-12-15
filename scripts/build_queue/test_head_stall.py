"""Check the once-per-stall alert for a queue head behind idle holders."""
from __future__ import annotations

import json
import os
from collections.abc import Callable
from contextlib import redirect_stderr
from dataclasses import replace
from io import StringIO
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
from typing import cast, override
import unittest
from unittest import mock

from scripts.build_queue import admission_records as records, head_stall
from scripts.build_queue.queue_fixture import fixture_reservation
from scripts.build_queue.queue_snapshot import QueueSnapshot, write_queue_snapshot
from scripts.build_targets.target_config import MAC_ONLY
from scripts.buildlog import ci, cli, machine_facts, machine_watch, sample
from scripts.lib import conf
from scripts.lint.memory_test_support import admission_policy_fixture, config_environment, write_config_fixture
from scripts.production import staff
from scripts.production.staff_test_support import duty_holder_fixture

HOLDER = duty_holder_fixture(staff.Duty.BUILD_QUEUE_ALERTS)
HOLDER_ADDRESS = f"staff:{HOLDER.id}"
DUTY = staff.Duty.BUILD_QUEUE_ALERTS.value

GIB = records.GIB
NOW = 1_800_000_000.0
LIMIT = 30 * 60
IDLE_SCOPE = Path("/cgroup/builds.slice/idle.scope")
COMPILER_SCOPE = records.ScopeSource(IDLE_SCOPE.parent / "sccache.service", frozenset({7}))
COMPILER_SCOPE_UNAVAILABLE = records.NoSource()


def holder(started_at: float, *, measured: records.StepMemory | None = None) -> records.RunningStep:
    return records.RunningStep("session", "", "check", "/home/u/rust/devtools-chooserux", 12 * GIB,
                               measured or records.MeasuredMemory(GIB // 10,
                                   anonymous=records.AnonymousRunUse(GIB // 10),
                                   anonymous_source=records.ScopeSource(IDLE_SCOPE, frozenset({706237}))),
                               pid=706237, started_at=started_at)


def waiter(since: float) -> records.Waiter:
    return {"pid": 1618939, "start_time": "19509458", "need": 15 * GIB, "since": since,
            "step": "nextest", "folder": "/build/claude/scratch/lfo-trigger-fires-bc6b76"}


def snapshot(waiters: list[records.Waiter], running: tuple[records.RunningStep, ...]) -> QueueSnapshot:
    reservations = tuple(fixture_reservation(step.pid, step.promise, step=step.step, folder=step.folder)
                         for step in running if isinstance(step.pid, int)
                         and not isinstance(step.measured, records.CompilerServiceMemory))
    inputs = records.QueueInputs([(Path(f"{row['pid']}.waiting"), row) for row in waiters], running, reservations,
        records.HostMemory(25 * GIB, 60 * GIB), records.NoPressureHold(), records.ReadyToStart(), NOW)
    return QueueSnapshot(NOW, inputs, admission_policy_fixture())


def compiler_service(*jobs: records.CompilerJob,
                     source: records.ScopeSource | records.NoSource = COMPILER_SCOPE_UNAVAILABLE) -> records.RunningStep:
    return records.RunningStep("", "sccache.service", "compile", "builds.slice", 0,
                               records.CompilerServiceMemory(GIB, pid=7, jobs=jobs, anonymous_source=source), pid=7)


STALLED = snapshot([waiter(NOW - 3 * 3600)], (holder(NOW - 3 * 3600),
    compiler_service(source=COMPILER_SCOPE)))


def live_shortfall(available: int) -> QueueSnapshot:
    """A 20 GiB head behind one holder that uses 0.1 GiB, on a host with this much available memory."""
    queue = snapshot([{**waiter(NOW - 3600), "need": 20 * GIB}], (holder(NOW - 3600),))
    return replace(queue, inputs=replace(queue.inputs, host=records.HostMemory(available, 60 * GIB)))


def write_memory_group(group: Path, working_set: int) -> None:
    group.mkdir(parents=True, exist_ok=True)
    _ = (group / "memory.current").write_text(f"{working_set}\n")
    _ = (group / "memory.stat").write_text("inactive_file 0\nanon 0\nshmem 0\n")
    _ = (group / "memory.swap.current").write_text("0\n")


def low_disk(waiters: list[records.Waiter], free_gib: int = 140) -> QueueSnapshot:
    queue = snapshot(waiters, ())
    return replace(queue, inputs=replace(queue.inputs, build_space=records.BuildSpaceLow(free_gib, 150)))


def write_tail_limit(folder: Path, bytes_to_scan: int) -> None:
    _ = write_config_fixture(folder / "build_admission.conf",
                             f"# whole: 1..\nhead_stall.times_tail_bytes={bytes_to_scan}\n")


class FindStallTests(unittest.TestCase):
    def test_head_stall_uses_the_first_waiter_that_can_run_on_natedev(self) -> None:
        local = waiter(NOW - 3600)
        mac: records.Waiter = {**local, "pid": 73, "since": NOW - 7200, "route": MAC_ONLY}
        running = (holder(NOW - 3600),)

        stall = head_stall.find_stall(snapshot([mac, local], running), 0.0, NOW, LIMIT)
        assert isinstance(stall, head_stall.HeadStall)
        self.assertEqual(stall.pid, local["pid"])
        self.assertEqual(stall.waited, 3600)
        self.assertEqual(head_stall.find_stall(snapshot([mac], running), 0.0, NOW, LIMIT), head_stall.NoStall())

    def test_a_head_with_nothing_of_ours_running_names_the_agent_sessions(self) -> None:
        # natedev 16:04 HKT Dec 10: app-agents.slice held 27.3 GiB plus 20.5 GiB swap (List 2671).
        agents = records.MeasuredMemory(int(27.3 * GIB), swap_bytes=int(20.5 * GIB))
        stall = head_stall.find_stall(snapshot([waiter(NOW - 3600)], ()), 0.0, NOW, LIMIT, agents)
        assert isinstance(stall, head_stall.HeadStall)
        self.assertEqual(head_stall.builds_text(stall).splitlines()[2:], [
            "natedev memory is held outside the build queue: 47.8 GiB in agent sessions.",
            "The head starts when the agent sessions free memory."])
        unread = records.ReadingUnavailable("agents' memory unavailable")
        self.assertEqual(head_stall.find_stall(snapshot([waiter(NOW - 3600)], ()), 0.0, NOW, LIMIT, unread),
                         head_stall.NoStall())

    def test_a_head_that_cannot_fit_with_zero_build_use_says_no_queue_event_ends_the_wait(self) -> None:
        # natedev 08:04 HKT Dec 14: the head needed 20.26 GB, and natedev had 15.32 GB with zero build use (List 2856).
        queue = live_shortfall(18 * GIB)
        stall = head_stall.find_stall(queue, 0.0, NOW, LIMIT)
        assert isinstance(stall, head_stall.HeadStall)
        self.assertEqual(stall.shortfall, head_stall.OutsideShortfall(15 * GIB + GIB // 10))
        self.assertEqual(head_stall.builds_text(stall).splitlines()[2:], [
            "The head cannot start with zero build use: natedev then has 15.1 GiB of room, 4.9 GiB short.",
            "No queue event ends this wait. The head starts only when memory outside the build queue is freed.",
            "Act now:",
            "1. Read the live queue: admission_client.py explain.",
            "2. Find the holds and the largest memory users: the holds in the queue and the agent sessions above.",
            "3. Send a stop request to the owner of each."])
        fits = head_stall.find_stall(live_shortfall(24 * GIB), 0.0, NOW, LIMIT)
        assert isinstance(fits, head_stall.HeadStall)
        self.assertIsNone(fits.shortfall)
        self.assertIn("Holders:", head_stall.builds_text(fits))

    def test_holder_time_starts_at_admission(self) -> None:
        queue = snapshot([waiter(NOW - 3600)], (holder(NOW - 62 * 60),))
        stall = head_stall.find_stall(queue, NOW - 3600, NOW, LIMIT)
        assert isinstance(stall, head_stall.HeadStall)
        self.assertIn("held for 62 min", head_stall.builds_text(stall))

    def test_head_behind_an_idle_holder_with_no_start_is_a_stall(self) -> None:
        stall = head_stall.find_stall(STALLED, NOW - 2 * 3600, NOW, LIMIT)
        assert isinstance(stall, head_stall.HeadStall)
        self.assertEqual((stall.last_start, stall.need, round(stall.waited), round(stall.quiet)),
                         (NOW - 2 * 3600, 15 * GIB, 3 * 3600, 2 * 3600))
        self.assertEqual(stall.holders, (head_stall.Holder("check", "/home/u/rust/devtools-chooserux", 706237,
                                                         12 * GIB, GIB // 10, 3 * 3600.0),))
        self.assertEqual(head_stall.builds_text(stall).splitlines(), [
            "The build queue head has waited 180 min. No step started for 120 min.",
            "Head: nextest in lfo-trigger-fires-bc6b76 (pid 1618939) needs 15.0 GiB.",
            "Holders:",
            "- check in devtools-chooserux (pid 706237): promise 12.0 GiB, uses 0.1 GiB, held for 180 min",
            "The head starts only when a holder ends. Check each holder that uses much less than its promise."])

    def test_two_compiling_holders_count_their_own_sccache_jobs(self) -> None:
        first_scope = Path("/cgroup/builds.slice/first.scope")
        second_scope = Path("/cgroup/builds.slice/second.scope")
        first = replace(holder(NOW - 3600), step="nextest", folder="/build/first", pid=4094003,
            promise=125 * GIB // 10, measured=records.MeasuredMemory(GIB // 5,
                anonymous=records.AnonymousRunUse(GIB // 5),
                anonymous_source=records.ScopeSource(first_scope, frozenset({4094003}))))
        second_use = records.AnonymousRunUse(3 * GIB // 10)
        second_memory = records.MeasuredMemory(second_use.bytes, anonymous=second_use,
            anonymous_source=records.ScopeSource(second_scope, frozenset({1090772})))
        second = replace(holder(NOW - 45 * 60), step="nextest", folder="/build/second", pid=1090772,
            promise=139 * GIB // 10, measured=second_memory)
        second_tree = replace(second, measured=replace(second_memory,
            anonymous_source=records.ProcessSource((records.ProcessAnonymousUse(1090772, second_use),))))
        first_job = records.CompilerJob(first_scope, records.AnonymousRunUse(10 * GIB))
        second_job = records.CompilerJob(second_scope, records.AnonymousRunUse(12 * GIB))
        unreadable_job = replace(second_job, use=records.RunUseUnavailable("compiler reading unavailable"))

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            paths = head_stall.StallPaths(root, root / "stall.json")
            config = root / "config"
            write_tail_limit(config, 1024)
            self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(config)}))
            builds = root / "builds.slice"
            cache = builds / "sccache.service"
            cache.mkdir(parents=True)
            _ = (cache / "cgroup.procs").write_text("7\n8\n9\n")
            proc = root / "proc"
            for pid, scope, status in (
                (7, b"HOME=/h\0", ""),
                (8, f"BUILDLOG_STEP_SCOPE={first_scope}\0".encode(),
                 "VmRSS: 1024 kB\nRssAnon: 1024 kB\nRssShmem: 0 kB\n"),
                (10, f"BUILDLOG_STEP_SCOPE={second_scope}\0".encode(), "VmRSS: 1024 kB\n"),
                (11, f"BUILDLOG_STEP_SCOPE={second_scope}\0".encode(), "VmRSS: 1024 kB\n"),
            ):
                process = proc / str(pid)
                process.mkdir(parents=True)
                _ = (process / "environ").write_bytes(scope)
                _ = (process / "status").write_text(status)
            (proc / "9").mkdir()
            unreadable_status = replace(COMPILER_SCOPE, members=frozenset({7, 10}))
            two_unreadable_statuses = replace(COMPILER_SCOPE, members=frozenset({7, 10, 11}))
            _ = self.enterContext(mock.patch.object(head_stall, "PROC", proc))
            _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"BUILDLOG_BUILDS_CGROUP": str(builds)})))
            one_unreadable = ("sccache: 1 compiler not readable; uses can be low",)
            for name, second_holder, service, amounts, header in (
                ("both jobs", second, (compiler_service(first_job, second_job, source=COMPILER_SCOPE),),
                 ("10.2 GiB", "12.3 GiB"), ()),
                ("unreadable job", second, (compiler_service(first_job, unreadable_job, source=unreadable_status),),
                 ("10.2 GiB", "unknown"), one_unreadable),
                ("two unreadable compilers in one job", second,
                 (compiler_service(first_job, unreadable_job, source=two_unreadable_statuses),),
                 ("10.2 GiB", "unknown"), ("sccache: 2 compilers not readable; uses can be low",)),
                ("first holder has two compilers with one unreadable environment", second, (compiler_service(first_job),),
                 ("10.2 GiB", "0.3 GiB"), one_unreadable),
                ("missing job", second_tree,
                 (compiler_service(first_job, second_job, source=COMPILER_SCOPE),),
                 ("10.2 GiB", "0.3 GiB"), ()),
                ("complete read with no job for the second holder", second,
                 (compiler_service(first_job, source=COMPILER_SCOPE),),
                 ("10.2 GiB", "0.3 GiB"), ()),
                ("the process-tree holder owns no compiler job with an unreadable memory reading", second_tree,
                 (compiler_service(unreadable_job, source=unreadable_status),),
                 ("0.2 GiB", "0.3 GiB"), one_unreadable),
                ("the process-tree holder can rule out a job assigned to another holder", second_tree,
                 (compiler_service(first_job, source=COMPILER_SCOPE),),
                 ("10.2 GiB", "0.3 GiB"), ()),
                ("missing service", second, (),
                 ("0.2 GiB", "0.3 GiB"), ("sccache: compiler scan incomplete; uses can be low",)),
            ):
                with self.subTest(name=name):
                    queue = snapshot([waiter(NOW - 3600)], (first, second_holder, *service))
                    write_queue_snapshot(paths.admission, queue.inputs, queue.policy)
                    stall = head_stall.current_stall(paths, NOW)
                    assert isinstance(stall, head_stall.HeadStall)
                    self.assertEqual(head_stall.builds_text(stall).splitlines()[2:-1], [
                        *header,
                        "Holders:",
                        f"- nextest in first (pid 4094003): promise 12.5 GiB, uses {amounts[0]}, held for 60 min",
                        f"- nextest in second (pid 1090772): promise 13.9 GiB, uses {amounts[1]}, held for 45 min",
                    ])

    def test_process_tree_holder_with_no_compiler_jobs_has_no_warning(self) -> None:
        use = records.AnonymousRunUse(GIB // 10)
        source = records.ProcessSource((records.ProcessAnonymousUse(706237, use),))
        step = holder(NOW - 3600, measured=records.MeasuredMemory(use.bytes, anonymous=use, anonymous_source=source))
        queue = snapshot([waiter(NOW - 3600)], (step, compiler_service(source=COMPILER_SCOPE)))
        stall = head_stall.find_stall(queue, 0.0, NOW, LIMIT)
        assert isinstance(stall, head_stall.HeadStall)
        self.assertEqual(head_stall.builds_text(stall).splitlines()[3],
                         "- check in devtools-chooserux (pid 706237): promise 12.0 GiB, uses 0.1 GiB, held for 60 min")

    def test_short_waits_recent_starts_and_empty_queues_are_not_stalls(self) -> None:
        cases = {
            "head waits less than the limit": (snapshot([waiter(NOW - LIMIT + 60)], (holder(NOW - 3600),)), 0.0),
            "a step was admitted recently": (STALLED, NOW - 300),
            "a holder started recently": (snapshot([waiter(NOW - 3600)], (holder(NOW - 300),)), 0.0),
            "nothing holds memory": (snapshot([waiter(NOW - 3600)], ()), 0.0),
            "nothing waits": (snapshot([], (holder(NOW - 3600),)), 0.0),
            "only zero-need steps run": (snapshot([waiter(NOW - 3600)], (replace(holder(NOW - 3600), promise=0),)), 0.0),
        }
        for name, (queue, admitted) in cases.items():
            with self.subTest(name):
                self.assertEqual(head_stall.find_stall(queue, admitted, NOW, LIMIT), head_stall.NoStall())

    def test_a_recent_zero_need_start_does_not_hide_the_stall(self) -> None:
        gate = replace(holder(NOW - 60), step="gate", promise=0)
        stall = head_stall.find_stall(snapshot([waiter(NOW - 3600)], (holder(NOW - 3600), gate)), 0.0, NOW, LIMIT)
        assert isinstance(stall, head_stall.HeadStall)
        self.assertEqual([row.step for row in stall.holders], ["check"])

    def test_a_holder_without_a_reading_shows_unknown_use(self) -> None:
        queue = snapshot([waiter(NOW - 3600)], (holder(NOW - 3600, measured=records.GoneMemory()),))
        stall = head_stall.find_stall(queue, 0.0, NOW, LIMIT)
        assert isinstance(stall, head_stall.HeadStall)
        self.assertIn("promise 12.0 GiB, uses unknown", head_stall.builds_text(stall))

    def test_unreadable_child_scope_makes_parent_use_unknown(self) -> None:
        parent = replace(holder(NOW - 3600, measured=records.MeasuredMemory(
            8 * GIB, anonymous=records.AnonymousRunUse(8 * GIB),
            anonymous_source=records.ScopeSource(IDLE_SCOPE, frozenset({706237, 706238})))), folder="/build/parent")
        child = replace(holder(NOW - 3600, measured=records.MeasuredMemory(
            4 * GIB, anonymous=records.RunUseUnavailable("child scope memory unavailable"),
            anonymous_source=records.ScopeSource(IDLE_SCOPE / "child.scope", frozenset({706238})))),
            folder="/build/child", pid=706238)
        queue = snapshot([waiter(NOW - 3600)], (parent, child, compiler_service(source=COMPILER_SCOPE)))
        stall = head_stall.find_stall(queue, 0.0, NOW, LIMIT)
        assert isinstance(stall, head_stall.HeadStall)
        self.assertEqual(head_stall.builds_text(stall).splitlines()[3:5], [
            "- check in parent (pid 706237): promise 12.0 GiB, uses unknown, held for 60 min",
            "- check in child (pid 706238): promise 12.0 GiB, uses unknown, held for 60 min",
        ])

    def test_a_holder_without_a_start_time_shows_unknown_duration(self) -> None:
        queue = snapshot([waiter(NOW - 3600)], (holder(0.0),))
        stall = head_stall.find_stall(queue, NOW - 3600, NOW, LIMIT)
        assert isinstance(stall, head_stall.HeadStall)
        self.assertIn("held for unknown", head_stall.builds_text(stall))


class LastAdmissionTests(unittest.TestCase):
    def test_reads_the_newest_admitted_row_with_need_and_skips_other_rows(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            times = root / "queue_times.jsonl"
            rows = [{"kind": "admitted", "admitted_at": NOW - 600, "need": GIB},
                    {"kind": "admitted", "admitted_at": NOW - 60, "need": GIB},
                    {"kind": "admitted", "admitted_at": NOW - 30, "need": 0},
                    {"kind": "released", "at": NOW}]
            lines = [json.dumps(row, separators=(",", ":")) + "\n" for row in rows] + ["{broken\n"]
            _ = times.write_text("".join(lines))
            with mock.patch.dict(os.environ, {"CONF_DIR": str(root)}):
                for suffix, expected in ((lines, NOW - 60), (lines[2:], 0.0)):
                    with self.subTest(expected=expected):
                        write_tail_limit(root, len("".join(suffix).encode()))
                        settings = conf.read("build_admission")
                        self.assertEqual(head_stall.last_admission(times, settings), expected)
                self.assertEqual(head_stall.last_admission(root / "missing.jsonl", conf.read("build_admission")), 0.0)

    def test_a_saved_scan_reads_only_added_bytes_and_keeps_the_tail_window(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            times, saved = root / "queue_times.jsonl", root / "scan.json"

            def row(at: float, need: int, kind: str = "admitted") -> bytes:
                return (json.dumps({"kind": kind, "admitted_at": at, "need": need}, separators=(",", ":")) + "\n").encode()

            _ = times.write_bytes(row(NOW - 600, GIB))
            with mock.patch.dict(os.environ, {"CONF_DIR": str(root)}):
                write_tail_limit(root, 200)
                settings = conf.read("build_admission")
                self.assertEqual(head_stall.last_admission(times, settings, saved), NOW - 600)
                # The scanned bytes are not read again: a blank in place of the row keeps its saved time.
                with times.open("r+b") as stream:
                    _ = stream.write(b" " * (times.stat().st_size - 1))
                self.assertEqual(head_stall.last_admission(times, settings, saved), NOW - 600)
                with times.open("ab") as stream:
                    _ = stream.write(row(NOW - 60, GIB) + row(NOW - 30, 0) + b'{"kind":"admitted"')
                self.assertEqual(head_stall.last_admission(times, settings, saved), NOW - 60)
                # The cut row is read again when its end arrives.
                with times.open("ab") as stream:
                    _ = stream.write(b',"admitted_at":%d,"need":%d}\n' % (NOW - 10, GIB))
                self.assertEqual(head_stall.last_admission(times, settings, saved), NOW - 10)
                # An admission that leaves the tail window counts no more, as in a full tail read.
                with times.open("ab") as stream:
                    _ = stream.write(row(NOW, 0, "released") * 5)
                self.assertEqual(head_stall.last_admission(times, settings, saved), 0.0)
                self.assertEqual(head_stall.last_admission(times, settings), 0.0)
                # A rewritten file is read again from its tail.
                replacement = root / "new.jsonl"
                _ = replacement.write_bytes(row(NOW - 5, GIB))
                _ = replacement.replace(times)
                self.assertEqual(head_stall.last_admission(times, settings, saved), NOW - 5)


class WatchTests(unittest.TestCase):
    paths: head_stall.StallPaths = head_stall.StallPaths(Path(), Path())
    sent: list[tuple[list[str], str]] = []

    @override
    def setUp(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.paths = head_stall.StallPaths(Path(folder) / "admission", Path(folder) / "head_stall.json")
        self.paths.admission.mkdir()
        config = Path(folder) / "config"
        # The agents' slice is absent here, so the stall check reads no live memory.
        _ = cast(object, self.enterContext(mock.patch.dict(
            os.environ, {**config_environment(config), "BUILDLOG_USER_CGROUP": str(Path(folder) / "user")})))
        write_tail_limit(config, 1024)
        _ = self.enterContext(mock.patch.object(ci, "check_runner_losses"))
        _ = self.enterContext(mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((HOLDER,))))
        self.sent = []

    def run_send(self, result: bool) -> Callable[[list[str], str], bool]:
        def run(command: list[str], text: str) -> bool:
            self.sent.append((command, text))
            return result
        return run

    def admit_at(self, at: float) -> None:
        _ = (self.paths.admission / "queue_times.jsonl").write_text(
            json.dumps({"kind": "admitted", "admitted_at": at, "need": GIB}, separators=(",", ":")) + "\n")

    def observe(self, queue: QueueSnapshot, now: float, *, accept: bool = True) -> head_stall.HeadStall | head_stall.NoStall:
        write_queue_snapshot(self.paths.admission, replace(queue.inputs, now=now), queue.policy)
        return head_stall.watch_once(self.paths, now, self.run_send(accept))

    def mock_send_outcomes(self, *outcomes: tuple[int, str] | RuntimeError) -> None:
        replies = iter(outcomes)

        def reply(command: list[str], *, input: str, **_options: object) -> subprocess.CompletedProcess[str]:
            self.sent.append((command, input))
            outcome = next(replies)
            if isinstance(outcome, RuntimeError):
                raise outcome
            status, header = outcome
            return subprocess.CompletedProcess(command, status, f"{header}: fixture\n", "")

        _ = self.enterContext(mock.patch.object(head_stall, "subprocess",
            SimpleNamespace(run=reply, SubprocessError=subprocess.SubprocessError)))

    def sent_recipients(self) -> list[str]:
        return [command[command.index("--to") + 1] for command, _ in self.sent]

    def test_a_head_that_cannot_fit_with_zero_build_use_names_the_largest_agent_sessions(self) -> None:
        agents = Path(os.environ["BUILDLOG_USER_CGROUP"]) / "app.slice" / "app-agents.slice"
        proc = agents.parents[2] / "proc"
        write_memory_group(agents, 14 * GIB)
        sessions = [(8, {"codex": 6_000_000, "zsh": 4_000}), (1, {"claude": 900_000}),
                    (3, {"claude": 2_000_000, "python3": 2_500_000}), (2, {"claude": 1_500_000})]
        for index, (size, programs) in enumerate(sessions):
            scope = agents / f"run-p{index}-i{index}.scope"
            write_memory_group(scope, size * GIB)
            pids = [100 * (index + 1) + offset for offset in range(len(programs))]
            for pid, (program, kib) in zip(pids, programs.items()):
                (proc / str(pid)).mkdir(parents=True)
                _ = (proc / str(pid) / "status").write_text(f"Name:\t{program}\nVmRSS:\t{kib} kB\nVmSwap:\t0 kB\n")
                _ = (proc / str(pid) / "comm").write_text(f"{program}\n")
            _ = (scope / "cgroup.procs").write_text("".join(f"{pid}\n" for pid in pids))
        _ = self.enterContext(mock.patch.object(head_stall, "PROC", proc))

        _ = self.observe(live_shortfall(18 * GIB), NOW)
        self.assertEqual(self.sent_recipients(), [HOLDER_ADDRESS])
        self.assertIn("\n".join([
            "The head cannot start with zero build use: natedev then has 15.1 GiB of room, 4.9 GiB short.",
            "Agent sessions hold 14.0 GiB, working set plus swap.",
            "Largest agent sessions:",
            "- codex (pid 100): 8.0 GiB",
            "- python3 (pid 301): 3.0 GiB",
            "- claude (pid 400): 2.0 GiB",
            "No queue event ends this wait. The head starts only when memory outside the build queue is freed.",
            *head_stall.ACT_NOW]),
            self.sent[0][1])

    def test_the_failed_alert_retries(self) -> None:
        self.mock_send_outcomes((3, "FAILED"), (0, "SENT"))
        write_queue_snapshot(self.paths.admission, STALLED.inputs, STALLED.policy)
        _ = head_stall.watch_once(self.paths, NOW)
        _ = head_stall.watch_once(self.paths, NOW + 60)
        self.assertEqual(self.sent_recipients(), [HOLDER_ADDRESS, HOLDER_ADDRESS])
        self.assertEqual(self.sent[0][0], self.sent[1][0])

    def test_missing_build_queue_duty_names_the_duty_for_the_console_owner(self) -> None:
        owner = replace(HOLDER, duties=())
        _ = write_config_fixture(conf.path("console"), f"owner.default={owner.id}\n")
        with mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner,))):
            _ = self.observe(STALLED, NOW)
        self.assertEqual(self.sent_recipients(), [f"staff:{owner.id}"])
        self.assertTrue(self.sent[0][1].startswith("No staff row holds build-queue-alerts;"))

    def test_a_queued_alert_does_not_repeat(self) -> None:
        self.mock_send_outcomes((1, "QUEUED"))
        write_queue_snapshot(self.paths.admission, STALLED.inputs, STALLED.policy)
        _ = head_stall.watch_once(self.paths, NOW)
        _ = head_stall.watch_once(self.paths, NOW + 60)
        self.assertEqual(self.sent_recipients(), [HOLDER_ADDRESS])
        self.assertEqual([argv[argv.index("--key") + 1] for argv, _ in self.sent],
                         [f"head-stall-{NOW - 3 * 3600}"])

    def test_pending_and_retry_outcomes_retry_until_acceptance(self) -> None:
        self.mock_send_outcomes((5, "PENDING"), (6, "RETRY"), (0, "KEPT"))
        write_queue_snapshot(self.paths.admission, STALLED.inputs, STALLED.policy)
        _ = head_stall.watch_once(self.paths, NOW)
        self.assertFalse(self.paths.state.exists())
        _ = head_stall.watch_once(self.paths, NOW + 60)
        _ = head_stall.watch_once(self.paths, NOW + 120)
        self.assertEqual(self.sent_recipients(), [HOLDER_ADDRESS] * 3)

    def test_four_heads_in_one_stall_alert_the_holder_once(self) -> None:
        self.admit_at(NOW - 32 * 60)
        for index, minutes in enumerate((0, 18, 19, 32)):
            now = NOW + minutes * 60
            head = waiter(NOW - 2 * 3600)
            head.update(pid=head["pid"] + index, start_time=str(100 + index))
            queue = snapshot([head], STALLED.inputs.running)
            stall = self.observe(queue, now)
            self.assertIsInstance(stall, head_stall.HeadStall)

        self.assertEqual([command[command.index("--to") + 1] for command, _ in self.sent], [HOLDER_ADDRESS])

    def test_one_alert_per_stall_and_a_new_stall_alerts_again(self) -> None:
        _ = self.observe(STALLED, NOW)
        self.assertEqual(len(self.sent), 1)
        _ = self.observe(STALLED, NOW + 60)
        self.assertEqual(len(self.sent), 1)
        admission = NOW + 120
        self.admit_at(admission)
        self.assertEqual(self.observe(STALLED, admission), head_stall.NoStall())
        self.assertEqual(len(self.sent), 1)
        later = self.observe(STALLED, admission + LIMIT)
        assert isinstance(later, head_stall.HeadStall)
        self.assertEqual(len(self.sent), 2)
        command, text = self.sent[-1]
        self.assertEqual(command[command.index("--to") + 1], HOLDER_ADDRESS)
        self.assertEqual(command[command.index("--key") + 1], f"head-stall-{admission}")
        self.assertEqual(text, head_stall.builds_text(later))

    def test_failed_sends_retry_on_the_next_minute(self) -> None:
        last_start = NOW - 3600 + 0.25
        self.admit_at(last_start)
        _ = self.observe(STALLED, NOW, accept=False)
        self.assertFalse(self.paths.state.exists())
        _ = self.observe(STALLED, NOW + 60)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(json.loads(self.paths.state.read_text())["alerted"], {DUTY: last_start})

    def test_a_snapshot_gap_and_an_older_holder_do_not_repeat_an_alert(self) -> None:
        later_holder = replace(holder(NOW - 3600), pid=706238)
        queue = snapshot([waiter(NOW - 3600)], (*STALLED.inputs.running, later_holder))
        self.assertIsInstance(self.observe(queue, NOW), head_stall.HeadStall)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(head_stall.watch_once(self.paths, NOW + 180, self.run_send(True)), head_stall.NoStall())
        self.assertIsInstance(self.observe(STALLED, NOW + 240), head_stall.HeadStall)
        self.assertEqual(len(self.sent), 1)

    def test_a_legacy_stall_record_allows_the_first_duty_alert(self) -> None:
        last_start = NOW - 3600 + 0.25
        self.admit_at(last_start)
        for saved in (f"1618939:19509458:{int(last_start)}", last_start):
            with self.subTest(saved=saved):
                _ = self.paths.state.write_text(json.dumps({"alerted": saved, "at": NOW}))
                self.assertIsInstance(self.observe(STALLED, NOW + 60), head_stall.HeadStall)
                self.assertEqual(self.sent_recipients(), [HOLDER_ADDRESS])
                self.sent.clear()
                self.assertIsInstance(self.observe(STALLED, NOW + 120), head_stall.HeadStall)
                self.assertEqual(self.sent, [])

    def space_sends(self) -> list[tuple[str, str, str]]:
        return [(command[command.index("--to") + 1], command[command.index("--key") + 1], text)
                for command, text in self.sent]

    def space_alert(self) -> object:
        return cast(dict[str, object], json.loads(self.paths.state.read_text())).get("space_alert")

    def test_a_low_build_disk_with_a_waiting_step_alerts_the_holder_once(self) -> None:
        queue = low_disk([waiter(NOW)])
        hold = head_stall.find_space_hold(queue)
        assert isinstance(hold, head_stall.SpaceHold)
        self.assertEqual((hold.free_gib, hold.floor_gib, hold.waiting), (140, 150, 1))
        text = head_stall.space_alert_text(hold)
        self.assertEqual(text, "/build has 140 GiB free, below the 150 GiB floor. 1 local step waits; "
                         + "no local step starts until /build is at the floor. "
                         + "Head: nextest in lfo-trigger-fires-bc6b76 needs 15.0 GiB.")
        self.assertIsInstance(self.observe(queue, NOW), head_stall.NoStall)
        _ = self.observe(low_disk([waiter(NOW)], 120), NOW + 60)
        key = f"build-space-low-{NOW}"
        self.assertEqual(self.space_sends(), [(HOLDER_ADDRESS, key, text)])
        self.assertEqual(self.space_alert(),
                         {"since": NOW, "floor_gib": 150, "alerted": {DUTY: NOW}, "cleared": {}})

    def test_a_low_build_disk_without_a_local_waiter_does_not_alert(self) -> None:
        _ = self.observe(low_disk([]), NOW)
        self.assertEqual(self.sent, [])
        self.assertFalse(self.paths.state.exists())

    def test_a_stale_snapshot_neither_alerts_nor_clears(self) -> None:
        silence = conf.read("build_admission").number("silence_seconds")
        write_queue_snapshot(self.paths.admission, low_disk([waiter(NOW)]).inputs, STALLED.policy)
        _ = head_stall.watch_once(self.paths, NOW + silence + 1, self.run_send(True))
        self.assertEqual(self.sent, [])
        _ = self.observe(low_disk([waiter(NOW)]), NOW)
        fine = snapshot([waiter(NOW)], ())
        write_queue_snapshot(self.paths.admission, fine.inputs, fine.policy)
        _ = head_stall.watch_once(self.paths, NOW + silence + 1, self.run_send(True))
        self.assertEqual(len(self.sent), 1)
        self.assertIsInstance(self.space_alert(), dict)

    def test_the_clear_line_goes_once_to_the_duty_holder(self) -> None:
        _ = self.observe(low_disk([waiter(NOW)]), NOW)
        self.sent.clear()
        fine = snapshot([waiter(NOW)], ())
        _ = self.observe(fine, NOW + 60)
        _ = self.observe(fine, NOW + 120)
        text = head_stall.space_clear_text(150)
        self.assertEqual(text, "/build is at or above the 150 GiB floor again; local steps can start.")
        key = f"build-space-clear-{NOW}"
        self.assertEqual(self.space_sends(), [(HOLDER_ADDRESS, key, text)])
        self.assertIsNone(self.space_alert())

    def test_a_failed_send_retries_in_the_same_period(self) -> None:
        def fail_once(command: list[str], text: str) -> bool:
            self.sent.append((command, text))
            return len(self.sent) > 1
        for now in (NOW, NOW + 60, NOW + 120):
            write_queue_snapshot(self.paths.admission, replace(low_disk([waiter(NOW)]).inputs, now=now),
                                 STALLED.policy)
            _ = head_stall.watch_once(self.paths, now, fail_once)
        key = f"build-space-low-{NOW}"
        self.assertEqual([(recipient, sent_key) for recipient, sent_key, _ in self.space_sends()],
                         [(HOLDER_ADDRESS, key)] * 2)

    def test_a_period_with_no_delivered_alert_ends_without_a_clear_line(self) -> None:
        _ = self.observe(low_disk([waiter(NOW)]), NOW, accept=False)
        self.assertEqual(len(self.sent), 1)
        _ = self.observe(snapshot([waiter(NOW)], ()), NOW + 60)
        self.assertEqual(len(self.sent), 1)
        self.assertIsNone(self.space_alert())

    def test_a_new_low_period_after_a_clear_alerts_again(self) -> None:
        _ = self.observe(low_disk([waiter(NOW)]), NOW)
        _ = self.observe(snapshot([waiter(NOW)], ()), NOW + 60)
        self.sent.clear()
        _ = self.observe(low_disk([waiter(NOW)]), NOW + 120)
        key = f"build-space-low-{NOW + 120}"
        self.assertEqual([(recipient, sent_key) for recipient, sent_key, _ in self.space_sends()],
                         [(HOLDER_ADDRESS, key)])

    def test_a_space_alert_keeps_the_stall_alert_record(self) -> None:
        _ = self.observe(STALLED, NOW)
        alerted = cast(dict[str, object], json.loads(self.paths.state.read_text()))["alerted"]
        _ = self.observe(low_disk([waiter(NOW)]), NOW + 60)
        record = cast(dict[str, object], json.loads(self.paths.state.read_text()))
        self.assertEqual(record["alerted"], alerted)
        self.assertIsInstance(record["space_alert"], dict)

    def test_state_write_failure_after_a_send_reports_once(self) -> None:
        diagnostics = StringIO()
        self.mock_send_outcomes((0, "SENT"), (0, "SENT"))
        write_queue_snapshot(self.paths.admission, STALLED.inputs, STALLED.policy)
        attempts: list[list[str]] = []

        def fail_write(_path: Path, _text: str) -> None:
            self.assertEqual(diagnostics.getvalue(), "")
            attempts.append(self.sent_recipients())
            raise OSError("fixture cannot write alert state")

        with (mock.patch.object(sample, "sample", return_value=sample.SampleTaken(NOW, "natedev")),
              mock.patch.object(machine_watch, "watch_once"),
              mock.patch.object(machine_watch, "watch_paths"),
              mock.patch.object(machine_facts, "sample_once"),
              mock.patch.object(head_stall, "default_paths", return_value=self.paths),
              mock.patch.object(head_stall, "write_text_atomic", side_effect=fail_write),
              redirect_stderr(diagnostics)):
            self.assertEqual(cli.main(["sample"]), 0)
        self.assertEqual(attempts, [[HOLDER_ADDRESS]])
        self.assertEqual(diagnostics.getvalue().splitlines(),
                         ["buildlog sample: head-stall check failed: fixture cannot write alert state"])


if __name__ == "__main__":
    _ = unittest.main()
