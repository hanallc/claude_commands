"""Use private process trees and message delivery for Builds stop actions."""
from __future__ import annotations

from argparse import Namespace
from collections.abc import Callable, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, AbstractContextManager, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone, tzinfo
from decimal import Decimal
import fcntl
from io import StringIO
from itertools import count
import json
import os
from pathlib import Path
import select
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import IO, ClassVar, Literal, cast, override
import unittest
from unittest.mock import ANY, MagicMock, call, patch
from urllib.parse import parse_qsl, urlencode
from zoneinfo import ZoneInfo

from scripts.aws_target import config as aws_config
from scripts.aws_target.controller_lock import control_lock
from scripts.agents import detached_run_process, detached_runs, worker_lifecycle
from scripts.agents import detached_wait_test_support as waiter_fixture
from scripts.aws_target import cloud_gate, cloud_gate_run, gpu_size_trial, ledger
from scripts.aws_target.ledger_test_support import install_aws_fixture_settings
from scripts.build_hold.owning_session import OwningSession
from scripts.build_queue import admission_client, admission_records as records, admission_wire
from scripts.build_queue import ci_runs, execution_identity, kill_action, placement, queue_view
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, StepJob, VerifyCall
from scripts.build_queue.queue_fixture import write_process
from scripts.build_queue.scope_activity import LiveBuildRun, NoLiveBuildRun
from scripts.build_queue.test_memory_feed import captured_reading, reservation_reading
from scripts.buildlog import ci, store
from scripts.direct import progress_history
from scripts.herdr import turn_end, worker_panes
from scripts.lib import atomic_file, boot_identity, conf, limit_stops, process_group, process_start, process_stop, scratch, waits
from scripts.lib.build_steps import CommandUnreadable, command_program, live_process_arguments, read_step_names
from scripts.lib.fork_test_support import forked_main
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint import memory_admit
from scripts.lint.memory_test_support import admission_policy_fixture
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test import claim_state
from scripts.message import review_hold, send, send_budget
from scripts.production import land_queue, land_runs, staff
from scripts.review_links import send_hold


def wait_for_zombie(process: Path) -> None:
    """Wait until an unreaped child of the test ends."""
    deadline = time.monotonic() + TEST_HANG_GUARD_SECS
    while (process / "stat").read_text().rsplit(") ", 1)[1].split()[0] != "Z":
        if time.monotonic() > deadline:
            raise AssertionError(f"{process.name} did not end")
        time.sleep(0.01)


LEGACY_GATE = ('read -r ready || exit 125; watcher_python=$1 watcher_script=$2; shift 2; '
               '(read -r end) <&0 & exec 0</dev/null; exec "$@"')

# verify.sh holds its step in bash.
HOLDING_VERIFY = """\
trap 'kill $step; wait $step; exit 143' TERM
sleep 300 & step=$!
echo ready
wait $step
"""
# verify.sh replaces itself with the real wait.sh until its step ends, as exec_verify_wait does. wait.sh installs
# its stop traps before it prints the followed file.
WAITING_VERIFY = f"""\
if [[ "${{WAIT_RESUME:-}}" == "$0.state" ]]; then [[ "$WAIT_END" == 'stopped TERM' ]] && exit 143; exit 1; fi
sleep 300 & step=$!
echo ready > "$0.ready"
exec bash {shlex.quote(str(waits.WAIT_SHELL))} --interval 0.05 --pid "$step" --follow "$0.ready" \\
    --on-stop "kill $step" --finish "env WAIT_RESUME=$0.state bash $0 test"
"""
# The queue place holds its program in Python.
HOLDING_PLACE = "import subprocess\nchild = subprocess.Popen(['sleep', '300'])\nprint('ready', flush=True)\nraise SystemExit(child.wait())\n"
# The queue place replaces itself with its real Bash wait and the real wait.sh.
WAITING_PLACE = f"""\
import os, subprocess, sys
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})
from scripts.build_queue import queue_place
child = subprocess.Popen(['sleep', '300'])
ready, arguments = Path(__file__).with_name('ready'), Path(__file__).with_name('arguments')
_ = ready.write_text('ready\\n')
words = ('--interval', '0.05', '--pid', str(child.pid), '--follow', str(ready), '--on-stop',
         f'kill {{child.pid}} 2>/dev/null')
_ = arguments.write_bytes(b''.join(word.encode() + b'\\0' for word in words))
queue_place.exec_bash_wait(['cargo', 'build'], {{
    **os.environ, 'BASH_ENV': str(queue_place.ADMIT_WAIT_SCRIPT), 'QUEUE_PLACE_ADMIT': str(arguments),
    'QUEUE_PLACE_WAIT_SH': str(queue_place.WAIT_SCRIPT)}})
"""


read_gate_targets = kill_action.live_gate_targets
read_merge_targets = kill_action.live_merge_targets
read_ci_targets = kill_action.live_ci_targets
read_kept_targets = kill_action.live_kept_targets

CI_STARTED = 1_700_000_100.0
CI_RUN = records.GitHubRun("fixture/repo", 7, 2)
NO_JOBS = ci_runs.RunnerJobs()


def github_run(status: str, conclusion: str | None = None) -> ci.GhRun:
    return {"id": CI_RUN.run_id, "run_attempt": CI_RUN.attempt, "name": "CI", "event": "push", "head_branch": "main",
            "head_sha": "a" * 40, "status": status, "conclusion": conclusion, "created_at": "2023-11-14T22:13:00Z",
            "run_started_at": None, "updated_at": "2023-11-14T22:13:00Z", "html_url": ""}


def github_job(runner: str = "hana-linux-2", label: str = "Linux", started: float = CI_STARTED - 10) -> ci.GhJob:
    return {"id": 1, "name": "test", "status": "in_progress", "conclusion": None, "created_at": None,
            "started_at": datetime.fromtimestamp(started, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "completed_at": None, "runner_name": runner, "labels": ["self-hosted", label]}


class FakeGitHub:
    """Hold the GitHub answers for one CI Kill and record each cancel request."""

    def __init__(self) -> None:
        self.signed_in: bool = True
        self.state: ci.GhRun | ci.GhError = github_run("in_progress")
        self.jobs: list[ci.GhJob] = [github_job()]
        self.cancel_error: Exception | None = None
        self.cancels: list[tuple[str, int]] = []

    def warm(self) -> bool:
        return self.signed_in

    def attempt_run(self, repository: str, run_id: int, attempt: int) -> ci.GhRun:
        assert records.GitHubRun(repository, run_id, attempt) == CI_RUN
        if isinstance(self.state, ci.GhError):
            raise self.state
        return self.state

    def running_jobs(self, repository: str, run_id: int, attempt: int) -> list[ci.GhJob]:
        assert records.GitHubRun(repository, run_id, attempt) == CI_RUN
        return self.jobs

    def cancel_run(self, repository: str, run_id: int) -> None:
        self.cancels.append((repository, run_id))
        if self.cancel_error is not None:
            raise self.cancel_error


class ServerStopped(BaseException):
    """End the server during a stop. No error handler of the product catches it."""


# copies.py passes TERM to its command and ends after it.
HOLDING_COPIES = """\
import signal, subprocess, sys
def finish(*_):
    child.terminate()
    child.wait()
    sys.exit(143)
signal.signal(signal.SIGTERM, finish)
child = subprocess.Popen(sys.argv[3:])
signal.pause()
"""


class KillActionTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())))
        _ = self.enterContext(patch.object(process_stop, "CGROUP_ROOT", self.root / "cgroups"))
        # Each test owns its message state and sends nothing, so no test reads the machine's message state.
        _ = self.enterContext(patch.object(send, "STATE", self.root / "message"))
        _ = self.enterContext(patch.object(review_hold, "request_kept_delivery"))
        _ = self.enterContext(patch.object(send, "delivery_timeout", return_value=1.0))
        _ = self.enterContext(patch.object(send, "send", return_value=send.Result("sent", "fixture delivery")))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state")})))
        # The test run source reads the machine's live queue; a test that needs it patches it again.
        _ = self.enterContext(patch.object(kill_action, "live_gate_targets", return_value={}))
        # These sources read the live queue, the live Mac reading and the live merge runs.
        _ = self.enterContext(patch.object(kill_action, "live_merge_targets", return_value={}))
        _ = self.enterContext(patch.object(kill_action, "live_ci_targets", return_value={}))
        _ = self.enterContext(patch.object(kill_action, "live_kept_targets", return_value={}))

    def assert_queued_result(self, path: Path) -> None:
        record = worker_lifecycle.read_json_object(path)
        mailbox = send.queue_path(send.staff_queue_key(staff.StaffId(str(record["staff_id"]))))
        entry, = send.read_queue(mailbox)
        self.assertEqual(entry["key"], "detached-run:" + path.stem)
        self.assertIn(f"exit {record['exit_code']}", entry["text"])

    def launch_record(self, caller: detached_runs.Caller, command: list[str],
                      launch_supervisor: Callable[[list[str], IO[bytes]], object]) -> Path:
        runs = self.root / detached_runs.DETACHED_RUNS_DIR
        before = set(runs.glob("*.json"))
        _ = write_config_fixture(self.root / "detached_runs.conf")
        _ = write_config_fixture(self.root / "send.conf")
        _ = write_config_fixture(self.root / "user_zone.conf")
        _ = write_config_fixture(self.root / "machines.conf")
        popen = cast(Callable[..., subprocess.Popen[bytes]], subprocess.Popen)

        def launch(argv: list[str], **options: object) -> object:
            if len(argv) == 3 and Path(argv[0]).name == "detached_wait.sh":
                return launch_supervisor(argv, cast(IO[bytes], options["stdout"]))
            return popen(argv, **options)

        with (patch.object(detached_runs, "caller_from_environment", return_value=caller),
              patch.object(subprocess, "Popen", side_effect=launch),
              patch.dict(os.environ, {"CONF_DIR": str(self.root)}),
              redirect_stdout(StringIO())):
            self.assertEqual(detached_runs.command_start(Namespace(
                session_dir=str(self.root), command=command, kind=detached_runs.DetachedRunKind.OTHER)), 0)
        (path,) = set(runs.glob("*.json")) - before
        return path

    def detached_target(self, *, name: str = "impl3", role: str = "worker",
                        step: str = "check", published: bool = True,
                        verify: bool = False) -> kill_action.KillTarget[kill_action.KillCandidate]:
        recipient = staff.StaffId("fixture")
        supervisor = os.getpid()
        started = process_start.process_start(supervisor)
        assert isinstance(started, process_start.Started)
        command = ["bash", "/fixture/verify.sh", "lint", "+", "test"] if verify else ["cargo", step]
        record = self.launch_record(detached_runs.DirectorCaller(name, recipient), command,
                                    lambda _argv, _log: SimpleNamespace(pid=supervisor))
        run_slice: process_stop.RunSliceIdentity = {"unit": "builds-detached-fixture.slice", "device": 1, "inode": 2,
            "path": "/user.slice/builds.slice/builds-detached.slice/builds-detached-fixture.slice"}
        route = kill_action.DetachedCommand(record, 17, "123", supervisor, started.start, run_slice)
        run = kill_action.KillCandidate(17, "123", 17, "123", "session", step, "at")
        target = kill_action.KillTarget(run, route, recipient, f"{name}, {role}", name, role)
        if published:
            self.write_run(target)
        return target

    def write_run(self, target: kill_action.KillTarget, **fields: object) -> None:
        route = target.route
        record = worker_lifecycle.read_json_object(route.record)
        record.update({"command_slice": route.run_slice, "completion_after_slice_cleanup": True,
                       "supervisor_started": route.supervisor_start, **fields})
        _ = route.record.write_text(json.dumps(record))

    def expire_run(self, target: kill_action.KillTarget) -> None:
        path = target.route.record
        record = worker_lifecycle.read_json_object(path)
        record["finished_at"] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        _ = path.write_text(json.dumps(record))

    def finish_run(self, target: kill_action.KillTarget, **fields: object) -> None:
        path = target.route.record
        if fields:
            record = worker_lifecycle.read_json_object(path)
            record.update(fields)
            _ = path.write_text(json.dumps(record))

        with patch.object(detached_runs, "_finish_command_slice"):
            self.assertEqual(waiter_fixture.finish(path, 143), 0)
        self.assertEqual(worker_lifecycle.read_json_object(path)["status"], "finished")

    def saved_action(self, target: kill_action.KillTarget) -> kill_action.SavedKillAction:
        path = self.root / ".review-link-build-kill" / f"{target.candidate.reference}.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        return admission_wire.parse_record(path.read_text(), kill_action.SavedKillAction)

    def resume(self, *, expect_recovery: bool = True, expect_pending: bool = False) -> kill_action.KillResult:
        resumed = kill_action.KillActions(self.root)
        workers: list[threading.Thread] = []
        start = threading.Thread.start

        def record_thread(thread: threading.Thread) -> None:
            if thread.name == kill_action.RECOVERY_THREAD:
                workers.append(thread)
            start(thread)

        with (patch.object(threading.Thread, "start", new=record_thread),
              patch.object(kill_action, "live_targets", return_value={})):
            resumed.resume()
            self.assertEqual(len(workers), int(expect_recovery))
            if expect_recovery:
                (worker,) = workers
                worker.join(TEST_HANG_GUARD_SECS)
                self.assertFalse(worker.is_alive())
            if not expect_pending:
                first_workers = workers.copy()
                resumed = kill_action.KillActions(self.root)
                resumed.resume()
                self.assertEqual(workers, first_workers)
            offers, (result,) = resumed.options(15)
            self.assertEqual(offers, {})
        return result

    def test_outside_detached_command_requires_its_verified_route(self) -> None:
        queued, table, scope = self.scoped_target()
        run = kill_action.OutsideKillCandidate(queued.candidate.holder_pid, queued.candidate.holder_start, "test.py")
        self.assertEqual(kill_action.outside_stop_route(run, queued.recipient), queued.route)
        proc = kill_action.PROC / str(run.row_pid)
        _ = (proc / "cgroup").write_text(f"0::{scope.parent.with_name('other.slice') / scope.name}\n")
        self.assertIsInstance(kill_action.outside_stop_route(run, queued.recipient), kill_action.NoStopRoute)
        _ = (proc / "cgroup").write_text(f"0::{scope}\n")
        _ = (proc / "environ").write_text("")
        self.assertIsInstance(kill_action.outside_stop_route(run, queued.recipient), kill_action.NoStopRoute)
        _ = (proc / "cgroup").write_text("0::/app.slice/app-agents.slice/test.scope\n")
        self.assertEqual(kill_action.outside_stop_route(run, queued.recipient), kill_action.OutsideCommandTree())

        def current_targets(_reads: kill_action.LiveReads) -> dict[str, kill_action.OutsideKillTarget]:
            route = kill_action.outside_stop_route(run, queued.recipient)
            if isinstance(route, kill_action.NoStopRoute):
                return {}
            return {run.reference: kill_action.OutsideKillTarget(
                run, route, queued.recipient, queued.starter, queued.recipient_name, queued.recipient_role)}

        other_pid = 19
        other = kill_action.PROC / str(other_pid)
        sibling_scope = process_stop.CGROUP_ROOT / scope.parent.relative_to("/") / "gate.scope"
        sibling_scope.mkdir()
        siblings = sibling_scope / "cgroup.procs"
        _ = siblings.write_text("")
        with (patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "stop_outside_tree") as stop_tree,
              patch.object(detached_runs, "stop_command") as stop_record):
            for detached, command in (
                (False, b"python3\0-X\0dev\0/fixture/gate.py\0--affected\0"),
                (True, b"python3\0/fixture/copies.py\0run\0--repo\0fixture\0"),
            ):
                with self.subTest(detached=detached):
                    if detached:
                        _ = (proc / "cgroup").write_text(f"0::{scope}\n")
                        _ = (proc / "environ").write_text(f"UNIT_DETACHED_RECORD={queued.route.record}\0")
                    actions = kill_action.KillActions(self.root, current_targets)
                    offers, _ = actions.options(15)
                    parent = queued.route.group if detached else run.row_pid
                    write_process(kill_action.PROC, other_pid, parent=parent, start="125")
                    table[other_pid] = memory_admit.ProcessIdentity(parent, "125")
                    _ = (other / "cmdline").write_bytes(command)
                    if detached:
                        _ = siblings.write_text(f"{other_pid}\n")
                    self.assertEqual(actions.options(15), ({}, []))
                    self.assertIsInstance(actions.stop(run.reference, offers[run.reference]["handle"], ""),
                                          kill_action.NoStopRoute)
                    del table[other_pid]
                    (other / "stat").unlink()
            stop_tree.assert_not_called()
            stop_record.assert_not_called()

    @unittest.skipUnless(process_stop.supported(), "The test needs Linux pidfds")
    def test_outside_kill_refuses_a_reused_pid(self) -> None:
        with subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"]) as process:
            try:
                started = process_start.process_start(process.pid)
                assert isinstance(started, process_start.Started)
                run = kill_action.OutsideKillCandidate(process.pid, str(int(started.start) + 1), "test.py")
                self.install_outside_stop_graces()
                with patch.object(signal, "pidfd_send_signal") as sent:
                    self.assertEqual(kill_action.stop_outside_tree(run),
                                     kill_action.OutsideIdentityUnconfirmed("The command PID changed before the stop."))
                sent.assert_not_called()
                self.assertIsNone(process.poll())
            finally:
                process.kill()

    def install_outside_stop_graces(self) -> None:
        _ = write_config_fixture(self.root / "shutdown.conf", "stop_grace_seconds=1\nkill_grace_seconds=1")
        _ = write_config_fixture(self.root / "user_zone.conf")
        # A limit stop line goes to the fixture state folder, never to the live record.
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(self.root),
                                                                   "XDG_STATE_HOME": str(self.root / "state")})))

    def grace_stops(self) -> list[str]:
        """The work text of each limit stop line in the fixture record."""
        path = limit_stops.record_path()
        lines = path.read_text().splitlines() if path.exists() else []
        return [cast(dict[str, str], json.loads(line))["work"] for line in lines]

    def outside_stop_fixture(self) -> Path:
        self.install_outside_stop_graces()
        proc = self.root / "proc"
        write_process(proc, 810, parent=1, start="200")
        _ = (proc / "810/cmdline").write_bytes(b"python3\0-m\0unittest\0")
        _ = self.enterContext(patch.object(kill_action, "PROC", proc))
        return proc

    def pin_fixture_process(self, process: process_stop.ProcessLifetime) -> AbstractContextManager[int]:
        if not kill_action.live(process.pid, process.start):
            raise ProcessLookupError(process.pid)
        return nullcontext(process.pid)

    def test_outside_tree_refuses_a_later_child_of_a_reused_parent_pid(self) -> None:
        proc = self.outside_stop_fixture()
        write_process(proc, 811, parent=1, start="202")
        write_process(proc, 812, parent=811, start="203")
        observed = {810: memory_admit.ProcessIdentity(1, "200"),
                    811: memory_admit.ProcessIdentity(810, "201"),
                    812: memory_admit.ProcessIdentity(811, "203")}
        run = kill_action.OutsideKillCandidate(810, "200", "test.py")
        with (patch.object(memory_admit, "process_table", return_value=observed),
              patch.object(process_stop, "pin_process", side_effect=self.pin_fixture_process),
              patch.object(signal, "pidfd_send_signal") as sent):
            self.assertEqual(kill_action.stop_outside_tree(run),
                             kill_action.OutsideIdentityUnconfirmed("Cannot verify the process tree at pid 812."))
        sent.assert_not_called()

    def test_outside_tree_checks_a_reparented_child_under_a_reused_pid(self) -> None:
        proc = self.outside_stop_fixture()
        run = kill_action.OutsideKillCandidate(810, "200", "test.py")
        before = {810: memory_admit.ProcessIdentity(1, "200"), 811: memory_admit.ProcessIdentity(810, "201")}
        after = {811: memory_admit.ProcessIdentity(1, "203"), 812: memory_admit.ProcessIdentity(811, "202")}

        for child_live in (False, True):
            with self.subTest(child_live=child_live):
                write_process(proc, 811, parent=810, start="201")
                _ = (proc / "811/cmdline").write_bytes(b"python3\0-m\0unittest\0")
                reused = False
                paused: set[int] = set()

                def read_table(_proc: Path) -> dict[int, memory_admit.ProcessIdentity]:
                    if not reused:
                        return before
                    # The snapshot retains the child's old parent after it reparents.
                    if child_live:
                        write_process(proc, 812, parent=1, start="202")
                    write_process(proc, 811, parent=1, start="203")
                    return after

                def pidfd_live(pid: int) -> bool:
                    return not reused and pid in before

                def send(descriptor: int, number: int) -> None:
                    nonlocal reused
                    if number == signal.SIGSTOP:
                        paused.add(descriptor)
                    if number == signal.SIGCONT:
                        paused.remove(descriptor)
                    if descriptor == run.row_pid and number == signal.SIGTERM:
                        reused = True

                with (patch.object(memory_admit, "process_table", side_effect=read_table),
                      patch.object(process_stop, "pin_process", side_effect=self.pin_fixture_process),
                      patch.object(kill_action, "pidfd_live", side_effect=pidfd_live),
                      patch.object(kill_action, "outside_process_stopped", side_effect=paused.__contains__),
                      patch.object(signal, "pidfd_send_signal", side_effect=send) as sent):
                    expected = (kill_action.OutsideIdentityUnconfirmed("Cannot verify the process tree at pid 812.")
                                if child_live else kill_action.OutsideTreeEmpty())
                    self.assertEqual(kill_action.stop_outside_tree(run), expected)
                self.assertEqual(sent.call_args_list, [call(811, signal.SIGSTOP), call(810, signal.SIGSTOP),
                                                       call(811, signal.SIGTERM), call(810, signal.SIGTERM),
                                                       call(810, signal.SIGCONT), call(811, signal.SIGCONT)])

    def test_outside_tree_reports_a_live_child_when_its_parent_exits_during_the_scan(self) -> None:
        proc = self.outside_stop_fixture()
        write_process(proc, 811, parent=810, start="201")
        write_process(proc, 812, parent=811, start="202")
        observed = {810: memory_admit.ProcessIdentity(1, "200"),
                    811: memory_admit.ProcessIdentity(810, "201"),
                    812: memory_admit.ProcessIdentity(811, "202")}
        run = kill_action.OutsideKillCandidate(810, "200", "test.py")
        open_pids: set[int] = set()
        exited: set[int] = set()

        @contextmanager
        def pin(process: process_stop.ProcessLifetime) -> Generator[int]:
            with self.pin_fixture_process(process) as descriptor:
                open_pids.add(process.pid)
                if process.pid == 812:
                    self.assertIn(811, open_pids)
                    # A stat read can still describe the parent after its pidfd reports exit.
                    exited.add(811)
                try:
                    yield descriptor
                finally:
                    open_pids.remove(process.pid)

        def pidfd_live(pid: int) -> bool:
            return pid in open_pids and pid not in exited

        with (patch.object(memory_admit, "process_table", return_value=observed),
              patch.object(process_stop, "pin_process", side_effect=pin),
              patch.object(kill_action, "pidfd_live", side_effect=pidfd_live),
              patch.object(signal, "pidfd_send_signal") as sent):
            self.assertEqual(kill_action.stop_outside_tree(run),
                             kill_action.OutsideIdentityUnconfirmed("Cannot verify the process tree at pid 812."))
        self.assertEqual(open_pids, set())
        sent.assert_not_called()

    def test_outside_tree_rereads_the_child_parent_after_opening_the_pidfd(self) -> None:
        proc = self.outside_stop_fixture()
        write_process(proc, 811, parent=810, start="200")
        observed = {810: memory_admit.ProcessIdentity(1, "200"),
                    811: memory_admit.ProcessIdentity(810, "200")}
        run = kill_action.OutsideKillCandidate(810, "200", "test.py")

        def pin(process: process_stop.ProcessLifetime) -> AbstractContextManager[int]:
            if process.pid == 811:
                write_process(proc, 811, parent=1, start="200")
            return self.pin_fixture_process(process)

        with (patch.object(memory_admit, "process_table", return_value=observed),
              patch.object(process_stop, "pin_process", side_effect=pin),
              patch.object(kill_action, "pidfd_live", return_value=True),
              patch.object(signal, "pidfd_send_signal") as sent):
            self.assertEqual(kill_action.stop_outside_tree(run),
                             kill_action.OutsideIdentityUnconfirmed("Cannot verify the process tree at pid 811."))
        sent.assert_not_called()

    def test_outside_tree_keeps_a_child_from_the_final_term_scan(self) -> None:
        proc = self.outside_stop_fixture()
        write_process(proc, 811, parent=810, start="201")
        write_process(proc, 812, parent=810, start="202")
        _ = (proc / "812/cmdline").write_bytes(b"python3\0-m\0unittest\0")
        run = kill_action.OutsideKillCandidate(810, "200", "test.py")
        root = {810: memory_admit.ProcessIdentity(1, "200")}
        empty: dict[int, memory_admit.ProcessIdentity] = {}
        # Process 811 outlives the TERM grace: one limit stop line names the command.
        grace_stop = (limit_stops.ConfigLimit("shutdown", "stop_grace_seconds"),
                      float(conf.read("shutdown").text("stop_grace_seconds")), "test.py command (pid 810) still ran after SIGTERM")
        for gate_pid, already_stopped in ((None, False), (810, False), (811, False), (810, True)):
            with self.subTest(gate_pid=gate_pid, already_stopped=already_stopped):
                for pid in (810, 811):
                    _ = (proc / str(pid) / "cmdline").write_bytes(b"python3\0-m\0unittest\0")
                initial = {**root, 812: memory_admit.ProcessIdentity(810, "202")} if already_stopped else root
                paused = {812} if already_stopped else set[int]()
                snapshots = iter((initial, root, {**root, 811: memory_admit.ProcessIdentity(810, "201")},
                                  {811: memory_admit.ProcessIdentity(1, "201")}, empty))
                current: dict[int, memory_admit.ProcessIdentity] = {}

                def read_table(_proc: Path) -> dict[int, memory_admit.ProcessIdentity]:
                    nonlocal current
                    current = next(snapshots)
                    return current

                def pidfd_live(pid: int) -> bool:
                    return pid in current

                def send(pid: int, number: int) -> None:
                    if number == signal.SIGSTOP:
                        if pid == gate_pid:
                            # The command changes before SIGSTOP takes effect.
                            _ = (proc / str(pid) / "cmdline").write_bytes(b"python3\0/fixture/gate.py\0--affected\0")
                        paused.add(pid)
                    if number == signal.SIGCONT:
                        paused.remove(pid)

                with (patch.object(memory_admit, "process_table", side_effect=read_table),
                      patch.object(process_stop, "pin_process", side_effect=self.pin_fixture_process),
                      patch.object(kill_action, "pidfd_live", side_effect=pidfd_live),
                      patch.object(kill_action, "outside_process_stopped", side_effect=paused.__contains__),
                      patch.object(signal, "pidfd_send_signal", side_effect=send) as sent,
                      patch.object(limit_stops, "record") as limit_stop,
                      patch.object(time, "monotonic", side_effect=count())):
                    result = kill_action.stop_outside_tree(run)
                term = [call(810, signal.SIGSTOP), call(810, signal.SIGTERM), call(810, signal.SIGCONT)]
                if gate_pid == 810:
                    self.assertIsInstance(result, kill_action.OutsideIdentityUnconfirmed)
                    self.assertEqual(sent.call_args_list, [call(810, signal.SIGSTOP), call(810, signal.SIGCONT)])
                    limit_stop.assert_not_called()
                elif gate_pid == 811:
                    self.assertIsInstance(result, kill_action.OutsideIdentityUnconfirmed)
                    self.assertEqual(sent.call_args_list, [*term, call(811, signal.SIGSTOP), call(811, signal.SIGCONT)])
                    limit_stop.assert_called_once_with(*grace_stop)
                else:
                    self.assertEqual(result, kill_action.OutsideTreeEmpty())
                    self.assertEqual(sent.call_args_list, [*term, call(811, signal.SIGSTOP),
                                                           call(811, signal.SIGKILL), call(811, signal.SIGCONT)])
                    limit_stop.assert_called_once_with(*grace_stop)
                self.assertEqual(paused, {812} if already_stopped else set())

    def test_outside_pause_recovery_resumes_only_saved_process_lifetimes(self) -> None:
        proc = self.outside_stop_fixture()
        for pid, start in ((811, "201"), (812, "202"), (813, "203")):
            write_process(proc, pid, parent=810, start=start)
            _ = (proc / str(pid) / "cmdline").write_bytes(b"python3\0-m\0unittest\0")
        observed = {810: memory_admit.ProcessIdentity(1, "200"),
                    811: memory_admit.ProcessIdentity(810, "201"),
                    812: memory_admit.ProcessIdentity(810, "202"),
                    813: memory_admit.ProcessIdentity(810, "203")}
        paused = {811}
        run = kill_action.OutsideKillCandidate(810, "200", "test.py")
        target = kill_action.OutsideKillTarget(run, kill_action.OutsideCommandTree(), staff.StaffId("fixture"),
                                               "test, worker", "test", "worker")
        actions = kill_action.KillActions(self.root, lambda _: {run.reference: target})
        record = self.root / ".review-link-build-kill" / f"{run.reference}.json"
        expected = tuple(process_stop.ProcessLifetime(pid, observed[pid].start) for pid in (812, 813, 810))

        class Restart(BaseException):
            pass

        def send(pid: int, number: int) -> None:
            if number == signal.SIGSTOP:
                saved = admission_wire.parse_record(record.read_text(), kill_action.SavedKillAction)
                self.assertEqual(saved.stage, kill_action.OutsidePausePending("fixture-boot", expected))
                paused.add(pid)
            elif number == signal.SIGCONT:
                raise Restart

        with (patch.object(boot_identity, "boot_identity", return_value="fixture-boot"),
              patch.object(memory_admit, "process_table", return_value=observed),
              patch.object(process_stop, "pin_process", side_effect=self.pin_fixture_process),
              patch.object(kill_action, "pidfd_live", return_value=True),
              patch.object(kill_action, "outside_process_stopped", side_effect=paused.__contains__),
              patch.object(kill_action, "live_targets", return_value={}),
              patch.object(signal, "pidfd_send_signal", side_effect=send)):
            offers, _ = actions.options(15)
            with self.assertRaises(Restart):
                _ = actions.stop(run.reference, offers[run.reference]["handle"], "")
            interrupted = record.read_text()
            self.assertEqual(paused, {810, 811, 812, 813})
            write_process(proc, 812, parent=1, start="209")
            (proc / "813/stat").unlink()
            for boot in ("fixture-boot", "new-boot"):
                with self.subTest(boot=boot):
                    _ = record.write_text(interrupted)
                    with (patch.object(boot_identity, "boot_identity", return_value=boot),
                          patch.object(signal, "pidfd_send_signal") as resumed):
                        result = self.resume()
                    self.assertEqual(resumed.call_args_list, [call(810, signal.SIGCONT)] if boot == "fixture-boot" else [])
                    self.assertEqual(result["stop"], kill_action.StopState.UNCONFIRMED)

            with self.subTest(boot="fixture-boot", resume_failure=812):
                _ = record.write_text(interrupted)
                write_process(proc, 812, parent=810, start="202")
                with patch.object(signal, "pidfd_send_signal", side_effect=[PermissionError("fixture"), None]) as resumed:
                    result = self.resume(expect_pending=True)
                self.assertEqual(resumed.call_args_list, [call(812, signal.SIGCONT), call(810, signal.SIGCONT)])
                self.assertEqual(result["stop"], kill_action.StopState.STOPPING)
                saved = admission_wire.parse_record(record.read_text(), kill_action.SavedKillAction)
                self.assertEqual(saved.stage, kill_action.OutsidePausePending("fixture-boot", (expected[0],)))
                with patch.object(signal, "pidfd_send_signal") as resumed:
                    result = self.resume()
                resumed.assert_called_once_with(812, signal.SIGCONT)
                self.assertEqual(result["stop"], kill_action.StopState.UNCONFIRMED)

    @contextmanager
    def launch_outside_process(self, source: str) -> Generator[tuple[ManagedProcess[bytes], IO[bytes]]]:
        reader, writer = socket.socketpair()
        with reader, writer:
            reader.settimeout(TEST_HANG_GUARD_SECS)
            environment = {name: value for name, value in os.environ.items() if name != "UNIT_DETACHED_RECORD"}
            command = [sys.executable, "-c", source, str(writer.fileno())]
            with launch(command, env=environment, pass_fds=(writer.fileno(),)) as process:
                try:
                    writer.close()
                    with reader.makefile("rb") as stream:
                        yield process, stream
                finally:
                    process.send_group_signal(signal.SIGKILL)
                    _ = process.wait(TEST_HANG_GUARD_SECS)

    def stop_outside_process(self, pid: int, *, words: str = "") -> tuple[kill_action.KillResult, list[str]]:
        started = process_start.process_start(pid)
        assert isinstance(started, process_start.Started)
        run = kill_action.OutsideKillCandidate(pid, started.start, "test.py")
        recipient = staff.StaffId("starter")
        read_table = memory_admit.process_table

        def runner_rooted_table(proc: Path = kill_action.PROC) -> dict[int, memory_admit.ProcessIdentity]:
            # A local gate is the test runner's parent. The fixture tree ends at the runner.
            processes = read_table(proc)
            if (runner := processes.get(os.getpid())) is not None:
                processes[os.getpid()] = replace(runner, parent=0)
            return processes

        _ = self.enterContext(patch.object(memory_admit, "process_table", side_effect=runner_rooted_table))
        with patch.object(kill_action, "in_detached_scope", return_value=False):
            route = kill_action.outside_stop_route(run, recipient)
        self.assertEqual(route, kill_action.OutsideCommandTree())
        assert isinstance(route, kill_action.OutsideCommandTree)
        target = kill_action.OutsideKillTarget(run, route, recipient, "test, worker", "test", "worker")
        actions = kill_action.KillActions(self.root, lambda _: {run.reference: target})
        delivered: list[str] = []

        def deliver(action: kill_action.SavedKillAction) -> kill_action.DeliveryState:
            self.assertEqual(action.recipient, recipient)
            delivered.append(action.message)
            return kill_action.DeliveryState.SENT

        with (patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "deliver", side_effect=deliver)):
            offers, _ = actions.options(15)
            result = actions.stop(run.reference, offers[run.reference]["handle"], words)
        assert not isinstance(result, kill_action.NoStopRoute)
        record = self.root / ".review-link-build-kill" / f"{run.reference}.json"
        saved = admission_wire.parse_record(record.read_text(), kill_action.SavedKillAction)
        self.assertEqual((saved.route, saved.result), (route, result))
        return result, delivered

    @unittest.skipUnless(process_stop.supported(), "The test needs Linux pidfds")
    def test_outside_kill_keeps_the_starter_in_the_shared_group(self) -> None:
        self.install_outside_stop_graces()
        with self.launch_outside_process("""
import os, signal, socket, sys
with socket.socket(fileno=int(sys.argv[1])) as peer:
    command = os.fork()
    if command == 0:
        while True:
            signal.pause()
    peer.sendall(f"{command}\\n".encode())
    _, status = os.waitpid(command, 0)
    peer.sendall(f"{os.waitstatus_to_exitcode(status)}\\n".encode())
    peer.recv(1)
""") as (starter, stream):
            command_pid = int(stream.readline())
            self.assertEqual(os.getpgid(command_pid), os.getpgid(starter.pid))
            result, notices = self.stop_outside_process(command_pid, words="Run it again later.")
            self.assertEqual(result["stop"], kill_action.StopState.STOPPED)
            self.assertEqual(int(stream.readline()), -signal.SIGTERM)
            self.assertIsNone(starter.poll())
            message, = notices
            self.assertTrue(message.endswith("\nRun it again later."))

    @unittest.skipUnless(process_stop.supported(), "The test needs Linux pidfds")
    def test_outside_tree_kill_lets_the_command_handle_term(self) -> None:
        self.install_outside_stop_graces()
        with self.launch_outside_process("""
import signal, socket, sys
with socket.socket(fileno=int(sys.argv[1])) as peer:
    def finish(*_):
        peer.sendall(b"clean\\n")
        sys.exit(0)
    signal.signal(signal.SIGTERM, finish)
    peer.sendall(b"ready\\n")
    while True:
        signal.pause()
""") as (process, stream):
            self.assertEqual(stream.readline(), b"ready\n")
            result, notices = self.stop_outside_process(process.pid)
            self.assertEqual(stream.readline(), b"clean\n")
            self.assertEqual(process.wait(TEST_HANG_GUARD_SECS), 0)
            self.assertEqual(result["stop"], kill_action.StopState.STOPPED)
            self.assertEqual(len(notices), 1)

    @unittest.skipUnless(process_stop.supported(), "The test needs Linux pidfds")
    def test_outside_tree_kill_confirms_a_command_that_ends_during_its_argument_read(self) -> None:
        # List 814: the command ends on TERM after the tree check reads its state and before it reads its arguments.
        self.install_outside_stop_graces()
        release = self.root / "release"
        with self.launch_outside_process(f"""
import os, signal, socket, sys, time
with socket.socket(fileno=int(sys.argv[1])) as peer:
    def finish(*_):
        peer.sendall(b"clean\\n")
        deadline = time.monotonic() + 0.5
        while not os.path.exists({str(release)!r}) and time.monotonic() < deadline:
            time.sleep(0.01)
        sys.exit(0)
    signal.signal(signal.SIGTERM, finish)
    peer.sendall(b"ready\\n")
    while True:
        signal.pause()
""") as (process, stream):
            self.assertEqual(stream.readline(), b"ready\n")
            send_signal = signal.pidfd_send_signal
            terminated = threading.Event()

            def send_and_note(descriptor: int, number: int) -> None:
                send_signal(descriptor, number)
                if number == signal.SIGTERM:
                    terminated.set()

            def read_after_the_exit(path: Path, start: str) -> list[str] | CommandUnreadable:
                if terminated.is_set() and path.name == str(process.pid) and not release.exists():
                    release.touch()
                    wait_for_zombie(path)
                return live_process_arguments(path, start)

            with (patch.object(signal, "pidfd_send_signal", side_effect=send_and_note),
                  patch.object(kill_action, "live_process_arguments", side_effect=read_after_the_exit)):
                result, notices = self.stop_outside_process(process.pid)
            self.assertEqual(stream.readline(), b"clean\n")
            self.assertEqual(process.wait(TEST_HANG_GUARD_SECS), 0)
            self.assertEqual(result["stop"], kill_action.StopState.STOPPED)
            self.assertEqual(len(notices), 1)

    @unittest.skipUnless(process_stop.supported(), "The test needs Linux pidfds")
    def test_a_process_that_ends_during_its_argument_read_allows_the_kill(self) -> None:
        # List 814: the state read sees the process run; the argument read sees it end.
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            def read_after_the_exit(path: Path, start: str) -> list[str] | CommandUnreadable:
                process.kill()
                wait_for_zombie(path)
                return live_process_arguments(path, start)

            with patch.object(kill_action, "live_process_arguments", side_effect=read_after_the_exit):
                self.assertTrue(kill_action.process_allows_kill(process.pid))
        finally:
            process.kill()
            _ = process.wait(TEST_HANG_GUARD_SECS)

    @unittest.skipUnless(process_stop.supported(), "The test needs Linux pidfds")
    def test_outside_tree_kills_a_reparented_child_that_ignores_term(self) -> None:
        self.install_outside_stop_graces()
        with self.launch_outside_process("""
import os, signal, socket, sys
with socket.socket(fileno=int(sys.argv[1])) as peer:
    if os.fork() == 0:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        peer.sendall(f"{os.getpid()}\\n".encode())
    while True:
        signal.pause()
""") as (process, stream):
            child = int(stream.readline())
            result, notices = self.stop_outside_process(process.pid)
            self.assertEqual(process.wait(TEST_HANG_GUARD_SECS), -signal.SIGTERM)
            self.assertEqual(stream.readline(), b"")
            self.assertNotIsInstance(process_start.process_start(child), process_start.Started)
            self.assertEqual(result["stop"], kill_action.StopState.STOPPED)
            self.assertEqual(len(notices), 1)
            self.assertEqual(self.grace_stops(), [f"test.py command (pid {process.pid}) still ran after SIGTERM"])

    @unittest.skipUnless(process_stop.supported(), "The test needs Linux pidfds")
    def test_outside_tree_reports_a_process_that_stays(self) -> None:
        self.install_outside_stop_graces()
        with self.launch_outside_process("""
import signal, socket, sys
with socket.socket(fileno=int(sys.argv[1])) as peer:
    peer.sendall(b"ready\\n")
    while True:
        signal.pause()
""") as (process, stream):
            self.assertEqual(stream.readline(), b"ready\n")
            send_signal = signal.pidfd_send_signal

            def ignore_stop_signals(descriptor: int, number: int) -> None:
                if number in (signal.SIGSTOP, signal.SIGCONT):
                    send_signal(descriptor, number)

            with patch.object(signal, "pidfd_send_signal", side_effect=ignore_stop_signals) as sent:
                result, notices = self.stop_outside_process(process.pid)
            self.assertEqual(sent.call_args_list,
                             [call(ANY, signal.SIGSTOP), call(ANY, signal.SIGTERM), call(ANY, signal.SIGCONT),
                              call(ANY, signal.SIGSTOP), call(ANY, signal.SIGKILL), call(ANY, signal.SIGCONT)])
            self.assertIsNone(process.poll())
            self.assertEqual(result["stop"], kill_action.StopState.UNCONFIRMED)
            self.assertEqual(result.get("reason"), f"Still running after Kill: pid {process.pid}")
            self.assertEqual(notices, [])
            self.assertEqual(self.grace_stops(), [f"test.py command (pid {process.pid}) still ran after SIGTERM"])

    def test_stored_kill_after_restart_stops_only_the_confirmed_run_once(self) -> None:
        run = kill_action.OutsideKillCandidate(17, "123", "test.py")
        target = kill_action.OutsideKillTarget(run, kill_action.OutsideCommandTree(), staff.StaffId("fixture"),
                                               "test, worker", "test", "worker")
        reused = replace(target, candidate=replace(run, row_start="456"))
        changed = replace(target, recipient=staff.StaffId("other"))
        for name, current in (("same", target), ("reused", reused), ("recipient", changed)):
            with (self.subTest(name=name), patch.object(kill_action, "live_targets", return_value={}),
                  patch.object(kill_action, "stop_outside_tree", return_value=kill_action.OutsideTreeEmpty()) as stop,
                  patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver):
                root = self.root / name
                folder = root / send_hold.HOLD_FOLDER
                actions = kill_action.KillActions(root, lambda _: {run.reference: target})
                offers, _ = actions.options(15)
                offer = offers[run.reference]
                body = urlencode({"reference": run.reference, "handle": offer["handle"],
                                  "kill_number": offer["kill_number"], "words": "Use the next slot."}).encode()

                def replay(_path: str, _headers: Mapping[str, str], saved: bytes) -> send_hold.HeldResponse:
                    fields = dict(parse_qsl(saved.decode()))
                    result = actions.stop(fields["reference"], fields["handle"], fields["words"],
                                          int(fields["kill_number"]), stored=True)
                    if isinstance(result, kill_action.NoStopRoute):
                        return send_hold.HeldResponse(409, "application/json", b"{}")
                    return send_hold.HeldResponse(200, "application/json", json.dumps(result).encode())

                before = send_hold.Holds(folder, replay)
                self.assertTrue(before.stop_if_idle())
                request = before.hold(kill_action.PATH, {}, body, 0, token_checked=True)["hold"]
                actions = kill_action.KillActions(root, lambda _: {current.candidate.reference: current})
                self.assertIsInstance(actions.stop(run.reference, offer["handle"], ""), kill_action.NoStopRoute)
                after = send_hold.Holds(folder, replay, other_paths=frozenset({kill_action.PATH}))
                after.recover()
                response = after.result(request, wait=TEST_HANG_GUARD_SECS)
                assert isinstance(response, send_hold.HeldResponse)
                if current != target:
                    self.assertEqual(response.status, 409)
                    self.assertIsInstance(actions.receipt(run.reference, 0), kill_action.NoStopRoute)
                    stop.assert_not_called()
                    deliver.assert_not_called()
                    continue
                self.assertEqual(response.status, 200)
                saved = actions.receipt(run.reference, 0)
                assert not isinstance(saved, kill_action.NoStopRoute)
                self.assertEqual(saved["stop"], kill_action.StopState.STOPPED)
                self.assertEqual(json.loads(response.body), saved)
                self.assertIsInstance(actions.stop(run.reference, offer["handle"], "", stored=True),
                                      kill_action.NoStopRoute)
                stop.assert_called_once_with(run, save_pause=ANY)
                deliver.assert_called_once()

    def test_concurrent_starts_share_the_private_kill_key(self) -> None:
        target = self.detached_target()
        ready = threading.Barrier(2)

        def start() -> str:
            _ = ready.wait(TEST_HANG_GUARD_SECS)
            return kill_action.KillActions(self.root).handle(target)

        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = workers.submit(start), workers.submit(start)
            self.assertEqual(first.result(), second.result())
        key = self.root / ".review-link-build-kill" / "signing-key"
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)

    def test_saved_kill_numbers_advance_per_row_and_read_old_results_as_zero(self) -> None:
        run = kill_action.OutsideKillCandidate(17, "123", "test.py")
        recipient = staff.StaffId("fixture")
        target = kill_action.OutsideKillTarget(run, kill_action.OutsideCommandTree(), recipient,
                                               "test, worker", "test", "worker")
        other_run = replace(run, row_pid=18)
        other_target = replace(target, candidate=other_run)
        targets = {run.reference: target, other_run.reference: other_target}
        actions = kill_action.KillActions(self.root, lambda _: targets)
        record = self.root / ".review-link-build-kill" / f"{run.reference}.json"

        def stop(service: kill_action.KillActions, reference: str) -> int | None:
            offers, _ = service.options(15)
            offer = offers[reference]
            result = service.stop(reference, offer["handle"], "", offer["kill_number"])
            assert not isinstance(result, kill_action.NoStopRoute)
            return result.get("kill_number")

        with (patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "stop_outside_tree", return_value=kill_action.OutsideProcessSurvived(17))):
            first = stop(actions, run.reference)
            legacy = worker_lifecycle.read_json_object(record)
            legacy_result = cast(dict[str, object], legacy["result"])
            _ = legacy_result.pop("kill_number", None)
            _ = record.write_text(json.dumps(legacy))
            resumed = kill_action.KillActions(self.root, lambda _: targets)
            resumed.resume()
            _, (old_result,) = resumed.options(15)
            after_legacy = stop(resumed, run.reference)
            other_first = stop(resumed, other_run.reference)
            retry = stop(resumed, run.reference)
        saved = admission_wire.parse_record(record.read_text(), kill_action.SavedKillAction)
        self.assertEqual((first, old_result.get("kill_number"), after_legacy, other_first,
                          retry, saved.result.get("kill_number")), (1, 0, 1, 1, 2, 2))

    def test_outside_kill_waits_for_a_late_child_in_the_run_slice(self) -> None:
        queued, _, scope = self.scoped_target()
        run = kill_action.OutsideKillCandidate(queued.candidate.holder_pid, queued.candidate.holder_start, "test.py")
        route = kill_action.outside_stop_route(run, queued.recipient)
        assert isinstance(route, kill_action.DetachedCommand)
        target = kill_action.OutsideKillTarget(run, route, queued.recipient, queued.starter,
                                               queued.recipient_name, queued.recipient_role)
        folder = process_stop.CGROUP_ROOT / scope.parent.relative_to("/")
        events = folder / "cgroup.events"
        freezer = folder / "cgroup.freeze"
        kill_file = folder / "cgroup.kill"
        members = folder / scope.name / "cgroup.procs"
        _ = events.write_text("populated 1\nfrozen 1\n")
        _ = freezer.write_text("0\n")
        kill_file.touch()

        def send(_descriptor: int, number: int) -> None:
            self.assertEqual(freezer.read_text(), "1\n")
            if number == signal.SIGTERM:
                # After TERM, the command exits and a child remains in the slice.
                _ = members.write_text("918\n")
                write_process(kill_action.PROC, 918, parent=run.row_pid, start="200")
                _ = (kill_action.PROC / "918/cmdline").write_bytes(b"python3\0-m\0unittest\0")

        actions = kill_action.KillActions(self.root, lambda _: {run.reference: target})
        with (patch.object(kill_action, "live_targets", return_value={}),
              patch.object(detached_runs, "_scope_stop_graces", return_value=(0.0, 0.0)),
              patch.object(detached_runs, "stop_command", wraps=detached_runs.stop_command) as stop,
              patch.object(signal, "pidfd_send_signal", side_effect=send) as sent,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver):
            offers, _ = actions.options(15)
            outcome = actions.stop(run.reference, offers[run.reference]["handle"], "")
            assert not isinstance(outcome, kill_action.NoStopRoute)
            self.assertEqual(outcome["stop"], kill_action.StopState.STOPPING)
            stop.assert_called_once()
            self.assertEqual(cast(object, stop.call_args.args[0]), route.record)
            self.assertEqual(sent.call_args_list, [call(ANY, signal.SIGTERM), call(ANY, signal.SIGKILL)])
            self.assertEqual(members.read_text(), "918\n")
            self.assertEqual(kill_file.read_text(), "")
            deliver.assert_not_called()

            _ = members.write_text("")
            _ = events.write_text("populated 0\n")
            self.finish_run(queued)
            self.assertEqual(self.resume()["stop"], kill_action.StopState.STOPPED)
            deliver.assert_called_once()

    def test_refused_detached_kill_allows_a_fresh_request_after_acknowledgment(self) -> None:
        target, _, scope = self.scoped_target()
        reference = target.candidate.reference
        path = target.route.record
        events = process_stop.CGROUP_ROOT / scope.parent.relative_to("/") / "cgroup.events"
        _ = events.write_text("populated 1\n")
        actions = kill_action.KillActions(self.root)
        with (patch.object(kill_action, "live_targets", return_value={reference: target}),
              patch.object(kill_action, "stop_route", return_value=target.route),
              patch.object(memory_admit, "process_table", return_value={}),
              patch.object(process_stop, "release_slice"),
              patch.object(process_stop, "stop_slice") as unguarded,
              patch.object(detached_runs, "_scope_stop_graces", return_value=(0.0, 0.0)),
              patch.object(detached_runs, "stop_builds_slice",
                           side_effect=detached_runs.BuildsSliceStopRefused("fixture gate")) as guarded,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver):
            offers, _ = actions.options(15)
            old_handle = offers[reference]["handle"]
            with patch.object(detached_runs, "acknowledge_stop_notice", side_effect=PermissionError("fixture restart")):
                first = actions.stop(reference, old_handle, "")
            refused = self.saved_action(target)
            self.assertEqual(first, refused.result)
            self.assertIsInstance(refused.stage, kill_action.FinishedStop)
            self.assertEqual(refused.result["stop"], kill_action.StopState.UNCONFIRMED)
            self.assertEqual(worker_lifecycle.read_json_object(path)["stop_notice_id"], refused.id)
            self.assertEqual(actions.options(15)[0], {})
            self.assertFalse(detached_runs.stop_command(path, "fixture retry", stop_notice_id="second"))
            guarded.assert_called_once()
            deliver.assert_not_called()
            self.assertEqual(self.resume(expect_recovery=False), refused.result)
            self.assertNotIn("stop_notice_id", worker_lifecycle.read_json_object(path))
            guarded.assert_called_once()

            def stop_after_gate_exits(_slice: process_stop.RunSliceIdentity, _grace: float, _kill: float) -> None:
                self.assertNotIn("scope_error", worker_lifecycle.read_json_object(path))
                _ = events.write_text("populated 0\n")

            guarded.side_effect = stop_after_gate_exits
            offers, _ = actions.options(15)
            fresh = offers[reference]
            self.assertEqual(fresh["kill_number"], 1)
            self.assertIsInstance(actions.stop(reference, old_handle, ""), kill_action.NoStopRoute)
            with self.subTest(route_changes_during_retry=True):
                original = path.read_bytes()
                with patch.object(kill_action, "stop_route", return_value=kill_action.NoStopRoute()):
                    second = actions.stop(reference, fresh["handle"], "", fresh["kill_number"])
                    self.assertEqual(path.read_bytes(), original)
                    guarded.assert_called_once()
                    unguarded.assert_not_called()
                    deliver.assert_not_called()
                assert not isinstance(second, kill_action.NoStopRoute)
                self.assertEqual((second["stop"], second.get("kill_number")), (kill_action.StopState.UNCONFIRMED, 2))
                self.assertEqual(second.get("reason"), refused.result.get("reason"))
            offers, _ = actions.options(15)
            fresh = offers[reference]
            self.assertEqual(fresh["kill_number"], 2)
            third = actions.stop(reference, fresh["handle"], "", fresh["kill_number"])
            assert not isinstance(third, kill_action.NoStopRoute)
            self.assertEqual((third["stop"], third.get("kill_number")), (kill_action.StopState.STOPPING, 3))
            self.assertNotEqual(self.saved_action(target).id, refused.id)
            self.assertEqual(guarded.call_count, 2)
            unguarded.assert_not_called()
            self.finish_run(target)
            self.assertEqual(self.resume()["stop"], kill_action.StopState.STOPPED)
            deliver.assert_called_once()

    def check_row_process(self, target: kill_action.ProcessTarget) -> None:
        run = target.candidate
        reference = run.reference
        cases = ["success", "reused", "interrupted", "survived"]
        if target.route.machine == "natedev":
            cases.extend(["unreadable", "lost reading"])
        elif target.route.machine == "mac":
            cases.append("timeout")
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory(dir=self.root) as folder:
                reused = case == "reused"
                owner = "fixture"
                sent = case in ("success", "survived", "lost reading")
                unreadable = case == "unreadable"
                actions = kill_action.KillActions(Path(folder))
                start = int(run.row_start) + int(reused)

                descriptors: list[int] = []

                def fixture_descriptor(pid: int) -> int:
                    self.assertEqual(pid, run.row_pid)
                    descriptors.append(os.open(folder, os.O_RDONLY))
                    return descriptors[-1]

                def fixture_start(pid: int, _root: Path) -> process_start.ProcessStart:
                    self.assertEqual(pid, run.row_pid)
                    if unreadable:
                        return process_start.Unreadable("fixture cannot read stat")
                    return process_start.Started(str(start))

                def fixture_host(_key: str) -> str:
                    return "fixture"

                def fixture_timeout(_key: str) -> int:
                    return 1

                def mac_call(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    self.assertEqual(argv[0], "ssh")
                    if case == "timeout":
                        raise subprocess.TimeoutExpired(argv, 10)
                    command = shlex.split(argv[-1])
                    output = StringIO()
                    born = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(start))
                    with (patch.object(sys, "platform", "darwin"),
                          patch.object(sys, "argv", ["-c", *command[-3:]]),
                          patch.object(subprocess, "check_output", return_value=owner),
                          patch.object(process_start, "process_start", return_value=process_start.Started(born)) as read,
                          redirect_stdout(output)):
                        exec(command[-4], {})
                    read.assert_called_once_with(run.row_pid)
                    return subprocess.CompletedProcess(argv, 0, output.getvalue())

                save = actions._save  # pyright: ignore[reportPrivateUsage]

                def save_before_stop(action: kill_action.SavedKillAction) -> None:
                    save(action)
                    if case == "interrupted" and isinstance(action.stage, kill_action.ProcessStopPending):
                        raise InterruptedError("fixture stopped after save")

                with (patch.object(Path, "owner", return_value=owner),
                      patch.object(actions, "_save", side_effect=save_before_stop),
                      patch.object(conf, "read_or_repository", return_value=SimpleNamespace(number=fixture_timeout)),
                      patch.object(kill_action, "live_targets", return_value={reference: target}),
                      patch.object(kill_action, "user_zone", return_value=timezone.utc),
                      patch.object(process_stop, "supported", return_value=True),
                      patch.object(os, "pidfd_open", create=True, side_effect=fixture_descriptor) as pin,
                      patch.object(process_start, "proc_table_start",
                                   side_effect=fixture_start),
                      patch.object(signal, "pidfd_send_signal", create=True) as local,
                      patch.object(os, "kill") as remote,
                      patch.object(subprocess, "run", side_effect=mac_call),
                      patch.object(conf, "read", return_value=SimpleNamespace(text=fixture_host, number=fixture_timeout)),
                      patch.object(kill_action, "deliver") as notice):
                    offers, _ = actions.options(15)
                    result = actions.stop(reference, offers[reference]["handle"], "")
                    assert not isinstance(result, kill_action.NoStopRoute)
                    saved = actions._read(reference)  # pyright: ignore[reportPrivateUsage]
                    if sent:
                        assert isinstance(saved.stage, kill_action.ProcessStopAccepted), saved.result
                        self.assertEqual(saved.stage.request, "TERM")
                    if case in ("lost reading", "survived"):
                        unreadable = case == "lost reading"
                        with patch.object(time, "time", return_value=time.time() + (86400 if not unreadable else 0)):
                            result = actions._advance(saved, recover_orphan=True).result  # pyright: ignore[reportPrivateUsage]
                    if case == "interrupted":
                        self.assertIsInstance(saved.stage, kill_action.ProcessStopPending)
                        result = actions._advance(saved, recover_orphan=True).result  # pyright: ignore[reportPrivateUsage]
                    if reused:
                        self.assertEqual(result["stop"], kill_action.StopState.ALREADY_ENDED)
                    elif case == "success":
                        self.assertEqual(result["stop"], kill_action.StopState.STOPPING, result)
                        pending = actions._advance(saved)  # pyright: ignore[reportPrivateUsage]
                        self.assertEqual(pending.result["stop"], kill_action.StopState.STOPPING)
                        start += 1
                        ended = actions._advance(pending)  # pyright: ignore[reportPrivateUsage]
                        self.assertEqual(ended.result["stop"], kill_action.StopState.STOPPED)
                    else:
                        self.assertEqual(result["stop"], kill_action.StopState.UNCONFIRMED, result)
                        self.assertTrue(result.get("reason"))
                        retry, _ = actions.options(15, frozenset({reference}))
                        self.assertEqual(retry[reference]["kill_number"], 1)
                    if target.route.machine == "mac":
                        pin.assert_not_called()
                        local.assert_not_called()
                        self.assertEqual(remote.call_args_list, [] if not sent
                                         else [call(run.row_pid, signal.SIGTERM)])
                    else:
                        pin.assert_called_with(run.row_pid)
                        remote.assert_not_called()
                        self.assertEqual(local.call_args_list, [] if not sent else [call(descriptors[0], signal.SIGTERM)])
                    notice.assert_not_called()

    def test_placed_mac_keeps_kill_when_admission_fails(self) -> None:
        build = queue_view.MacBuild(213, "/fixture", 1700000001, "cargo build", gate_label=queue_view.MacGateLabel.PLACEMENT,
                                    gate_placement="fixture/attempt")
        with (patch.object(store, "host_name", return_value="natedev"),
              patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(time.time(), (build,))),
              patch.object(admission_client, "view", side_effect=admission_wire.AdmissionUnavailable("offline"))):
            target, = read_gate_targets(kill_action.LiveReads()).values()
        assert isinstance(target, kill_action.ProcessTarget)
        self.check_row_process(target)

    def test_unplaced_mac_has_no_kill(self) -> None:
        build = queue_view.MacBuild(213, "/fixture", 1700000001, "cargo build", gate_label=queue_view.MacGateLabel.UNPLACED)
        self.assertIsNone(kill_action.mac_target(build))

    def test_kill_outside_without_a_caller_checks_one_process(self) -> None:
        run = kill_action.OutsideKillCandidate(214, "300", "unittest")
        self.check_row_process(kill_action.ProcessTarget(run, kill_action.RowProcess("natedev"), "Unknown"))

    def test_only_local_running_cargo_is_a_candidate(self) -> None:
        reading = reservation_reading()
        (step,) = reading.view.running
        (saved,) = reading.explanation.decided_from.reservations
        reservation: records.Reservation = {**saved, "pid": 17, "start_time": "123"}
        step = replace(step, pid=17, session_id="session")
        verified = replace(step, step="verify step", verify=VerifyCall("check", "fixture", 1, 1))
        self.assertIsInstance(kill_action.candidate(step, reservation, "natedev"), kill_action.KillCandidate)
        cases = ((verified, "natedev", False), (step, "mac", False), (step, "aws", False), (step, "natedev", True),
                 (replace(step, ci_runner="runner"), "natedev", False),
                 (replace(step, session_id=""), "natedev", False),
                 (replace(step, assignment_host="mac"), "natedev", False),
                 (replace(step, mac_placement="mac-attempt"), "natedev", False),
                 (replace(step, pid=18), "natedev", False),
                 (replace(step, step="test-affected"), "natedev", False),
                 (replace(step, step="gate"), "natedev", False),
                 (replace(step, measured=records.UnownedSliceMemory(1, pid=17)), "natedev", False),
                 (replace(step, measured=records.CompilerServiceMemory(1, pid=17)), "natedev", False))
        for current, machine, ci in cases:
            with self.subTest(current=current, machine=machine, ci=ci):
                self.assertIsInstance(kill_action.candidate(current, reservation, machine, ci=ci),
                                      kill_action.NoKillCandidate)

    @staticmethod
    def gate_step(run: LiveBuildRun) -> records.RunningStep:
        """An AWS test run row: no local process, and the service names its copies.py run (List 1010)."""
        (step,) = reservation_reading().view.running
        return replace(step, step="gate", session_id="session", pid=records.PidNotRecorded(), run=NoLiveBuildRun(),
                       measured=records.RemoteMemoryUnavailable("remote memory is unavailable"),
                       job=StepJob("test-all"), owner_run=run)

    def test_a_test_run_row_is_a_gate_run_candidate_through_its_copies_run(self) -> None:
        names = read_step_names()
        run = LiveBuildRun(40, "123", 0.0)
        step = self.gate_step(run)
        candidate = kill_action.gate_candidate(step, "natedev", names)
        # The row names its job and never the gate program (List 834).
        self.assertEqual(candidate, kill_action.GateRunCandidate(40, "123", "session", "test all"))
        local = replace(step, owner_run=NoLiveBuildRun(), run=run)
        self.assertEqual(kill_action.gate_candidate(local, "natedev", names), candidate)
        affected = replace(step, step="test-affected", job=GATE_JOB_NOT_RECORDED)
        self.assertEqual(kill_action.gate_candidate(affected, "natedev", names),
                         kill_action.GateRunCandidate(40, "123", "session", "test affected"))
        cases = ((step, "mac"), (replace(step, step="nextest"), "natedev"),
                 (replace(step, ci_runner="runner"), "natedev"), (replace(step, session_id=""), "natedev"),
                 (replace(step, owner_run=NoLiveBuildRun(), run=NoLiveBuildRun()), "natedev"),
                 (replace(step, owner_run=LiveBuildRun(1, "123", 0.0)), "natedev"),
                 (replace(step, owner_run=LiveBuildRun(40, "", 0.0)), "natedev"))
        for current, machine in cases:
            with self.subTest(step=current.step, machine=machine, run=current.owner_run):
                self.assertIsInstance(kill_action.gate_candidate(current, machine, names), kill_action.NoKillCandidate)

    def test_gate_run_route_needs_one_gate_child_of_a_live_copies_run(self) -> None:
        run = kill_action.GateRunCandidate(40, "100", "session", "test all")
        programs = {40: "copies.py", 41: "gate.py", 42: "gate.py", 43: "cargo"}
        table = {40: memory_admit.ProcessIdentity(1, "100"), 41: memory_admit.ProcessIdentity(40, "101")}
        cases: tuple[tuple[str, dict[int, memory_admit.ProcessIdentity], dict[int, str], bool], ...] = (
            ("gate child", table, programs, True),
            ("two children", {**table, 42: memory_admit.ProcessIdentity(40, "102")}, programs, False),
            ("child is not gate.py", {40: table[40], 43: memory_admit.ProcessIdentity(40, "103")}, programs, False),
            ("no child", {40: table[40]}, programs, False),
            ("parent is not copies.py", table, {**programs, 40: "verify.sh"}, False),
            ("child older than a reused parent pid", {40: table[40], 41: memory_admit.ProcessIdentity(40, "99")},
             programs, False),
            # A detached run's copies.py keeps its gate shell's PID, so the supervisor watcher is a second child.
            ("detached watcher beside the gate child", {**table, 44: memory_admit.ProcessIdentity(40, "104")},
             programs, True),
            ("detached watcher alone", {40: table[40], 44: memory_admit.ProcessIdentity(40, "104")}, programs, False))
        def watcher(pid: int, _table: object) -> bool:
            return pid == 44

        for name, processes, shown, offered in cases:
            def program(pid: int, _table: object, shown: dict[int, str] = shown) -> str:
                return shown.get(pid, "")

            with (self.subTest(name),
                  patch.object(kill_action, "live", return_value=True),
                  patch.object(kill_action, "detached_watcher", side_effect=watcher),
                  patch.object(kill_action, "program", side_effect=program)):
                route = kill_action.gate_child_route(run, processes)
                if offered:
                    self.assertEqual(route, kill_action.GateChild(41, "101"))
                else:
                    self.assertIsInstance(route, kill_action.NoStopRoute)
        with patch.object(kill_action, "live", return_value=False):
            self.assertIsInstance(kill_action.gate_child_route(run, table), kill_action.NoStopRoute)

    def test_gate_targets_resolve_each_test_run_once_and_read_nothing_without_one(self) -> None:
        step = self.gate_step(LiveBuildRun(40, "100", 0.0))
        run = kill_action.GateRunCandidate(40, "100", "session", "test all")
        route = kill_action.GateChild(41, "101")
        members = staff.StaffSnapshot((staff.StaffRow(staff.StaffId("unit"), "unit", "report", staff.StaffRoot(),
                                                      current_session=staff.StaffId("session")),))
        reads: list[str] = []

        def read_members() -> staff.StaffSnapshot:
            reads.append("staff")
            return members

        def read_processes() -> dict[int, memory_admit.ProcessIdentity]:
            reads.append("processes")
            return {}

        with patch.object(kill_action, "gate_child_route", return_value=route) as routes:
            targets = kill_action.gate_targets((step, step, replace(step, step="nextest")), "natedev",
                                               read_members, read_processes)
            self.assertEqual(targets, {run.reference: kill_action.GateKillTarget(
                run, route, staff.StaffId("unit"), "report, a unit director", "report", "unit director")})
            routes.assert_called_once()
            self.assertEqual(reads, ["staff", "processes"])
            reads.clear()
            self.assertEqual(kill_action.gate_targets((replace(step, step="nextest"),), "natedev",
                                                      read_members, read_processes), {})
            self.assertEqual(kill_action.gate_targets((step,), "mac", read_members, read_processes), {})
            self.assertEqual(reads, [])

    def test_a_failed_target_read_leaves_the_other_rows_their_kill(self) -> None:
        run = kill_action.GateRunCandidate(40, "100", "session", "test all")
        target = kill_action.GateKillTarget(run, kill_action.GateChild(41, "101"), staff.StaffId("unit"),
                                            "report, a unit director", "report", "unit director")
        actions = kill_action.KillActions(self.root)
        for failure in (OSError("proc"), ValueError("staff"), admission_wire.AdmissionUnavailable("queue")):
            with (self.subTest(failure=type(failure).__name__),
                  patch.object(kill_action, "live_targets", side_effect=failure),
                  patch.object(kill_action, "live_gate_targets", return_value={run.reference: target})):
                offers, _ = actions.options(15)
                self.assertEqual(list(offers), [run.reference])
                self.assertEqual(offers[run.reference]["step"], "test all")

    def test_the_detached_watcher_is_the_gate_shell_and_nothing_else(self) -> None:
        # Each shell waits on its own pipe; the cleanup closes the pipe, and the shell ends.
        def waiting_shell(script: str) -> ManagedProcess[bytes]:
            read_end, write_end = os.pipe()
            try:
                process = self.enterContext(launch(["/bin/sh", "-c", script, "detached-command", sys.executable, "detached_runs.py"], stdin=read_end))
            finally:
                os.close(read_end)
            self.addCleanup(process.wait, TEST_HANG_GUARD_SECS)
            self.addCleanup(os.close, write_end)
            return process

        shell = waiting_shell(LEGACY_GATE)
        other = waiting_shell("read -r line")
        processes = memory_admit.process_table(kill_action.PROC)
        self.assertTrue(kill_action.detached_watcher(shell.pid, processes))
        self.assertFalse(kill_action.detached_watcher(other.pid, processes))
        self.assertFalse(kill_action.detached_watcher(shell.pid, {}))

    def gate_run(self, child: str = "gate.py", *, detached: bool = False,
                 nix_launcher: bool = False) -> ManagedProcess[bytes]:
        """Start a copies.py fixture whose child waits for TERM; copies.py then ends with 143.

        The gate.py child is the test run (row c). The verify.sh child holds a sleep step, as a Verify call does (row d).
        A detached run starts copies.py through the detached_runs.py command gate, so its supervisor watcher is
        a second child of copies.py (List 1079).
        With nix_launcher, verify.sh runs itself again below it, as it does to enter the nix shell.
        """
        folder = self.root / ("detached-copies-run" if detached else "copies-run")
        folder.mkdir()
        child_script = folder / child
        if child == "gate.py":
            _ = child_script.write_text("import signal\nsignal.pause()\n")
            child_command = [sys.executable, str(child_script)]
        else:
            silent, step = HOLDING_VERIFY.replace("echo ready\n", ""), "sleep 300"
            if nix_launcher:
                again = folder / "nix-shell" / child
                again.parent.mkdir()
                _ = again.write_text(silent)
                step = f"bash {shlex.quote(str(again))}"
            _ = child_script.write_text(silent.replace("sleep 300", step))
            child_command = ["bash", str(child_script)]
        copies_script = folder / "copies.py"
        _ = copies_script.write_text("\n".join((
            "import subprocess, sys",
            "child = subprocess.Popen(sys.argv[1:])",
            "sys.exit(143 if child.wait() else 0)", "")))
        command = [sys.executable, str(copies_script), *child_command]
        if detached:
            # The fixture kill ends the watcher before the pipe closes, so it never runs supervisor-gone.
            read_end, write_end = os.pipe()
            try:
                copies = self.enterContext(launch(["/bin/sh", "-c", LEGACY_GATE, "detached-command",
                                                   sys.executable, str(folder / "detached_runs.py"), *command],
                                                  stdin=read_end))
            finally:
                os.close(read_end)
            self.addCleanup(os.close, write_end)
            _ = os.write(write_end, b"ready\n")
        else:
            # The guardian owns the fixture's session, so its close also ends a child that outlives copies.py.
            copies = self.enterContext(launch(command))

        def end_fixture() -> None:
            copies.send_group_signal(signal.SIGKILL)
            _ = copies.wait(TEST_HANG_GUARD_SECS)

        self.addCleanup(end_fixture)
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS

        def runs_sleep(pid: int, process: memory_admit.ProcessIdentity) -> bool:
            # Until its exec, the fork of bash still shows "bash verify.sh" and reads as a second verify.sh.
            arguments = live_process_arguments(kill_action.PROC / str(pid), process.start)
            return isinstance(arguments, list) and bool(arguments) and Path(arguments[0]).name == "sleep"

        while True:
            processes = memory_admit.process_table(kill_action.PROC)
            started = [pid for pid, process in processes.items()
                       if process.parent == copies.pid and kill_action.program(pid, processes) == child]
            if started:
                tree = memory_admit.process_tree({started[0]: processes[started[0]].start}, processes)
                if child == "gate.py" or any(runs_sleep(pid, processes[pid]) for pid in tree):
                    return copies
            if time.monotonic() > deadline:
                raise AssertionError(f"the {child} fixture did not start")
            time.sleep(0.01)

    def gate_target(self, copies: ManagedProcess[bytes]) -> kill_action.GateKillTarget:
        processes = memory_admit.process_table(kill_action.PROC)
        run = kill_action.gate_candidate(self.gate_step(LiveBuildRun(copies.pid, processes[copies.pid].start, 0.0)),
                                         "natedev", read_step_names())
        assert isinstance(run, kill_action.GateRunCandidate)
        caller = staff.StaffRow(staff.StaffId("stable-id"), "unit", "report", staff.StaffRoot(),
                                current_session=staff.StaffId("session"))
        target = kill_action.gate_target(run, staff.StaffSnapshot((caller,)), processes)
        assert isinstance(target, kill_action.GateKillTarget)
        return target

    def test_gate_run_kill_terms_the_gate_child_and_is_stopped_when_the_copies_run_ends(self) -> None:
        self.assert_gate_run_kill(self.gate_run())

    def test_a_detached_copies_gate_of_a_director_stops_from_the_page(self) -> None:
        # List 1079: a unit director's typed copies.py run detaches, and the page stops it as an attached run.
        copies = self.gate_run(detached=True)
        processes = memory_admit.process_table(kill_action.PROC)
        self.assertEqual(sum(kill_action.detached_watcher(pid, processes) for pid, process in processes.items()
                             if process.parent == copies.pid), 1)
        self.assert_gate_run_kill(copies)

    def assert_gate_run_kill(self, copies: ManagedProcess[bytes]) -> None:
        """The page stops the test run: TERM to the gate child, then the run ends and its owner gets the notice."""
        target = self.gate_target(copies)
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)
        with (patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "live_gate_targets", return_value={reference: target}),
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver):
            offers, _ = actions.options(15)
            offer = offers[reference]
            self.assertEqual((offer["step"], offer["pid"], offer["recipient_name"]), ("test all", copies.pid, "report"))
            result = actions.stop(reference, offer["handle"], "")
            assert not isinstance(result, kill_action.NoStopRoute)
            self.assertEqual(result["stop"], kill_action.StopState.STOPPING)
            self.assertIsInstance(actions._read(reference).stage, kill_action.GateStopSent)  # pyright: ignore[reportPrivateUsage]
            # The gate child ends on TERM; copies.py then ends by itself with 143.
            self.assertEqual(copies.wait(TEST_HANG_GUARD_SECS), 143)
            deliver.assert_not_called()
            actions._recover((reference,))  # pyright: ignore[reportPrivateUsage]
        saved = actions._read(reference)  # pyright: ignore[reportPrivateUsage]
        self.assertIsInstance(saved.stage, kill_action.FinishedStop)
        self.assertEqual((saved.result["stop"], saved.result["delivery"]),
                         (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT))
        self.assertIn('"test all"', saved.message)
        deliver.assert_called_once()

    def verify_holder(self, copies: ManagedProcess[bytes]) -> kill_action.KillCandidate:
        """The sleep step below the verify.sh child holds the queue place, as cargo does."""
        processes = memory_admit.process_table(kill_action.PROC)
        (verify,) = (pid for pid, process in processes.items() if process.parent == copies.pid)
        (holder,) = (pid for pid, process in processes.items() if process.parent == verify)
        return kill_action.KillCandidate(holder, processes[holder].start, holder, processes[holder].start,
                                         "session", "nextest", "1")

    def test_a_verify_call_under_copies_stops_through_its_copies_run(self) -> None:
        self.check_copies_verify_kill(self.gate_run("verify.sh"))

    def test_a_verify_call_that_entered_the_nix_shell_stops_through_its_copies_run(self) -> None:
        self.check_copies_verify_kill(self.gate_run("verify.sh", nix_launcher=True))

    def check_copies_verify_kill(self, copies: ManagedProcess[bytes]) -> None:
        run = self.verify_holder(copies)
        caller = staff.StaffRow(staff.StaffId("stable-id"), "unit", "report", staff.StaffRoot(),
                                current_session=staff.StaffId("session"))
        members = staff.StaffSnapshot((caller,))
        processes = memory_admit.process_table(kill_action.PROC)
        target = kill_action.copies_verify_target(run, members, processes)
        assert isinstance(target, kill_action.GateKillTarget)
        self.assertEqual((target.candidate.row_pid, target.candidate.step, target.route.program),
                         (copies.pid, "verify.sh", "verify.sh"))
        self.assertIsInstance(kill_action.copies_verify_target(run, staff.StaffSnapshot(()), processes),
                              kill_action.NoStopRoute)
        # The test run route never takes a Verify call, and the Verify route never takes a test run.
        self.assertIsInstance(kill_action.gate_child_route(target.candidate, processes), kill_action.NoStopRoute)
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)
        with (patch.object(kill_action, "live_targets", return_value={reference: target}) as queued,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver):
            offers, _ = actions.options(15)
            self.assertEqual((offers[reference]["step"], offers[reference]["pid"]), ("verify.sh", copies.pid))
            result = actions.stop(reference, offers[reference]["handle"], "")
            assert not isinstance(result, kill_action.NoStopRoute)
            self.assertEqual(result["stop"], kill_action.StopState.STOPPING)
            # stop() checks the Verify route again from the queued rows.
            self.assertEqual(queued.call_count, 2)
            # verify.sh stops its step on TERM; copies.py then ends with 143.
            self.assertEqual(copies.wait(TEST_HANG_GUARD_SECS), 143)
            actions._recover((reference,))  # pyright: ignore[reportPrivateUsage]
        saved = actions._read(reference)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(saved.result["stop"], kill_action.StopState.STOPPED)
        self.assertIn('"verify.sh"', saved.message)
        deliver.assert_called_once()

    def test_remote_verify_kill_stops_its_copies_run(self) -> None:
        caller = staff.StaffRow(staff.StaffId("stable-id"), "unit", "report", staff.StaffRoot(),
                                current_session=staff.StaffId("session"))
        for machine, booked in (("hana-gpu", True), ("hana-gpu", False), ("mac", False), ("cargo-aws", True)):
            case_root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.root)))
            with self.subTest(machine=machine, booked=booked), patch.object(self, "root", case_root):
                copies = self.gate_run("verify.sh", detached=machine == "mac")
                processes = memory_admit.process_table(kill_action.PROC)
                child, = (pid for pid, process in processes.items()
                          if process.parent == copies.pid and kill_action.program(pid, processes) == "verify.sh")
                run = LiveBuildRun(child, processes[child].start, 0)
                start = captured_reading().explanation.now - 30
                scope = claim_state.WHOLE_MAC if machine == "mac" else claim_state.RepositoryScope("cargo-liner" if machine == "cargo-aws" else "hana")
                claim = placement.ProviderClaimReference(
                    "mac" if machine == "mac" else "ssh", machine, scope,
                    execution_identity.assigned_claim_id("episode", "attempt"), "episode", "attempt")
                step = replace(self.gate_step(run), step="nextest", job=StepJob("test"),
                               assignment_target=machine, assignment_host=machine, started_at=start,
                               mac_placement="episode/attempt" if machine == "mac" else "",
                               remote_claim=claim,
                               verify=VerifyCall("test", "verify test hana", 1, 1))
                reading = captured_reading(running=(step,))
                actions = kill_action.KillActions(self.root)
                paths = claim_state.StatePaths(self.root / "mac-claims")
                paths.directory.mkdir(exist_ok=True)
                paths.lock.touch()
                gpu_paths = claim_state.StatePaths(self.root / "hana-gpu", "hana-gpu", platform="linux")
                gpu_paths.directory.mkdir(exist_ok=True)
                gpu_paths.lock.touch()
                if not booked:
                    claim_path = paths.run if machine == "mac" else gpu_paths.run
                    _ = claim_path.write_text(json.dumps({
                        "claim_id": claim.claim_id, "episode": claim.episode, "attempt": claim.attempt,
                        "remote_host": machine, "submitting_session": "session", "pid": run.pid,
                        "proc_start": run.start_time, "what": "hana", "worktree": str(self.root),
                        "since": datetime.now(timezone.utc).isoformat(),
                    }))
                expected_unit = gpu_size_trial.gpu_service_name(claim.claim_id) + ".service"
                unit_state = process_stop.UserUnitState.LIVE
                aws_state = self.root / "aws"
                book = ledger.CostLedger(aws_state)
                booking = ledger.GateReservation(
                    "fixture-box", 100, 200, Decimal(1), Decimal(1), state=ledger.GateRunning("i-fixture"),
                    trial=ledger.GateTrialBudget(claim.claim_id, Decimal(10)), region="us-east-1")
                if machine == "cargo-aws":
                    booking = replace(booking, attempt=claim.claim_id, trial=ledger.NoGateTrial(),
                                      placement_claim=claim.claim_id)
                if booked:
                    with book.transaction() as state:
                        state.gate_reservations.append(booking)
                assignment = placement.PlacementAssignment(
                    claim.episode, claim.attempt, placement.PlacementDestination(claim.provider, machine, machine, scope, 1),
                    execution_identity.SourceKeyKnown("tree"), placement.SubmittingOwner("natedev", run.pid, run.start_time),
                    OwningSession("session"), start)
                active = admission_wire.KnownPlacementStatus(assignment, placement.CurrentAssignment(), claim)

                def read_user_unit(unit: str, _timeout: float) -> process_stop.UserUnitReading:
                    self.assertEqual(unit, expected_unit)
                    return process_stop.UserUnitReading(unit_state, "", "")

                with (ExitStack() as worker,
                      patch.object(admission_client, "view", return_value=reading),
                      patch.object(store, "host_name", return_value="natedev"),
                      patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((caller,))),
                      patch.object(claim_state, "state_paths", return_value=paths),
                      patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(self.root)}),
                      patch.object(aws_config, "gpu_trial_root", return_value=self.root / "trials"),
                      patch.object(admission_client, "placement_status",
                                   return_value=admission_wire.PlacementStatusReply(active)) as read_status,
                      patch.object(process_stop, "read_user_unit", side_effect=read_user_unit),
                      patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver):
                    if machine == "cargo-aws":
                        _ = worker.enter_context(control_lock(aws_config.gpu_trial_root() / claim.claim_id))
                        tool = self.root / "systemctl"
                        _ = tool.write_text('#!/bin/sh\necho "$*" >> "$BUILD_TARGETS_STATE_DIR/stop-record"\n')
                        tool.chmod(0o700)
                        path_override = patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"])
                        _ = cast(object, worker.enter_context(path_override))
                    offers, _ = actions.options(15)
                    self.assertEqual(len(offers), 1)
                    reference, = offers
                    offer = offers[reference]
                    self.assertEqual((offer["pid"], offer["recipient_name"]), (copies.pid, "report"))
                    result = actions.stop(reference, offer["handle"], "")
                    assert not isinstance(result, kill_action.NoStopRoute)
                    self.assertEqual(result["stop"], kill_action.StopState.STOPPING)
                    self.assertEqual(copies.wait(TEST_HANG_GUARD_SECS), 143)
                    resumed = kill_action.KillActions(self.root)
                    resumed._recover((reference,))  # pyright: ignore[reportPrivateUsage]
                    saved = resumed._read(reference)  # pyright: ignore[reportPrivateUsage]
                    self.assertEqual(saved.result["stop"], kill_action.StopState.UNCONFIRMED)
                    deliver.assert_not_called()
                    unit_state = process_stop.UserUnitState.GONE
                    if machine == "cargo-aws":
                        self.assertIn("--user --no-block stop cloud-gate-" + claim.claim_id + ".service",
                                      (self.root / "stop-record").read_text().splitlines())
                        worker.close()
                    if machine in ("hana-gpu", "cargo-aws"):
                        closed = replace(active, state=placement.ClosedAssignment("lost"))
                        read_status.return_value = admission_wire.PlacementStatusReply(closed)
                        resumed._recover((reference,))  # pyright: ignore[reportPrivateUsage]
                        self.assertEqual(resumed._read(reference).result["stop"],  # pyright: ignore[reportPrivateUsage]
                                         kill_action.StopState.UNCONFIRMED)
                        deliver.assert_not_called()
                        if booked:
                            with book.transaction() as state:
                                state.gate_reservations[0] = replace(booking, state=ledger.GateTerminated(180, "i-fixture"))
                        else:
                            gpu_paths.run.unlink()
                            other = replace(assignment, attempt="other")
                            read_status.return_value = admission_wire.PlacementStatusReply(
                                replace(closed, assignment=other, claim=placement.assigned_claim_reference(other)))
                            resumed._recover((reference,))  # pyright: ignore[reportPrivateUsage]
                            deliver.assert_not_called()
                            read_status.return_value = admission_wire.PlacementStatusReply(closed)
                    if machine == "mac":
                        pending = claim_state.pending_start_path(paths,
                            claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt))
                        pending.parent.mkdir()
                        pending.touch()
                        paths.run.unlink()
                        resumed._recover((reference,))  # pyright: ignore[reportPrivateUsage]
                        self.assertEqual(resumed._read(reference).result["stop"],  # pyright: ignore[reportPrivateUsage]
                                         kill_action.StopState.UNCONFIRMED)
                        deliver.assert_not_called()
                        pending.unlink()
                    resumed._recover((reference,))  # pyright: ignore[reportPrivateUsage]
                    saved = resumed._read(reference)  # pyright: ignore[reportPrivateUsage]
                    self.assertEqual((saved.result["stop"], saved.result["delivery"]),
                                     (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT))
                    deliver.assert_called_once()

    def test_a_verify_call_outside_copies_has_no_copies_route(self) -> None:
        run = kill_action.KillCandidate(43, "103", 43, "103", "session", "nextest", "1")
        table = {40: memory_admit.ProcessIdentity(1, "100"), 41: memory_admit.ProcessIdentity(40, "101"),
                 42: memory_admit.ProcessIdentity(41, "102"), 43: memory_admit.ProcessIdentity(42, "103")}
        programs = {40: "zsh", 41: "verify.sh", 42: "bash", 43: "cargo"}
        members = staff.StaffSnapshot((staff.StaffRow(staff.StaffId("unit"), "unit", "report", staff.StaffRoot(),
                                                      current_session=staff.StaffId("session")),))

        def program(pid: int, _table: object) -> str:
            return programs.get(pid, "")

        with (patch.object(kill_action, "live", return_value=True),
              patch.object(kill_action, "program", side_effect=program)):
            self.assertIsInstance(kill_action.copies_verify_target(run, members, table), kill_action.NoStopRoute)
            programs[40] = "copies.py"
            with patch.object(kill_action, "detached_watcher", return_value=False):
                target = kill_action.copies_verify_target(run, members, table)
            self.assertEqual(target, kill_action.GateKillTarget(
                kill_action.GateRunCandidate(40, "100", "session", "verify.sh"),
                kill_action.GateChild(41, "101", "verify.sh"), staff.StaffId("unit"), "report, a unit director",
                "report", "unit director"))
            # A reused parent PID that started after the verify.sh process is not its copies.py run.
            table[40] = memory_admit.ProcessIdentity(1, "105")
            self.assertIsInstance(kill_action.copies_verify_target(run, members, table), kill_action.NoStopRoute)
        with patch.object(kill_action, "live", return_value=False):
            self.assertIsInstance(kill_action.copies_verify_target(run, members, table), kill_action.NoStopRoute)

    def test_a_session_cargo_step_stops_by_its_queue_place_tree_and_nothing_else(self) -> None:
        run = kill_action.KillCandidate(43, "103", 43, "103", "session", "build", "1")
        table = {40: memory_admit.ProcessIdentity(1, "100"), 41: memory_admit.ProcessIdentity(40, "101"),
                 43: memory_admit.ProcessIdentity(41, "103"), 44: memory_admit.ProcessIdentity(43, "104")}
        programs = {40: "claude", 41: "zsh", 43: "queue_place.py", 44: "cargo"}
        scope = {"detached": False}
        record: list[kill_action.DetachedRecordPath | kill_action.NoDetachedRecord] = [kill_action.NoDetachedRecord()]

        def program(pid: int, _table: object) -> str:
            return programs.get(pid, "")

        def detached(_pid: int) -> bool:
            return scope["detached"]

        def recorded(_pid: int) -> kill_action.DetachedRecordPath | kill_action.NoDetachedRecord:
            return record[0]

        def route() -> kill_action.OutsideCommandTree | kill_action.NoStopRoute:
            return kill_action.session_cargo_route(run, table)

        with (patch.object(kill_action, "live", return_value=True),
              patch.object(kill_action, "program", side_effect=program),
              patch.object(kill_action, "process_allows_kill", return_value=True),
              patch.object(kill_action, "gate_ancestor", return_value=False),
              patch.object(kill_action, "in_detached_scope", side_effect=detached),
              patch.object(kill_action, "detached_record", side_effect=recorded)):
            self.assertEqual(route(), kill_action.OutsideCommandTree())
            # Each of these owns the stop of the commands below it.
            for owner in ("verify.sh", "copies.py", "gate.py", "validate_ci.sh", "ci_cargo_front.py"):
                programs[41] = owner
                self.assertIsInstance(route(), kill_action.NoStopRoute, owner)
            programs[41] = "zsh"
            # Only the queue place process roots the tree; a bare Cargo process is not a queue place.
            programs[43] = "cargo"
            self.assertIsInstance(route(), kill_action.NoStopRoute)
            programs[43] = "queue_place.py"
            scope["detached"] = True
            self.assertIsInstance(route(), kill_action.NoStopRoute)
            scope["detached"] = False
            record[0] = kill_action.DetachedRecordPath(self.root / "run.json")
            self.assertIsInstance(route(), kill_action.NoStopRoute)
            record[0] = kill_action.NoDetachedRecord()
            with patch.object(kill_action, "process_allows_kill", return_value=False):
                self.assertIsInstance(route(), kill_action.NoStopRoute)
        with patch.object(kill_action, "live", return_value=False):
            self.assertIsInstance(route(), kill_action.NoStopRoute)

    def ready_fixture(self, command: Sequence[str]) -> ManagedProcess[bytes]:
        """Start a fixture and return when it prints ready. The cleanup ends its process group."""
        process = self.enterContext(launch(command, stdout=subprocess.PIPE))

        def end_fixture() -> None:
            process.send_group_signal(signal.SIGKILL)
            _ = process.wait(TEST_HANG_GUARD_SECS)

        self.addCleanup(end_fixture)
        assert process.stdout is not None
        self.assertTrue(select.select([process.stdout], [], [], TEST_HANG_GUARD_SECS)[0], "the fixture did not start")
        self.assertEqual(cast(bytes, process.stdout.readline()), b"ready\n")
        return process

    def test_a_session_cargo_step_kill_stops_its_queue_place_tree(self) -> None:
        self.check_session_cargo_kill(HOLDING_PLACE)

    def test_a_session_cargo_step_kill_stops_a_queue_place_that_waits_in_bash(self) -> None:
        self.check_session_cargo_kill(WAITING_PLACE)

    def check_session_cargo_kill(self, body: str) -> None:
        folder = self.root / "session-cargo"
        folder.mkdir()
        holder_script = folder / "queue_place.py"
        _ = holder_script.write_text(body)
        holder = self.ready_fixture([sys.executable, str(holder_script)])
        self.assertEqual(Path(os.readlink(f"/proc/{holder.pid}/exe")).name.startswith("bash"), body == WAITING_PLACE)
        processes = memory_admit.process_table(kill_action.PROC)
        # Only the fixture tree: the test's own ancestors can be a gate run.
        table = {pid: processes[pid] for pid in memory_admit.process_tree({holder.pid: processes[holder.pid].start},
                                                                            processes)}
        start = processes[holder.pid].start
        run = kill_action.KillCandidate(holder.pid, start, holder.pid, start, "session", "build", "1")
        members = staff.StaffSnapshot((staff.StaffRow(staff.StaffId("unit"), "unit", "report", staff.StaffRoot(),
                                                      current_session=staff.StaffId("session")),))
        with (patch.object(kill_action, "in_detached_scope", return_value=False),
              patch.object(kill_action, "detached_record", return_value=kill_action.NoDetachedRecord())):
            target = kill_action.session_cargo_target(run, members, table)
            # No staff row for the session means no recipient and no Kill.
            self.assertIsInstance(kill_action.session_cargo_target(run, staff.StaffSnapshot(()), table),
                                  kill_action.NoStopRoute)
        assert isinstance(target, kill_action.TreeKillTarget)
        self.assertEqual((target.candidate, target.route), (run, kill_action.OutsideCommandTree()))
        reference = run.reference
        actions = kill_action.KillActions(self.root)
        with (patch.object(kill_action, "live_targets", return_value={reference: target}) as queued,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver):
            offers, _ = actions.options(15)
            self.assertEqual((offers[reference]["step"], offers[reference]["pid"]), ("build", holder.pid))
            result = actions.stop(reference, offers[reference]["handle"], "")
            assert not isinstance(result, kill_action.NoStopRoute)
            # stop() checks the tree route again from the queued rows.
            self.assertEqual(queued.call_count, 2)
            self.assertNotEqual(holder.wait(TEST_HANG_GUARD_SECS), 0)
        saved = actions._read(reference)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual((saved.result["stop"], saved.result["delivery"]),
                         (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT))
        self.assertIsInstance(saved.route, kill_action.OutsideCommandTree)
        self.assertIn('"build"', saved.message)
        deliver.assert_called_once()
        self.assertFalse(any(process.parent == holder.pid
                             for process in memory_admit.process_table(kill_action.PROC).values()))

    def test_a_session_verify_call_stops_by_its_top_verify_sh_and_nothing_else(self) -> None:
        run = kill_action.KillCandidate(43, "103", 43, "103", "session", "nextest", "1")
        table = {40: memory_admit.ProcessIdentity(1, "100"), 41: memory_admit.ProcessIdentity(40, "101"),
                 42: memory_admit.ProcessIdentity(41, "102"), 43: memory_admit.ProcessIdentity(42, "103")}
        programs = {40: "claude", 41: "zsh", 42: "verify.sh", 43: "verify.sh"}
        members = staff.StaffSnapshot((staff.StaffRow(staff.StaffId("unit"), "unit", "report", staff.StaffRoot(),
                                                      current_session=staff.StaffId("session")),))
        scope = {"detached": False}
        record: list[kill_action.DetachedRecordPath | kill_action.NoDetachedRecord] = [kill_action.NoDetachedRecord()]

        def program(pid: int, _table: object) -> str:
            return programs.get(pid, "")

        def detached(_pid: int) -> bool:
            return scope["detached"]

        def recorded(_pid: int) -> kill_action.DetachedRecordPath | kill_action.NoDetachedRecord:
            return record[0]

        def target(snapshot: staff.StaffSnapshot = members) -> kill_action.GateKillTarget | kill_action.NoStopRoute:
            return kill_action.session_verify_target(run, snapshot, table)

        with (patch.object(kill_action, "live", return_value=True),
              patch.object(kill_action, "program", side_effect=program),
              patch.object(kill_action, "gate_ancestor", return_value=False),
              patch.object(kill_action, "in_detached_scope", side_effect=detached),
              patch.object(kill_action, "detached_record", side_effect=recorded)):
            # TERM goes to the top verify.sh, which stops its step; the row is that verify.sh.
            self.assertEqual(target(), kill_action.GateKillTarget(
                kill_action.GateRunCandidate(42, "102", "session", "verify.sh"),
                kill_action.GateChild(42, "102", "verify.sh"), staff.StaffId("unit"), "report, a unit director",
                "report", "unit director"))
            self.assertIsInstance(target(staff.StaffSnapshot(())), kill_action.NoStopRoute)
            # Each of these owns the stop of the commands below it.
            for owner in ("copies.py", "gate.py", "validate_ci.sh", "ci_cargo_front.py"):
                programs[41] = owner
                self.assertIsInstance(target(), kill_action.NoStopRoute, owner)
            programs[41] = "zsh"
            programs[42] = programs[43] = "cargo"
            self.assertIsInstance(target(), kill_action.NoStopRoute)
            programs[42] = programs[43] = "verify.sh"
            scope["detached"] = True
            self.assertIsInstance(target(), kill_action.NoStopRoute)
            scope["detached"] = False
            record[0] = kill_action.DetachedRecordPath(self.root / "run.json")
            self.assertIsInstance(target(), kill_action.NoStopRoute)
            record[0] = kill_action.NoDetachedRecord()
            # A reused parent PID that started after its child is not that child's verify.sh.
            table[42] = memory_admit.ProcessIdentity(41, "104")
            self.assertEqual(target(), kill_action.GateKillTarget(
                kill_action.GateRunCandidate(43, "103", "session", "verify.sh"),
                kill_action.GateChild(43, "103", "verify.sh"), staff.StaffId("unit"), "report, a unit director",
                "report", "unit director"))
        with patch.object(kill_action, "live", return_value=False):
            self.assertIsInstance(target(), kill_action.NoStopRoute)

    def test_a_session_verify_call_kill_terms_its_verify_sh_and_is_stopped_when_it_ends(self) -> None:
        self.check_session_verify_kill(HOLDING_VERIFY, "verify.sh")

    def test_a_session_verify_call_that_waits_in_wait_sh_stops_from_the_page(self) -> None:
        self.check_session_verify_kill(WAITING_VERIFY, "wait.sh")

    def check_session_verify_kill(self, body: str, shown: str) -> None:
        folder = self.root / "session-verify"
        folder.mkdir()
        leader_script = folder / "verify.sh"
        _ = leader_script.write_text(body)
        leader = self.ready_fixture(["bash", str(leader_script)])
        processes = memory_admit.process_table(kill_action.PROC)
        # Only the fixture tree: the test's own ancestors can be a gate run.
        table = {pid: processes[pid] for pid in memory_admit.process_tree({leader.pid: processes[leader.pid].start},
                                                                            processes)}
        arguments = live_process_arguments(kill_action.PROC / str(leader.pid), processes[leader.pid].start)
        assert isinstance(arguments, list)
        self.assertEqual(command_program(arguments), shown)
        (step,) = (pid for pid in table if table[pid].parent == leader.pid)
        run = kill_action.KillCandidate(step, processes[step].start, step, processes[step].start, "session",
                                        "nextest", "1")
        members = staff.StaffSnapshot((staff.StaffRow(staff.StaffId("unit"), "unit", "report", staff.StaffRoot(),
                                                      current_session=staff.StaffId("session")),))
        with (patch.object(kill_action, "in_detached_scope", return_value=False),
              patch.object(kill_action, "detached_record", return_value=kill_action.NoDetachedRecord())):
            target = kill_action.queued_target(run, members, table)
            # A call with no local step, such as a Hana check on AWS, starts from its own verify.sh.
            self.assertEqual(kill_action.verify_owner_target(
                LiveBuildRun(leader.pid, processes[leader.pid].start, 0.0), "session", members, table), target)
        assert isinstance(target, kill_action.GateKillTarget)
        self.assertEqual((target.candidate.row_pid, target.route), (leader.pid, kill_action.GateChild(
            leader.pid, processes[leader.pid].start, "verify.sh")))
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)
        with (patch.object(kill_action, "live_targets", return_value={reference: target}) as queued,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver):
            offers, _ = actions.options(15)
            self.assertEqual((offers[reference]["step"], offers[reference]["pid"]), ("verify.sh", leader.pid))
            result = actions.stop(reference, offers[reference]["handle"], "")
            assert not isinstance(result, kill_action.NoStopRoute)
            self.assertEqual(result["stop"], kill_action.StopState.STOPPING)
            # stop() checks the Verify route again from the queued rows.
            self.assertEqual(queued.call_count, 2)
            # verify.sh stops its step on TERM and ends with 143.
            self.assertEqual(leader.wait(TEST_HANG_GUARD_SECS), 143)
            actions._recover((reference,))  # pyright: ignore[reportPrivateUsage]
        saved = actions._read(reference)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual((saved.result["stop"], saved.result["delivery"]),
                         (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT))
        self.assertIn('"verify.sh"', saved.message)
        deliver.assert_called_once()

    def test_a_verify_call_between_steps_keeps_the_route_of_its_steps(self) -> None:
        # List 1010 row f: between steps the route starts from the run's own verify.sh.
        table = {41: memory_admit.ProcessIdentity(1, "101"), 42: memory_admit.ProcessIdentity(41, "102")}
        programs = {41: "zsh", 42: "verify.sh"}
        members = staff.StaffSnapshot((staff.StaffRow(staff.StaffId("unit"), "unit", "report", staff.StaffRoot(),
                                                      current_session=staff.StaffId("session")),))
        run = LiveBuildRun(42, "102", 0.0)

        def program(pid: int, _table: object) -> str:
            return programs.get(pid, "")

        expected = kill_action.GateKillTarget(
            kill_action.GateRunCandidate(42, "102", "session", "verify.sh"),
            kill_action.GateChild(42, "102", "verify.sh"), staff.StaffId("unit"), "report, a unit director",
            "report", "unit director")
        with (patch.object(kill_action, "live", return_value=True),
              patch.object(kill_action, "program", side_effect=program),
              patch.object(kill_action, "gate_ancestor", return_value=False),
              patch.object(kill_action, "in_detached_scope", return_value=False),
              patch.object(kill_action, "detached_record", return_value=kill_action.NoDetachedRecord()),
              patch.object(kill_action, "resolved_target", return_value=kill_action.NoStopRoute())):
            target = kill_action.verify_owner_target(run, "session", members, table)
            self.assertEqual(target, expected)
            # The step row below the same verify.sh has the same reference, so the row keeps one Kill.
            step = kill_action.KillCandidate(43, "103", 43, "103", "session", "nextest", "1")
            table[43] = memory_admit.ProcessIdentity(42, "103")
            programs[43] = "cargo"
            self.assertEqual(kill_action.queued_target(step, members, table), expected)
            self.assertIsInstance(kill_action.verify_owner_target(run, "", members, table), kill_action.NoStopRoute)
            programs[42] = "copies.py"
            self.assertIsInstance(kill_action.verify_owner_target(run, "session", members, table),
                                  kill_action.NoStopRoute)
        self.assertEqual(kill_action.staff_session(members, "unit"), "session")
        self.assertEqual(kill_action.staff_session(members, "other"), "")

    def test_between_steps_runs_lists_the_held_slots_with_a_staff_row(self) -> None:
        inputs = captured_reading().explanation.decided_from
        held = LiveBuildRun(101, "101", inputs.now - 60)
        absent = records.EndedStepFactNotRecorded()
        facts = records.EndedStepFacts("check", records.PackageNotRecorded(), absent, "/fixture", staff.StaffId("unit"))
        no_staff = records.EndedStepFacts("check", records.PackageNotRecorded(), absent, "/fixture",
                                          records.NoEndedStepStaff())
        slots = (records.BetweenStepsSlot(held, "held", records.GIB, inputs.now + 10, facts),
                 records.BetweenStepsSlot(LiveBuildRun(102, "102", 0.0), "old", records.GIB, inputs.now - 1, facts),
                 records.BetweenStepsSlot(LiveBuildRun(103, "103", 0.0), "nobody", records.GIB, inputs.now + 10,
                                          no_staff))
        explanation = memory_admit.queue_read_from(replace(inputs, slots=slots), admission_policy_fixture()).explanation
        # An expired slot and a slot with no staff row give no run.
        self.assertEqual(kill_action.between_steps_runs(explanation), [(held, "unit")])

    def test_gate_run_kill_waits_while_the_copies_run_lives_and_resends_no_term(self) -> None:
        copies = self.gate_run()
        target = self.gate_target(copies)
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)
        with (patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "live_gate_targets", return_value={reference: target}),
              patch.object(signal, "pidfd_send_signal") as send_signal,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver):
            offers, _ = actions.options(15)
            result = actions.stop(reference, offers[reference]["handle"], "")
            assert not isinstance(result, kill_action.NoStopRoute)
            actions._recover((reference,))  # pyright: ignore[reportPrivateUsage]
            saved = actions._read(reference)  # pyright: ignore[reportPrivateUsage]
            # The copies.py run still lives, so the stop stays Stopping and no second TERM goes out.
            self.assertIsInstance(saved.stage, kill_action.GateStopSent)
            self.assertEqual(saved.result["stop"], kill_action.StopState.STOPPING)
            self.assertEqual(send_signal.call_args_list, [call(ANY, signal.SIGTERM)])
            deliver.assert_not_called()
            # A second offer is absent while the stop runs.
            self.assertNotIn(reference, actions.options(15)[0])

    def test_gate_run_kill_reports_already_ended_when_the_copies_run_ends_before_term(self) -> None:
        copies = self.gate_run()
        target = self.gate_target(copies)
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)
        with (patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "live_gate_targets", return_value={reference: target}),
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver):
            offers, _ = actions.options(15)
            copies.kill()
            _ = copies.wait()
            with patch.object(kill_action, "live_gate_targets", return_value={}):
                self.assertIsInstance(actions.stop(reference, offers[reference]["handle"], ""), kill_action.NoStopRoute)
            action = kill_action.SavedKillAction("a" * 32, target.candidate,
                {"reference": reference, "kill_number": 1, "step": "test all", "pid": copies.pid,
                 "stop": kill_action.StopState.STOPPING, "delivery": kill_action.DeliveryState.PENDING,
                 "time": "07:40 EST", "recipient_name": "report", "recipient_role": "unit director"},
                target.recipient, "fixture", kill_action.StopRequested(), target.route)
            finished = actions._advance(action)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(finished.result["stop"], kill_action.StopState.ALREADY_ENDED)
        deliver.assert_not_called()

    def test_detached_stop_uses_the_public_api_with_the_saved_route_check(self) -> None:
        target = self.detached_target()
        route = target.route
        reason = "Stopped from the Builds page."
        moved = replace(route, run_slice={**route.run_slice, "inode": route.run_slice["inode"] + 1})
        self.save_unfinished_request(target)
        action = replace(self.saved_action(target), message=reason)

        def stop_detached(_record: Path, _reason: str, *, check: Callable[[], bool], stop_notice_id: str) -> bool:
            self.assertEqual(stop_notice_id, self.saved_action(target).id)
            return check()

        with (patch.object(process_stop, "stop_slice") as stop_slice,
              patch.object(detached_runs, "stop_command", side_effect=stop_detached) as stop,
              patch.object(memory_admit, "process_table", return_value={}),
              patch.object(kill_action, "stop_route", side_effect=[route, moved])):
            self.assertTrue(kill_action.request_stop(action))
            self.assertFalse(kill_action.request_stop(action))
        self.assertEqual([call.args for call in stop.call_args_list], [(route.record, reason)] * 2)
        self.assertEqual([call.kwargs["stop_notice_id"] for call in stop.call_args_list], [action.id] * 2)
        stop_slice.assert_not_called()

    def test_standalone_cargo_has_no_stop_route(self) -> None:
        target = self.detached_target()
        proc = self.root / "proc"
        owner = proc / "17"
        owner.mkdir(parents=True)
        _ = (owner / "environ").write_bytes(b"")
        table = {17: memory_admit.ProcessIdentity(1, "123")}
        with (patch.object(kill_action, "PROC", proc),
              patch.object(kill_action, "program", return_value="cargo"),
              patch.object(kill_action, "live", return_value=True)):
            self.assertIsInstance(kill_action.stop_route(target.candidate, target.recipient, table),
                                  kill_action.NoStopRoute)

    def test_routes_are_unavailable_without_pidfd_support(self) -> None:
        target = self.detached_target()
        with (patch.object(process_stop, "supported", return_value=False),
              patch.object(kill_action, "detached_command") as detached):
            self.assertIsInstance(kill_action.stop_route(target.candidate, target.recipient, {}), kill_action.NoStopRoute)
        detached.assert_not_called()

    def scoped_target(self, *, published: bool = True, verify: bool = False, kind: staff.Kind = "worker",
                      ) -> tuple[kill_action.KillTarget[kill_action.KillCandidate],
                                 dict[int, memory_admit.ProcessIdentity], Path]:
        """Match a verified detached command to a step scope in its run slice."""
        target = self.detached_target(published=False, verify=verify, step="clippy" if verify else "check")
        proc = self.root / "proc"
        cgroups = self.root / "cgroups"
        route = target.route
        holder = 18
        run = replace(target.candidate, holder_pid=holder, holder_start="124")
        launcher = proc / str(route.group)
        step = proc / str(holder)
        for process in (launcher, step):
            process.mkdir(parents=True)
            _ = (process / "environ").write_text(f"UNIT_DETACHED_RECORD={route.record}\0")

        member_scope = Path(route.run_slice["path"]) / "run-holder.scope"
        scope_folder = cgroups / member_scope.relative_to("/")
        scope_folder.mkdir(parents=True)
        _ = (scope_folder.parent / "cgroup.procs").write_text("")
        _ = (scope_folder / "cgroup.procs").write_text(f"{holder}\n")
        _ = (step / "cgroup").write_text(f"0::{member_scope}\n")
        identity = scope_folder.parent.stat()
        run_slice: process_stop.RunSliceIdentity = {**route.run_slice, "device": identity.st_dev, "inode": identity.st_ino}
        route = replace(route, run_slice=run_slice)
        target = replace(target, candidate=run, route=route)
        if published:
            self.write_run(target, command_pid=route.group, command_group=route.group, command_started=route.started)
        table = {route.group: memory_admit.ProcessIdentity(route.supervisor, route.started),
                 holder: memory_admit.ProcessIdentity(route.group, run.holder_start)}
        write_process(proc, route.group, parent=route.supervisor, start=route.started)
        write_process(proc, holder, parent=route.group, start=run.holder_start)
        _ = (launcher / "cmdline").write_bytes(b"cargo\0check\0")
        _ = (step / "cmdline").write_bytes(b"cargo\0check\0")
        caller = staff.StaffRow(target.recipient, kind, target.recipient_name, staff.StaffRoot(),
                                current_session=staff.StaffId(run.session))
        reading = reservation_reading()
        if verify:
            step_shell = 16
            table[step_shell] = memory_admit.ProcessIdentity(route.group, route.started)
            table[holder] = memory_admit.ProcessIdentity(step_shell, run.holder_start)
            leader_scope = member_scope.with_name("verify.scope")
            leader_folder = cgroups / leader_scope.relative_to("/")
            leader_folder.mkdir()
            _ = (leader_folder / "cgroup.procs").write_text(f"{route.group}\n")
            write_process(proc, step_shell, parent=route.group, start=route.started)
            write_process(proc, holder, parent=step_shell, start=run.holder_start)
            _ = (launcher / "cmdline").write_bytes(b"bash\0/fixture/verify.sh\0lint\0+\0test\0")
            _ = (launcher / "cgroup").write_text(f"0::{leader_scope}\n")
            _ = (proc / str(step_shell) / "cmdline").write_bytes(b"bash\0/fixture/verify.sh\0lint\0")
            _ = (proc / str(step_shell) / "environ").write_bytes(b"")
            _ = (proc / str(step_shell) / "cgroup").write_text(f"0::{member_scope}\n")
            _ = (scope_folder / "cgroup.procs").write_text(f"{step_shell}\n{holder}\n")
            _ = (step / "cmdline").write_bytes(b"cargo\0clippy\0")
            explanation = reading.explanation
            (entry,) = explanation.running
            (saved,) = explanation.decided_from.reservations
            run_step = replace(entry.step, step=run.step, pid=holder, session_id=run.session,
                               run=LiveBuildRun(run.row_pid, run.row_start, 0),
                               verify=VerifyCall("lint", "verify lint + test", 1, 2))
            reservation: records.Reservation = {**saved, "pid": holder, "start_time": run.holder_start,
                                                "admitted_at": run.admitted_at}
            inputs = replace(explanation.decided_from, running=(run_step,), reservations=(reservation,))
            reading = replace(reading, explanation=replace(explanation, decided_from=inputs,
                              running=(replace(entry, step=run_step),)))
        else:
            _ = self.enterContext(patch.object(kill_action, "program", return_value="cargo"))
            _ = self.enterContext(patch.object(kill_action, "candidate", return_value=run))
        for context in (
            patch.object(kill_action, "PROC", proc),
            patch.object(kill_action, "live", return_value=True),
            patch.object(kill_action, "in_group", return_value=not verify),
            patch.object(detached_run_process, "supervisor_match", return_value=True),
            patch.object(process_stop, "pin_process", return_value=nullcontext(5)),
            patch.object(process_stop, "PROC", proc),
            patch.object(process_stop, "CGROUP_ROOT", cgroups),
            patch.object(store, "host_name", return_value="natedev"),
            patch.object(admission_client, "view", return_value=reading),
            patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((caller,))),
            patch.object(memory_admit, "process_table", return_value=table),
        ):
            _ = self.enterContext(context)
        return target, table, member_scope

    def test_one_kill_options_request_reads_the_queue_the_staff_rows_and_the_processes_once(self) -> None:
        # List 2801: each target source read the whole admission view and the staff rows again.
        target, _, _ = self.scoped_target()

        def outside(reads: kill_action.LiveReads) -> dict[str, kill_action.OutsideKillTarget]:
            _ = (reads.view, reads.members, reads.processes)
            return {}

        with (patch.object(admission_client, "view", wraps=admission_client.view) as view,
              patch.object(staff, "snapshot", wraps=staff.snapshot) as members,
              patch.object(memory_admit, "process_table", wraps=memory_admit.process_table) as processes):
            offers, _ = kill_action.KillActions(self.root, outside).options(15)
        self.assertEqual(list(offers), [target.candidate.reference])
        self.assertEqual((view.call_count, members.call_count, processes.call_count), (1, 1, 1))

    def test_detached_route_matches_the_saved_slice_for_a_step_scope(self) -> None:
        target, table, member_scope = self.scoped_target()
        run, route = target.candidate, target.route
        self.assertEqual(kill_action.stop_route(run, target.recipient, table), route)
        other_slice = member_scope.parent.with_name("builds-detached-other.slice")
        step = kill_action.PROC / str(run.holder_pid)
        _ = (step / "cgroup").write_text(f"0::{other_slice / member_scope.name}\n")
        self.assertIsInstance(kill_action.stop_route(run, target.recipient, table), kill_action.NoStopRoute)

    def test_record_without_the_completion_contract_has_no_kill_offer_and_rejects_a_stale_handle(self) -> None:
        target, _, _ = self.scoped_target()
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)
        offers, _ = actions.options(15)
        path = target.route.record
        record = worker_lifecycle.read_json_object(path)
        self.assertIs(record.pop("completion_after_slice_cleanup"), True)
        _ = path.write_text(json.dumps(record))

        with (patch.object(detached_runs, "stop_command") as stop,
              patch.object(kill_action, "deliver") as send):
            self.assertEqual(actions.options(15), ({}, []))
            self.assertIsInstance(actions.stop(reference, offers[reference]["handle"], ""), kill_action.NoStopRoute)

        stop.assert_not_called()
        send.assert_not_called()

    def test_launcher_record_without_a_published_supervisor_has_no_kill_offer(self) -> None:
        target, _, _ = self.scoped_target(published=False)
        record = worker_lifecycle.read_json_object(target.route.record)
        self.assertNotIn("command_started", record)
        self.assertNotIn("completion_after_slice_cleanup", record)

        with patch.object(detached_runs, "command_group") as group:
            self.assertEqual(kill_action.KillActions(self.root).options(15), ({}, []))
        group.assert_not_called()

    def test_record_with_the_completion_contract_gets_kill_and_stops_after_the_slice_empties(self) -> None:
        for unconfirmed in (False, True):
            with self.subTest(unconfirmed=unconfirmed):
                self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                with patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root)}):
                    self.check_detached_stop_result(unconfirmed=unconfirmed)

    def test_kill_keeps_cleanup_unconfirmed_when_a_controller_record_is_unreadable(self) -> None:
        cases: tuple[tuple[bool, Literal["missing", "nested"]], ...] = (
            (True, "missing"), (False, "missing"), (True, "nested"),
        )
        for known_unit, record_state in cases:
            with self.subTest(known_unit=known_unit, record_state=record_state):
                self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                with patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root)}):
                    self.check_detached_stop_result(unconfirmed=known_unit, record_state=record_state)

    def check_detached_stop_result(
        self, *, unconfirmed: bool, record_state: Literal["none", "missing", "nested"] = "none",
    ) -> None:
        target, _, member_scope = self.scoped_target()
        events = process_stop.CGROUP_ROOT / member_scope.parent.relative_to("/") / "cgroup.events"
        _ = events.write_text("populated 1\n")
        _ = write_config_fixture(self.root / "shutdown.conf", "stop_grace_seconds=2\nkill_grace_seconds=5")
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)

        with (patch.object(detached_runs, "stop_builds_slice", side_effect=process_stop.SliceStopFailed("fixture slice busy"))
                  as stop,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as send):
            offers, _ = actions.options(15)
            pending = actions.stop(reference, offers[reference]["handle"], "")
            self.assertEqual(actions.options(15), ({}, [pending]))
            self.assertEqual(self.saved_action(target).result["stop"], kill_action.StopState.STOPPING)
            stop.assert_called_once_with(target.route.run_slice, 2, 5)
            send.assert_not_called()

            _ = events.write_text("populated 0\n")
            unit = "cloud-gate-" + "a" * 32
            if unconfirmed or record_state != "none":
                folder = self.root / "claude-gate-controllers" / target.route.run_slice["unit"]
                folder.mkdir(parents=True)
                if unconfirmed:
                    record = folder / "fixture.controller"
                    _ = record.write_text(json.dumps({"unit": unit, "timeout": 10, "folder": str(self.root)}))
                    _ = record.with_suffix(".unconfirmed").write_text(f"{unit}: fixture cleanup unconfirmed\n")
                if record_state != "none":
                    incomplete = folder / f"{record_state}.controller"
                    _ = incomplete.with_suffix(".unconfirmed").write_text("fixture cleanup unconfirmed\n")
                    if record_state == "nested":
                        depth = 10_000
                        _ = incomplete.write_text("[" * depth + "0" + "]" * depth)
            self.finish_run(target)
            errors = StringIO()
            with redirect_stderr(errors):
                result = self.resume()

        stop.assert_called_once()
        if unconfirmed or record_state != "none":
            self.assertEqual((result["stop"], result["delivery"]),
                             (kill_action.StopState.UNCONFIRMED, kill_action.DeliveryState.PENDING))
            self.assertNotIn("reason", result)
            if unconfirmed:
                self.assertIn(unit, errors.getvalue())
            if record_state != "none":
                self.assertIn(f"{record_state}.controller", errors.getvalue())
            if record_state == "nested":
                self.assertIn("maximum recursion depth exceeded", errors.getvalue())
            send.assert_not_called()
        else:
            self.assertEqual((result["stop"], result["delivery"]),
                             (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT))
            send.assert_called_once()

    def test_kill_checks_cleanup_submission_receipt_after_the_client_dies(self) -> None:
        for receipt in (False, True):
            with self.subTest(receipt=receipt):
                self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                self.check_cleanup_submission_stop(receipt=receipt)

    def check_cleanup_submission_stop(self, *, receipt: bool) -> None:
        target, _, member_scope = self.scoped_target()
        run_slice = target.route.run_slice
        events = process_stop.CGROUP_ROOT / member_scope.parent.relative_to("/") / "cgroup.events"
        _ = events.write_text("populated 0\n")
        install_aws_fixture_settings(self.root)
        config = self.root / ".claude/config"
        config.mkdir(parents=True)
        install_aws_fixture_settings(config)
        _ = write_config_fixture(self.root / "send.conf")
        _ = write_config_fixture(self.root / "user_zone.conf")
        _ = write_config_fixture(self.root / "shutdown.conf", "stop_grace_seconds=2\nkill_grace_seconds=5")
        folder = self.root / ("a" * 32)
        unit = cloud_gate_run.gate_unit(folder)
        invocation = "b" * 32

        def abandoned_submission() -> int:
            def interrupted_cleanup(_folder: Path, _worker: cloud_gate.GateWorker, *, on_empty: Callable[[int], None]) -> bool:
                del on_empty
                os._exit(73)

            def client(command: Sequence[str]) -> int:
                environment = dict(argument.removeprefix("--setenv=").split("=", 1)
                                   for argument in command if argument.startswith("--setenv="))
                with (patch.dict(os.environ, {**environment, "INVOCATION_ID": invocation}),
                      patch.object(sys, "argv", command[command.index("scripts.aws_target.cloud_gate"):]),
                      patch.object(cloud_gate, "cleanup_folder", side_effect=interrupted_cleanup)):
                    return cloud_gate.main()

            with (patch("scripts.lib.process_stop._cgroup_path", return_value=member_scope),
                  patch.object(process_stop, "read_user_unit", side_effect=AssertionError("The client died"))):
                return int(not cloud_gate_run.submit_attempt_cleanup(folder, self.root, client))

        environment = {**os.environ, "HOME": str(self.root), "CONF_DIR": str(self.root), "XDG_RUNTIME_DIR": str(self.root),
                       process_stop.DETACHED_SLICE_ENV: run_slice["unit"],
                       "AWS_TARGET_CONFIG": str(self.root / "aws_target.conf")}
        child = forked_main(abandoned_submission, (), environment, self.root, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(child.returncode, 73, child.stderr)
        index, = (self.root / "claude-gate-controllers" / run_slice["unit"]).glob("*.controller")
        record = process_stop.GateController.read(index).record
        self.assertEqual(record.with_suffix(".started").read_text().strip(), invocation)

        def stop_unit(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(command, ["systemctl", "--user", "stop", unit])
            if receipt:
                with patch.dict(os.environ, {process_stop.GATE_CONTROLLER_ENV: str(record), "INVOCATION_ID": invocation}):
                    process_stop.record_gate_controller_cleanup()
            return subprocess.CompletedProcess(command, 0, "", "")

        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)
        active = process_stop.UserUnitReading(process_stop.UserUnitState.LIVE, invocation, "")
        gone = process_stop.UserUnitReading(process_stop.UserUnitState.GONE, "", "")
        errors = StringIO()
        with (patch.dict(os.environ, environment), redirect_stderr(errors),
              patch.object(process_stop, "read_user_unit", side_effect=[active, gone]) as read_unit,
              patch.object(subprocess, "run", side_effect=stop_unit) as stop,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as send):
            offers, _ = actions.options(15)
            _ = actions.stop(reference, offers[reference]["handle"], "")
            self.assertEqual(self.saved_action(target).result["stop"], kill_action.StopState.STOPPING)
            stop.assert_called_once()
            self.assertEqual(read_unit.call_args_list, [call(unit, ANY), call(unit, ANY)])
            send.assert_not_called()
            self.finish_run(target)
            result = self.resume()

        self.assertEqual(result["stop"], kill_action.StopState.STOPPED if receipt else kill_action.StopState.UNCONFIRMED)
        self.assertNotIn("reason", result)
        if receipt:
            send.assert_called_once()
        else:
            self.assertIn(f"Its cause is in the cleanup log: {unit}.", errors.getvalue())
            self.assertNotIn("ExecStopPost", errors.getvalue())
            send.assert_not_called()

    def test_a_detached_verify_call_of_a_director_stops_from_the_page(self) -> None:
        # List 1079: a unit director's typed verify.sh call detaches; the page offers its Kill to the director.
        target, _, scope = self.scoped_target(verify=True, kind="unit")
        events = process_stop.CGROUP_ROOT / scope.parent.relative_to("/") / "cgroup.events"
        _ = events.write_text("populated 1\n")
        _ = write_config_fixture(self.root / "shutdown.conf", "stop_grace_seconds=2\nkill_grace_seconds=5")
        actions = kill_action.KillActions(self.root)
        (reference,) = kill_action.live_targets(kill_action.LiveReads())
        offered = kill_action.live_targets(kill_action.LiveReads())[reference]
        assert isinstance(offered, kill_action.KillTarget)
        self.assertEqual((offered.route, offered.recipient, offered.recipient_role),
                         (target.route, target.recipient, "unit director"))

        def slice_still_stopping(scope: process_stop.RunSliceIdentity, _grace: float, _kill_grace: float) -> None:
            self.assertEqual(scope, target.route.run_slice)
            raise process_stop.SliceStopFailed("The verify step is still stopping")

        offers, _ = actions.options(15)
        with (patch.object(detached_runs, "stop_builds_slice", side_effect=slice_still_stopping) as stop,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as send):
            pending = actions.stop(reference, offers[reference]["handle"], "")
            assert not isinstance(pending, kill_action.NoStopRoute)
            self.assertEqual(pending["stop"], kill_action.StopState.STOPPING)
            stop.assert_called_once_with(target.route.run_slice, 2, 5)
            send.assert_not_called()

    def test_a_detached_verify_accepts_its_kill_offer_with_a_remote_claim(self) -> None:
        target, _, scope = self.scoped_target(verify=True, kind="unit")
        route = target.route
        events = process_stop.CGROUP_ROOT / scope.parent.relative_to("/") / "cgroup.events"
        _ = events.write_text("populated 1\n")
        _ = write_config_fixture(self.root / "shutdown.conf", "stop_grace_seconds=2\nkill_grace_seconds=5")
        actions = kill_action.KillActions(self.root)
        claim = placement.ProviderClaimReference(
            "ssh", "hana-gpu", claim_state.RepositoryScope("hana"),
            execution_identity.assigned_claim_id("episode", "attempt"), "episode", "attempt")
        owner = LiveBuildRun(route.group, route.started, 0)
        step = replace(self.gate_step(owner), step="nextest", job=StepJob("test"),
                       assignment_target="hana-gpu", started_at=captured_reading().explanation.now - 30,
                       session_id=target.candidate.session, remote_claim=claim,
                       verify=VerifyCall("test", "verify test hana", 1, 1))
        remote = captured_reading(running=(step,))

        with (patch.object(admission_client, "view", return_value=remote) as view,
              patch.object(detached_runs, "stop_builds_slice",
                           side_effect=process_stop.SliceStopFailed("The verify step is still stopping")) as stop,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as send):
            offers, _ = actions.options(15)
            reference, = offers
            handle = offers[reference]["handle"]
            replacement = replace(claim, attempt="next", claim_id=execution_identity.assigned_claim_id("episode", "next"))
            view.return_value = captured_reading(running=(replace(step, remote_claim=replacement),))
            self.assertIsInstance(actions.stop(reference, handle, ""), kill_action.NoStopRoute)
            stop.assert_not_called()
            view.return_value = remote
            pending = actions.stop(reference, handle, "")
            assert not isinstance(pending, kill_action.NoStopRoute), "The offered remote claim is still current."
            self.assertEqual(pending["stop"], kill_action.StopState.STOPPING)
            stop.assert_called_once_with(route.run_slice, 2, 5)
            send.assert_not_called()
            current = kill_action.live_targets(kill_action.LiveReads())[reference]
            assert isinstance(current, kill_action.KillTarget)
            self.assertEqual(self.saved_action(current).remote_claims, (claim,))

    def test_verify_kill_waits_for_the_later_step_in_the_same_run_slice(self) -> None:
        target, table, first_scope = self.scoped_target(verify=True)
        run, route = target.candidate, target.route
        first = process_stop.CGROUP_ROOT / first_scope.relative_to("/")
        events = first.parent / "cgroup.events"
        _ = events.write_text("populated 1\n")
        _ = write_config_fixture(self.root / "shutdown.conf", "stop_grace_seconds=2\nkill_grace_seconds=5")
        actions = kill_action.KillActions(self.root)
        self.write_run(target, command=["cargo", "clippy"])
        self.assertEqual(actions.options(15), ({}, []))
        self.write_run(target, command=["bash", "/fixture/verify.sh", "lint", "+", "test"])

        (reference,) = kill_action.live_targets(kill_action.LiveReads())
        offered_call = kill_action.live_targets(kill_action.LiveReads())[reference]
        assert isinstance(offered_call, kill_action.KillTarget)
        initial, _ = actions.options(15)
        step_shell = table.pop(run.holder_pid).parent
        _ = table.pop(step_shell)
        (kill_action.PROC / str(step_shell) / "stat").unlink()
        (kill_action.PROC / str(run.holder_pid) / "stat").unlink()
        _ = (first / "cgroup.procs").write_text("")
        later_pid = 19
        later_start = "125"
        later_scope = first_scope.with_name("later-step.scope")
        later = first.with_name(later_scope.name)
        later.mkdir()
        _ = (later / "cgroup.procs").write_text(f"{later_pid}\n")
        write_process(kill_action.PROC, later_pid, parent=route.group, start=later_start)
        table[later_pid] = memory_admit.ProcessIdentity(route.group, later_start)
        _ = (kill_action.PROC / str(later_pid) / "cmdline").write_bytes(b"cargo\0test\0")
        _ = (kill_action.PROC / str(later_pid) / "cgroup").write_text(f"0::{later_scope}\n")
        reading = admission_client.view()
        explanation = reading.explanation
        (entry,) = explanation.running
        (saved,) = explanation.decided_from.reservations
        step = replace(entry.step, step="test", pid=later_pid, verify=VerifyCall("test", "verify lint + test", 2, 2))
        reservation: records.Reservation = {**saved, "pid": later_pid, "start_time": later_start,
                                            "admitted_at": "later"}
        inputs = replace(explanation.decided_from, running=(step,), reservations=(reservation,))
        later_reading = replace(reading, explanation=replace(explanation, decided_from=inputs,
                                running=(replace(entry, step=step),)))

        def slice_still_has_work(scope: process_stop.RunSliceIdentity, _grace: float, _kill_grace: float) -> None:
            self.assertEqual(scope, route.run_slice)
            raise process_stop.SliceStopFailed("The later step is still running")

        with (patch.object(admission_client, "view", return_value=later_reading),
              patch.object(detached_runs, "stop_builds_slice", side_effect=slice_still_has_work) as stop,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as send):
            offers, _ = actions.options(15)
            self.assertEqual(tuple(offers), (reference,))
            self.assertEqual(offers[reference]["handle"], initial[reference]["handle"])
            pending = actions.stop(reference, initial[reference]["handle"], "")
            self.assertEqual(actions.options(15), ({}, [pending]))
            self.assertEqual(self.saved_action(offered_call).result["stop"], kill_action.StopState.STOPPING)
            stop.assert_called_once_with(route.run_slice, 2, 5)
            send.assert_not_called()

            # Test the server's slice check with an ended record and a live later step.
            self.write_run(target, status="finished")
            self.assertEqual(self.resume(expect_pending=True)["stop"], kill_action.StopState.STOPPING)
            send.assert_not_called()

            _ = (later / "cgroup.procs").write_text("")
            (kill_action.PROC / str(later_pid) / "stat").unlink()
            _ = events.write_text("populated 0\n")
            result = self.resume()

        self.assertEqual((result["stop"], result["delivery"]),
                         (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT))
        send.assert_called_once()

    def launch_live_run(
        self, caller: detached_runs.Caller, *, handle_term: bool = False,
    ) -> tuple[Path, subprocess.Popen[bytes], socket.socket]:
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(TEST_HANG_GUARD_SECS)
        port = cast(tuple[str, int], listener.getsockname())[1]
        command = [sys.executable, "-c", f"""
import signal, socket, sys
with socket.create_connection(("127.0.0.1", int(sys.argv[1])), {TEST_HANG_GUARD_SECS}) as peer:
    def finish(*_):
        peer.sendall(b"t")
        sys.exit(0)
    if sys.argv[2] == "1":
        signal.signal(signal.SIGTERM, finish)
    peer.sendall(b"r")
    peer.recv(1)
""", str(port), str(int(handle_term))]
        popen = subprocess.Popen
        supervisors: list[subprocess.Popen[bytes]] = []

        def supervise(argv: list[str], log: IO[bytes]) -> subprocess.Popen[bytes]:
            source = """
import sys
from pathlib import Path
from unittest.mock import patch
from scripts.agents import detached_runs
from scripts.lib import process_stop

from scripts.message import review_hold, send

with (patch.object(process_stop, "CGROUP_ROOT", Path(sys.argv[2]).parent.parent / "cgroups"),
      patch.object(send, "STATE", Path(sys.argv[2]).parent.parent / "message"),
      patch.object(review_hold, "request_kept_delivery")):
    status = detached_runs.main(sys.argv[1:])
    sys.exit(detached_runs.FINISH_FAILED if sys.argv[1] == "finish" and status == 1 else status)
"""
            waiter = waiter_fixture.private_waiter(self.root / "waiter-tools", source)
            process = popen([str(waiter), *argv[1:]], stdin=subprocess.DEVNULL, stdout=log,
                            stderr=subprocess.STDOUT, start_new_session=True)
            supervisors.append(process)
            self.addCleanup(self.reap_fixture_supervisor, process)
            return process

        try:
            with patch.dict(os.environ, {"BUILDLOG_SCOPE": "0"}):
                path = self.launch_record(caller, command, supervise)
            try:
                connection = listener.accept()[0]
            except TimeoutError as error:
                raise AssertionError(path.with_suffix(".log").read_text()) from error
        finally:
            listener.close()
        (supervisor,) = supervisors
        _ = self.enterContext(connection)
        connection.settimeout(TEST_HANG_GUARD_SECS)
        self.assertEqual(connection.recv(1), b"r", path.with_suffix(".log").read_text())
        return path, supervisor, connection

    def reap_fixture_supervisor(self, process: subprocess.Popen[bytes]) -> None:
        try:
            _ = process.wait(TEST_HANG_GUARD_SECS)
        except subprocess.TimeoutExpired:
            process_group.stop_process_group(process)
            raise

    def test_kill_leaves_the_live_supervisor_to_finish_the_record(self) -> None:
        self.check_live_supervisor_completion(finish_during_stop=False)

    def test_kill_reads_the_result_when_the_supervisor_finishes_during_stop(self) -> None:
        self.check_live_supervisor_completion(finish_during_stop=True)

    def check_live_supervisor_completion(self, *, finish_during_stop: bool) -> None:
        path, supervisor, connection = self.launch_live_run(
            detached_runs.DirectorCaller("impl3", staff.StaffId("fixture")))
        target, events = self.live_target(path)
        actions = kill_action.KillActions(self.root)
        reference = target.candidate.reference

        def term(_directory: int, run_slice: process_stop.RunSliceIdentity) -> None:
            self.assertEqual(run_slice, target.route.run_slice)
            self.assertEqual(worker_lifecycle.read_json_object(path)["status"], "running")
            process_group.send_process_group(target.route.group, signal.SIGTERM)
            self.assertEqual(connection.recv(1), b"")
            _ = events.write_text("populated 0\n")

        request_stop = kill_action.request_stop

        def stop_and_finish(action: kill_action.SavedKillAction) -> bool:
            requested = request_stop(action)
            # The stop releases the slice lock before the supervisor finishes.
            self.assertEqual(supervisor.wait(TEST_HANG_GUARD_SECS), 0, path.with_suffix(".log").read_text())
            return requested

        with (patch.object(kill_action, "live_targets", return_value={reference: target}),
              patch.object(kill_action, "stop_route", return_value=target.route),
              patch.object(memory_admit, "process_table", return_value={}),
              patch.object(detached_runs, "stop_builds_slice", side_effect=process_stop.stop_slice),
              patch.object(process_stop, "_term_slice", side_effect=term) as stopped,
              patch.object(detached_runs, "reap_orphan") as reaped,
              patch.object(kill_action, "request_stop", new=stop_and_finish) if finish_during_stop else nullcontext(),
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as sent):
            offers, _ = actions.options(15)
            with path.with_suffix(".completion.lock").open("a") as completion:
                if not finish_during_stop:
                    # Keep the record running until Kill reads the stop result.
                    fcntl.flock(completion, fcntl.LOCK_EX)
                outcome = actions.stop(reference, offers[reference]["handle"], "")
            assert isinstance(outcome, dict)
            if finish_during_stop:
                self.assertEqual((outcome["stop"], outcome["delivery"]),
                                 (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT))
            else:
                self.assertEqual((outcome["stop"], outcome["delivery"]),
                                 (kill_action.StopState.STOPPING, kill_action.DeliveryState.PENDING))
                sent.assert_not_called()
            self.assertEqual(supervisor.wait(TEST_HANG_GUARD_SECS), 0, path.with_suffix(".log").read_text())
            record = worker_lifecycle.read_json_object(path)
            self.assertEqual((record["status"], record["exit_code"]), ("finished", 128 + signal.SIGTERM))
            self.assert_queued_result(path)
            result = self.resume(expect_recovery=not finish_during_stop)
            if finish_during_stop:
                self.assertEqual(result, outcome)
        self.assertEqual((result["stop"], result["delivery"]),
                         (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT))
        stopped.assert_called_once()
        reaped.assert_not_called()
        sent.assert_called_once()

    def test_outside_kill_lets_the_command_handle_term(self) -> None:
        path, supervisor, connection = self.launch_live_run(
            detached_runs.DirectorCaller("impl3", staff.StaffId("fixture")), handle_term=True)
        queued, events = self.live_target(path)
        route = queued.route
        run = kill_action.OutsideKillCandidate(route.group, route.started, "test.py")
        target = kill_action.OutsideKillTarget(run, route, queued.recipient, queued.starter,
                                               queued.recipient_name, queued.recipient_role)
        actions = kill_action.KillActions(self.root, lambda _: {run.reference: target})

        def term(_directory: int, run_slice: process_stop.RunSliceIdentity) -> None:
            self.assertEqual(run_slice, route.run_slice)
            with process_stop.pin_process(process_stop.ProcessLifetime(run.row_pid, run.row_start)) as descriptor:
                signal.pidfd_send_signal(descriptor, signal.SIGTERM)
            self.assertEqual(connection.recv(1), b"t")
            self.assertEqual(connection.recv(1), b"")
            _ = events.write_text("populated 0\n")

        with (patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "outside_stop_route", return_value=route),
              patch.object(detached_runs, "stop_command", wraps=detached_runs.stop_command) as stop,
              patch.object(detached_runs, "stop_builds_slice", side_effect=process_stop.stop_slice),
              patch.object(process_stop, "_term_slice", side_effect=term),
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as sent):
            offers, _ = actions.options(15)
            _ = actions.stop(run.reference, offers[run.reference]["handle"], "")
            self.assertEqual(supervisor.wait(TEST_HANG_GUARD_SECS), 0, path.with_suffix(".log").read_text())
            record = worker_lifecycle.read_json_object(path)
            self.assertEqual((record["status"], record["exit_code"]), ("finished", 0))
            result = self.resume() if not sent.called else actions.options(15)[1][0]
        self.assertEqual(result["stop"], kill_action.StopState.STOPPED)
        stop.assert_called()
        sent.assert_called_once()

    def live_target(self, path: Path) -> tuple[kill_action.KillTarget, Path]:
        raw = worker_lifecycle.read_json_object(path)
        supervisor, started = raw["pid"], raw["supervisor_started"]
        group, command_started = raw["command_group"], raw["command_started"]
        assert isinstance(supervisor, int) and isinstance(started, str)
        assert isinstance(group, int) and isinstance(command_started, str)
        self.assertEqual(process_start.process_start(supervisor), process_start.Started(started))
        self.assertIs(raw.get("completion_after_slice_cleanup"), True)
        unit = "builds-detached-fixture.slice"
        location = Path("/user.slice/builds.slice/builds-detached.slice") / unit
        folder = self.root / "cgroups" / location.relative_to("/")
        folder.mkdir(parents=True)
        identity = folder.stat()
        run_slice: process_stop.RunSliceIdentity = {"unit": unit, "device": identity.st_dev, "inode": identity.st_ino,
                                                    "path": str(location)}
        with patch.object(process_stop, "command_slice", return_value=run_slice):
            process_stop.publish_run_slice(path, process_stop.ScopeUnit(unit, "fixture.scope"))
        events = folder / "cgroup.events"
        _ = events.write_text("populated 1\n")
        _ = write_config_fixture(self.root / "shutdown.conf", "stop_grace_seconds=2\nkill_grace_seconds=5")
        route = kill_action.DetachedCommand(path, group, command_started, supervisor, started, run_slice)
        run = kill_action.KillCandidate(group, command_started, group, command_started, "session", "check", "at")
        target = kill_action.KillTarget(run, route, staff.StaffId(str(raw["staff_id"])), "impl3, worker", "impl3", "worker")
        _ = self.enterContext(patch.object(process_stop, "CGROUP_ROOT", self.root / "cgroups"))
        return target, events

    def unfinished_pass(self, row: staff.StaffRow, parent: staff.StaffRow, instance: str) -> None:
        reply = self.root / "reply.txt"
        _ = reply.write_text(f"DONE {instance}\n")
        completion = progress_history.HookCompletion(turn_end.TurnOutcome.DONE, str(reply), actions_done=True,
            pane_closed=True, recording_done=True, sender_native_id="codex:fixture")
        passed: dict[str, object] = {
            "status": "completed", "instance_id": instance, "hook_completion": asdict(completion),
        }

        def save_completion(run: Path, saved_instance: str, saved: progress_history.HookCompletion) -> None:
            self.assertEqual((run, saved_instance), (self.root, instance))
            passed["hook_completion"] = asdict(saved)

        snapshot = staff.StaffSnapshot((parent, row))
        for context in (
            patch.object(staff, "snapshot", return_value=snapshot),
            patch.object(staff, "local_snapshot", return_value=snapshot),
            patch.object(staff, "record_path", return_value=self.root / "staff.json"),
            patch.object(progress_history, "active_dispatch", return_value=progress_history.ActiveDispatch(instance, ())),
            patch.object(progress_history, "save_hook_completion", side_effect=save_completion),
            patch.object(worker_panes, "worker_pass", return_value=passed),
            patch.object(worker_panes, "worker_run", return_value=self.root),
            patch.object(worker_panes, "parent_run_index", return_value={}),
            patch.object(worker_panes, "observe_worker", return_value=worker_panes.ClosedWorker(row)),
            # The fixture pane has no herdr pane, so a close never reads the machine's live panes.
            patch.object(worker_panes, "close", return_value=worker_panes.Closed()),
            patch.object(scratch, "end", return_value=()),
            patch.object(turn_end, "_prepare_notice", return_value=turn_end.TurnDecision(turn_end.TurnOutcome.DONE,
                                                                                       lambda: None)),
            patch.object(turn_end, "_remove_completed_restart"),
        ):
            _ = self.enterContext(context)

    def test_kill_recovers_the_selected_orphan_once(self) -> None:
        parent = staff.StaffRow(staff.StaffId("director"), "unit", "director", staff.StaffRoot(),
                               current_session=staff.StaffId("director-session"))
        row = staff.StaffRow(staff.StaffId("fixture"), "worker", "impl3", staff.ReportsTo(parent.id),
                            current_session=staff.StaffId("session"))
        self.unfinished_pass(row, parent, "fixture-pass")
        peer, peer_supervisor, peer_connection = self.launch_live_run(
            detached_runs.DirectorCaller("peer", parent.id))
        path, supervisor, connection = self.launch_live_run(detached_runs.PaneCaller(str(self.root), row.name, row.id))
        target, events = self.live_target(path)
        self.assertEqual(worker_lifecycle.read_json_object(path)["pane_dispatch_id"], "fixture-pass")
        peer_connection.shutdown(socket.SHUT_WR)
        self.assertEqual(peer_supervisor.wait(TEST_HANG_GUARD_SECS), 0, peer.with_suffix(".log").read_text())
        self.assertEqual(worker_lifecycle.read_json_object(peer)["status"], "finished")

        actions = kill_action.KillActions(self.root)
        reference = target.candidate.reference
        hold_request = "1" * 32
        with (patch.object(detached_runs, "stop_builds_slice", side_effect=process_stop.SliceStopFailed("fixture slice busy")),
              patch.object(kill_action, "live_targets", return_value={reference: target}),
              patch.object(kill_action, "stop_route", return_value=target.route),
              patch.object(memory_admit, "process_table", return_value={}),
              patch.object(progress_history, "stop_dispatch", wraps=progress_history.stop_dispatch) as cancel,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as send):
            offers, _ = actions.options(15)
            pending = actions.stop(reference, offers[reference]["handle"], "")
            assert isinstance(pending, dict)
            self.assertEqual(pending["stop"], kill_action.StopState.STOPPING)

            with self.assertRaises(process_stop.SliceStopFailed):
                _ = detached_runs.stop_command(path, "fixture hold", hold_request_id=hold_request)
            # Save the command result before the supervisor can finish the record.
            self.assertEqual(detached_runs.command_record_exit(
                Namespace(record=str(path), pid=target.route.group, exit_code=137)), 0)
            supervisor.kill()
            self.assertEqual(supervisor.wait(TEST_HANG_GUARD_SECS), -signal.SIGKILL)
            detached_runs.reap_orphan(path)
            record = worker_lifecycle.read_json_object(path)
            self.assertEqual(record["status"], "running")
            self.assertEqual(record["pending_hold_stop_requests"], [hold_request])
            self.assertNotIn("finished_at", record)
            cancel.assert_not_called()
            send.assert_not_called()

            connection.shutdown(socket.SHUT_WR)
            self.assertEqual(connection.recv(1), b"")
            _ = events.write_text("populated 0\n")
            owner = detached_runs.command_temp_folder(
                path, cast(detached_runs.RunRecord, json.loads(path.read_text()))).parent
            self.assertTrue((owner / "tmp").is_dir())
            before = {file.name: file.read_bytes() for file in path.parent.iterdir()
                      if file != owner and not file.name.lstrip(".").startswith(path.stem + ".")}
            result = self.resume()
            self.assertEqual((result["stop"], result["delivery"]),
                             (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT))
            self.assertEqual(detached_runs.reap_orphans(str(self.root)), [])
            self.assertFalse(os.path.lexists(owner))
            after = {file.name: file.read_bytes() for file in path.parent.iterdir()
                     if not file.name.lstrip(".").startswith(path.stem + ".")}
            self.assertIn(peer.name, after)
            self.assertEqual(after, before)
            record = worker_lifecycle.read_json_object(path)
            self.assertEqual((record["status"], record["exit_code"]), ("finished", 137))
            self.assertEqual(record["hold_stop_requests"], [hold_request])
            self.assertNotIn("pending_hold_stop_requests", record)
            self.assertIn("finished_at", record)
            self.assert_queued_result(path)

        cancel.assert_not_called()
        send.assert_called_once()

    def test_reaper_checks_the_supervisor_start_time_for_the_saved_pid(self) -> None:
        path, supervisor, connection = self.launch_live_run(
            detached_runs.DirectorCaller("impl3", staff.StaffId("fixture")))
        target, events = self.live_target(path)
        self.save_unfinished_request(target, committed=True)
        _ = events.write_text("populated 0\n")
        original = path.read_bytes()
        route = target.route

        with (patch.object(detached_run_process, "supervises", return_value=True),
              patch.object(detached_runs, "_send_result", wraps=cast(object, getattr(detached_runs, "_send_result"))) as complete):
            detached_runs.reap_orphan(path)
            self.assertEqual(path.read_bytes(), original)
            complete.assert_not_called()
            self.write_run(target, supervisor_started=str(int(route.supervisor_start) - 1))
            self.assertEqual(process_start.process_start(supervisor.pid), process_start.Started(route.supervisor_start))
            detached_runs.reap_orphan(path)
            self.assertEqual(worker_lifecycle.read_json_object(path)["status"], "finished")
            complete.assert_called_once()
        self.assertEqual(process_start.process_start(supervisor.pid), process_start.Started(route.supervisor_start))
        supervisor.kill()
        self.assertEqual(supervisor.wait(TEST_HANG_GUARD_SECS), -signal.SIGKILL)
        connection.shutdown(socket.SHUT_WR)
        self.assertEqual(connection.recv(1), b"")

    def test_legacy_verify_rows_do_not_offer_a_step_scope(self) -> None:
        run = kill_action.KillCandidate(17, "123", 16, "122", "session", "check", "at")
        table = {17: memory_admit.ProcessIdentity(16, "123"), 16: memory_admit.ProcessIdentity(1, "122")}
        proc = self.root / "proc"
        write_process(proc, 16, start="122")
        _ = (proc / "16/environ").write_bytes(b"")
        with (patch.object(kill_action, "PROC", proc),
              patch.object(kill_action, "program", side_effect=("cargo", "verify.sh")),
              patch.object(kill_action, "live", return_value=True),
              patch.object(kill_action, "detached_command") as detached):
            self.assertIsInstance(kill_action.stop_route(run, staff.StaffId("fixture"), table), kill_action.NoStopRoute)
        detached.assert_not_called()

    def test_the_service_uses_the_recorded_session_for_each_staff_kind(self) -> None:
        reading = reservation_reading()
        route = self.detached_target().route
        kinds: tuple[staff.Kind, ...] = ("worker", "unit", "showrunner", "producer")
        for kind in kinds:
            with self.subTest(kind=kind):
                caller = staff.StaffRow(staff.StaffId("stable-id"), kind, "current name", staff.StaffRoot(),
                                        current_session=staff.StaffId("session"))
                decoy = replace(caller, id=staff.StaffId("decoy"), name="fixture",
                                current_session=staff.StaffId("other session"))
                snapshot = staff.StaffSnapshot((decoy, caller))
                with (patch.object(store, "host_name", return_value="natedev"),
                      patch.object(admission_client, "view", return_value=reading),
                      patch.object(staff, "snapshot", return_value=snapshot),
                      patch.object(memory_admit, "process_table", return_value={}),
                      patch.object(kill_action, "stop_route", return_value=route)):
                    (target,) = kill_action.live_targets(kill_action.LiveReads()).values()
                self.assertEqual(target.recipient, caller.id)
                self.assertEqual(target.starter, f"current name, a {'unit director' if kind == 'unit' else kind}")

    def test_handle_rejects_pid_reuse_and_sends_once_after_the_run_ends(self) -> None:
        target = self.detached_target(step="nextest")
        run = target.candidate
        actions = kill_action.KillActions(self.root)
        at = datetime(2026, 11, 19, 0, 41, 0, 900_000, tzinfo=timezone.utc)
        reason = 'nate killed your run "nextest" (pid 17) from the Builds page at 16:41 PST.'

        class FixtureClock(datetime):
            @classmethod
            @override
            def now(cls, tz: tzinfo | None = None) -> datetime:
                return at.astimezone(tz)

        with (patch.object(kill_action, "live_targets", return_value={run.reference: target}) as targets,
              patch.object(kill_action, "datetime", FixtureClock),
              patch.dict(os.environ, {"USER_ZONE": "America/Los_Angeles"}),
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver):
            offers, _ = actions.options(15)
            self.assertEqual(offers[run.reference]["message"], reason)
            handle = offers[run.reference]["handle"]
            reused = replace(run, holder_start="456", row_start="456")
            targets.return_value = {reused.reference: replace(target, candidate=reused)}
            self.assertIsInstance(actions.stop(run.reference, handle, ""), kill_action.NoStopRoute)
            targets.return_value = {run.reference: target}

            def complete(action: kill_action.SavedKillAction) -> bool:
                self.assertEqual((action.route, action.run), (target.route, run))
                self.assertEqual(action.message.partition("\n")[0], reason)
                deliver.assert_not_called()
                self.assertEqual(actions.options(15)[1][0]["stop"], kill_action.StopState.STOPPING)
                saved = self.saved_action(target)
                self.assertIsInstance(saved.stage, kill_action.StopRequested)
                self.assertEqual(actions.options(15, frozenset({run.reference})), ({}, [saved.result]))
                self.finish_run(target, stop_reason=reason, run_stop_committed=True, stop_notice_id=action.id)
                targets.return_value = {}
                return False

            with patch.object(kill_action, "request_stop", side_effect=complete) as stop:
                result = actions.stop(run.reference, handle, "Use the next slot.")
            stop.assert_called_once()
            deliver.assert_called_once()
            (saved,) = cast(tuple[kill_action.SavedKillAction], deliver.call_args.args)
            self.assertEqual((saved.recipient, saved.message), (target.recipient, reason + "\nUse the next slot."))
            self.assertEqual(result, {"reference": run.reference, "kill_number": 1, "step": "nextest", "pid": 17,
                                      "stop": kill_action.StopState.STOPPED, "delivery": kill_action.DeliveryState.SENT,
                                      "time": "16:41 PST", "recipient_name": "impl3", "recipient_role": "worker"})
            self.assertEqual(actions.options(15), ({}, [result]))
            self.assertIsInstance(actions.stop(run.reference, handle, "Again."), kill_action.NoStopRoute)

    def test_first_read_accepts_no_stop_for_ended_or_pruned_runs(self) -> None:
        at = datetime(2026, 11, 18, 19, 41, 0, 900_000, tzinfo=ZoneInfo("UTC"))

        class FixtureClock(datetime):
            @classmethod
            @override
            def now(cls, tz: tzinfo | None = None) -> datetime:
                return at.astimezone(tz)

        for status in ("finished", "pruned"):
            with self.subTest(status=status), tempfile.TemporaryDirectory(dir=self.root) as folder:
                with patch.object(self, "root", Path(folder)):
                    target = self.detached_target()
                    reference = target.candidate.reference
                    actions = kill_action.KillActions(self.root)
                    with (patch.object(kill_action, "datetime", FixtureClock),
                          patch.object(kill_action, "live_targets", return_value={reference: target}) as targets,
                          patch.object(detached_runs, "stop_command") as stop,
                          patch.object(kill_action, "deliver") as send):
                        offers, _ = actions.options(15)
                        targets.return_value = {}
                        handle = offers[reference]["handle"]
                        self.assertIsInstance(actions.stop(reference, handle, ""), kill_action.NoStopRoute)
                        if status == "pruned":
                            target.route.record.unlink()
                        else:
                            self.finish_run(target)
                        outcome = actions.stop(reference, handle, "")
                        self.assertNotIsInstance(outcome, kill_action.NoStopRoute)
                        self.assertEqual(actions.options(15), ({}, [outcome]))
                    saved = self.saved_action(target)
                    self.assertEqual((saved.result["stop"], saved.result["delivery"]),
                                     (kill_action.StopState.ALREADY_ENDED, kill_action.DeliveryState.PENDING))
                    self.assertIsInstance(saved.stage, kill_action.FinishedStop)
                    stop.assert_not_called()
                    send.assert_not_called()

    def test_completion_during_route_check_reports_already_ended(self) -> None:
        target = self.detached_target()
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)

        def finish(_reads: kill_action.LiveReads) -> dict[str, kill_action.KillTarget]:
            self.finish_run(target)
            return {}

        with patch.object(kill_action, "live_targets", return_value={reference: target}):
            offers, _ = actions.options(15)
        with (patch.object(kill_action, "live_targets", side_effect=finish),
              patch.object(detached_runs, "stop_command") as stop,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as send):
            outcome = actions.stop(reference, offers[reference]["handle"], "")
        saved = self.saved_action(target)
        self.assertEqual(outcome, saved.result)
        self.assertEqual((saved.result["stop"], saved.result["delivery"]),
                         (kill_action.StopState.ALREADY_ENDED, kill_action.DeliveryState.PENDING))
        stop.assert_not_called()
        send.assert_not_called()

    def test_restart_reports_already_ended_if_the_record_is_pruned_before_commit(self) -> None:
        target = self.detached_target()
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)

        class Restart(BaseException):
            pass

        with (patch.object(kill_action, "live_targets", return_value={reference: target}),
              patch.object(kill_action, "request_stop", side_effect=Restart)):
            offers, _ = actions.options(15)
            with self.assertRaises(Restart):
                _ = actions.stop(reference, offers[reference]["handle"], "Wait for release.")
        saved = self.saved_action(target)
        self.assertIsInstance(saved.stage, kill_action.StopRequested)
        self.assertEqual(saved.route, target.route)
        self.assertTrue(saved.message.endswith("\nWait for release."))
        self.finish_run(target)
        self.expire_run(target)
        with (patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(process_stop, "slice_has_ended", return_value=True)):
            self.assertEqual(detached_runs.prune_finished(target.route.record.parent), [target.route.record.stem])
        with (patch.object(detached_runs, "stop_command") as stop,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as send):
            result = self.resume()
        stop.assert_not_called()
        send.assert_not_called()
        self.assertEqual((result["stop"], result["delivery"]),
                         (kill_action.StopState.ALREADY_ENDED, kill_action.DeliveryState.PENDING))

    def test_prune_during_the_stop_lock_wait_reports_already_ended(self) -> None:
        target = self.detached_target()
        path = target.route.record
        lock_path = path.with_suffix(".scope-stop.lock")
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)
        flock = fcntl.flock
        pruned = False
        _ = write_config_fixture(self.root / "shutdown.conf", "stop_grace_seconds=2\nkill_grace_seconds=5")

        def prune_before_lock(descriptor: int | IO[str], operation: int) -> None:
            nonlocal pruned
            fd = descriptor if isinstance(descriptor, int) else descriptor.fileno()
            if (not pruned and operation == fcntl.LOCK_EX and lock_path.exists()
                    and os.path.samestat(os.fstat(fd), lock_path.stat())):
                pruned = True
                self.finish_run(target)
                self.expire_run(target)
                self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
            flock(descriptor, operation)

        with (patch.object(fcntl, "flock", side_effect=prune_before_lock),
              patch.object(kill_action, "live_targets", return_value={reference: target}),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(process_stop, "slice_has_ended", return_value=True),
              patch.object(process_stop, "stop_slice") as stop,
              patch.object(kill_action, "deliver") as send):
            offers, _ = actions.options(15)
            outcome = actions.stop(reference, offers[reference]["handle"], "")
        saved = self.saved_action(target)
        self.assertEqual(outcome, saved.result)
        self.assertIsInstance(saved.stage, kill_action.FinishedStop)
        self.assertEqual(saved.result["stop"], kill_action.StopState.ALREADY_ENDED)
        self.assertFalse(path.exists())
        stop.assert_not_called()
        send.assert_not_called()

    def test_long_restart_keeps_the_commit_until_builds_saves_the_notice(self) -> None:
        target = self.detached_target()
        path = target.route.record
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)
        _ = write_config_fixture(self.root / "shutdown.conf", "stop_grace_seconds=2\nkill_grace_seconds=5")

        class Restart(BaseException):
            pass

        with (patch.object(kill_action, "live_targets", return_value={reference: target}),
              patch.object(kill_action, "stop_route", return_value=target.route),
              patch.object(memory_admit, "process_table", return_value={}),
              patch.object(process_stop, "slice_has_ended", return_value=False),
              patch.object(detached_runs, "stop_builds_slice", side_effect=Restart) as stop):
            offers, _ = actions.options(15)
            with self.assertRaises(Restart):
                _ = actions.stop(reference, offers[reference]["handle"], "Use the next slot.")
        stop.assert_called_once()
        saved = self.saved_action(target)
        self.assertIsInstance(saved.stage, kill_action.StopRequested)
        record = cast(dict[str, object], json.loads(path.read_text()))
        self.assertEqual(record["stop_notice_id"], saved.id)
        self.finish_run(target)
        self.expire_run(target)
        finished = datetime.now(timezone.utc).replace(microsecond=0)

        def prune_before_send(action: kill_action.SavedKillAction) -> kill_action.DeliveryState:
            self.assertEqual(self.saved_action(target), action)
            self.assertIsInstance(action.stage, kill_action.SendingNotice)
            self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
            return kill_action.DeliveryState.SENT

        with (patch.object(time, "time", return_value=(finished + timedelta(days=1)).timestamp()),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(process_stop, "slice_has_ended", return_value=True),
              patch.object(detached_runs, "stop_command") as retry,
              patch.object(kill_action, "deliver", side_effect=prune_before_send) as send):
            self.assertEqual(detached_runs.prune_finished(path.parent), [])
            result = self.resume()
        self.assertFalse(path.exists())
        retry.assert_not_called()
        send.assert_called_once()
        self.assertEqual((result["stop"], result["delivery"]),
                         (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT))

    def test_recovered_notice_requires_a_durable_builds_state(self) -> None:
        target = self.detached_target()
        self.save_unfinished_request(target, committed=True)
        saved = self.saved_action(target)
        record = target.route.record
        self.finish_run(target)
        sync_folder = atomic_file.sync_folder
        failed_syncs = 0

        def fail_sending_notice_sync(folder: Path) -> None:
            nonlocal failed_syncs
            if folder == self.root / ".review-link-build-kill" and isinstance(
                    self.saved_action(target).stage, kill_action.SendingNotice):
                failed_syncs += 1
                raise OSError("fixture directory sync failed")
            sync_folder(folder)

        with (patch.object(atomic_file, "sync_folder", side_effect=fail_sending_notice_sync),
              patch.object(detached_runs, "acknowledge_stop_notice", wraps=detached_runs.acknowledge_stop_notice)
              as acknowledge,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as send,
              patch.object(threading.Thread, "start", autospec=True) as start):
            actions = kill_action.KillActions(self.root)
            actions.resume()
            for attempt in range(1, 4):
                self.assertEqual(start.call_count, attempt)
                (worker,) = cast(tuple[threading.Thread], start.call_args.args)
                worker.run()
                if attempt < 3:
                    self.assertEqual(failed_syncs, attempt)
                    self.assertEqual(worker_lifecycle.read_json_object(record)["stop_notice_id"], saved.id)
                    acknowledge.assert_not_called()
                    self.assertEqual(send.call_count, attempt - 1)
                actions.retry_pending()
            self.assertEqual(start.call_count, 3)
        self.assertIsInstance(self.saved_action(target).stage, kill_action.FinishedStop)
        acknowledge.assert_called_once_with(record, saved.id)
        send.assert_called_once()
        self.assertNotIn("stop_notice_id", worker_lifecycle.read_json_object(record))

    def test_the_running_service_retries_acknowledgment_without_sending_again(self) -> None:
        target = self.detached_target()
        reference = target.candidate.reference
        record = target.route.record
        actions = kill_action.KillActions(self.root)
        acknowledge_stop_notice = detached_runs.acknowledge_stop_notice

        def finish_run(action: kill_action.SavedKillAction) -> bool:
            self.finish_run(target, run_stop_committed=True, stop_notice_id=action.id)
            return True

        def acknowledge_notice(path: Path, notice_id: str) -> None:
            action = self.saved_action(target)
            self.assertEqual((path, notice_id), (record, action.id))
            if isinstance(action.stage, kill_action.SendingNotice):
                send.assert_not_called()
                raise PermissionError("fixture acknowledgment failed")
            self.assertIsInstance(action.stage, kill_action.FinishedStop)
            send.assert_called_once()
            acknowledge_stop_notice(path, notice_id)

        with (patch.object(kill_action, "live_targets", return_value={reference: target}),
              patch.object(kill_action, "request_stop", side_effect=finish_run),
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as send,
              patch.object(detached_runs, "acknowledge_stop_notice", side_effect=acknowledge_notice) as acknowledge,
              patch.object(threading.Thread, "start", autospec=True) as start):
            offers, _ = actions.options(15)
            result = actions.stop(reference, offers[reference]["handle"], "")
            send.assert_called_once()
            acknowledge.assert_called_once()
            saved = self.saved_action(target)
            self.assertEqual(result, saved.result)
            self.assertEqual(saved.result["delivery"], kill_action.DeliveryState.SENT)
            self.assertEqual(worker_lifecycle.read_json_object(record)["stop_notice_id"], saved.id)
            start.assert_not_called()
            actions.retry_pending()
            start.assert_called_once()
            (worker,) = cast(tuple[threading.Thread], start.call_args.args)
            worker.run()
            actions.retry_pending()
            start.assert_called_once()
        send.assert_called_once()
        self.assertEqual(acknowledge.call_count, 2)
        self.assertNotIn("stop_notice_id", worker_lifecycle.read_json_object(record))

    def test_recovery_releases_the_notice_after_confirmed_abandonment(self) -> None:
        target = self.detached_target()
        self.save_unfinished_request(target, committed=True)
        saved = self.saved_action(target)
        folder = self.root / ".review-link-build-kill"
        action_file = folder / f"{target.candidate.reference}.json"
        _ = action_file.write_text("unreadable action")
        record = target.route.record

        with patch.object(kill_action, "deliver") as send:
            kill_action.KillActions(self.root).resume()
            self.assertEqual(worker_lifecycle.read_json_object(record)["stop_notice_id"], saved.id)
            action_file.unlink()
            kill_action.KillActions(self.root).resume()
        send.assert_not_called()
        raw = worker_lifecycle.read_json_object(record)
        self.assertNotIn("stop_notice_id", raw)
        self.assertEqual(raw["status"], "running")
        self.assertIs(raw["run_stop_committed"], True)
        self.assertEqual(list(folder.glob("*.notice")), [])

    def test_builds_recognizes_a_committed_run_stop(self) -> None:
        target = self.detached_target()
        original = target.route.record.read_bytes()
        for name in ("run_stop_committed", "stop_pass_requested"):
            for status, expected in (("running", kill_action.RunningDetachedRun(True, False)),
                                     ("finished", kill_action.EndedDetachedRun(True))):
                with self.subTest(name=name, status=status):
                    _ = target.route.record.write_bytes(original)
                    self.write_run(target, status=status, stop_notice_id="notice", **{name: True})
                    self.assertEqual(kill_action.detached_run_state(target.route, target.recipient, notice_id="notice"),
                                     expected)

    def save_unfinished_request(self, target: kill_action.KillTarget, *, committed: bool = False) -> None:
        actions = kill_action.KillActions(self.root)
        reference = target.candidate.reference

        def interrupt(action: kill_action.SavedKillAction) -> bool:
            if committed:
                self.write_run(target, stop_reason=action.message.partition("\n")[0], run_stop_committed=True,
                               stop_notice_id=action.id)
            raise InterruptedError("fixture stopped before the notice")

        with (patch.object(kill_action, "live_targets", return_value={reference: target}),
              patch.object(detached_run_process, "supervises", return_value=True),
              patch.object(kill_action, "request_stop", side_effect=interrupt)):
            offers, _ = actions.options(15)
            _ = actions.stop(reference, offers[reference]["handle"], "Use the next slot.")
        self.assertIsInstance(self.saved_action(target).stage, kill_action.StopRequested)

    def test_restart_rejects_a_saved_request_when_the_locked_route_changed(self) -> None:
        target = self.detached_target()
        self.save_unfinished_request(target)
        path = target.route.record
        original = path.read_bytes()
        _ = write_config_fixture(self.root / "shutdown.conf", "stop_grace_seconds=2\nkill_grace_seconds=5")

        def changed_route(*_args: object) -> kill_action.NoStopRoute:
            with path.with_suffix(".scope-stop.lock").open("a") as lock, self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return kill_action.NoStopRoute()

        with (patch.object(memory_admit, "process_table", return_value={}),
              patch.object(kill_action, "stop_route", side_effect=changed_route) as route,
              patch.object(process_stop, "slice_has_ended", return_value=False),
              patch.object(process_stop, "stop_slice") as stop,
              patch.object(kill_action, "deliver") as send):
            result = self.resume()
        route.assert_called_once_with(target.candidate, target.recipient, {})
        stop.assert_not_called()
        send.assert_not_called()
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual((result["stop"], result["delivery"]),
                         (kill_action.StopState.UNCONFIRMED, kill_action.DeliveryState.PENDING))

    def test_restart_finishes_its_saved_commit_without_a_live_route(self) -> None:
        target = self.detached_target()
        self.save_unfinished_request(target, committed=True)
        saved = self.saved_action(target)

        def stop(path: Path, reason: str, *, check: Callable[[], bool], stop_notice_id: str) -> bool:
            self.assertEqual(path, target.route.record)
            self.assertEqual(reason, saved.message.partition("\n")[0])
            self.assertTrue(check())
            send.assert_not_called()
            self.finish_run(target, stop_reason=reason, run_stop_committed=True, stop_notice_id=stop_notice_id)
            return True

        with (patch.object(detached_runs, "stop_command", side_effect=stop) as requested,
              patch.object(kill_action, "stop_route") as route,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.QUEUED) as send):
            result = self.resume()
        requested.assert_called_once_with(target.route.record, saved.message.partition("\n")[0], check=ANY,
                                          stop_notice_id=saved.id)
        route.assert_not_called()
        send.assert_called_once_with(replace(saved, stage=kill_action.SendingNotice(),
                                             result={**saved.result, "stop": kill_action.StopState.STOPPED}))
        self.assertEqual((result["stop"], result["delivery"]),
                         (kill_action.StopState.STOPPED, kill_action.DeliveryState.QUEUED))

    def test_slice_exit_waits_for_the_finished_record_and_reports_retirement_once(self) -> None:
        target = self.detached_target(name="retired", role="producer")
        cgroups = self.root / "cgroups"
        folder = cgroups / target.route.run_slice["path"].lstrip("/")
        folder.mkdir(parents=True)
        identity = folder.stat()
        run_slice: process_stop.RunSliceIdentity = {**target.route.run_slice,
                                                    "device": identity.st_dev, "inode": identity.st_ino}
        target = replace(target, route=replace(target.route, run_slice=run_slice))
        self.write_run(target)
        events = folder / "cgroup.events"
        _ = events.write_text("populated 1\n")
        _ = write_config_fixture(self.root / "shutdown.conf", "stop_grace_seconds=2\nkill_grace_seconds=5")
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)

        def term(_directory: int, stopped: process_stop.RunSliceIdentity) -> None:
            self.assertEqual(stopped, run_slice)
            record = cast(dict[str, object], json.loads(target.route.record.read_text()))
            self.assertEqual(record.get("stop_reason"), self.saved_action(target).message)
            self.assertIs(record.get("run_stop_committed"), True)
            _ = events.write_text("populated 0\n")

        with (patch.object(kill_action, "live_targets", return_value={reference: target}),
              patch.object(process_stop, "CGROUP_ROOT", cgroups),
              patch.object(detached_runs, "stop_builds_slice", side_effect=process_stop.stop_slice),
              patch.object(process_stop, "_term_slice", side_effect=term) as send_term,
              patch.object(detached_run_process, "supervises", return_value=True),
              patch.object(memory_admit, "process_table", return_value={}),
              patch.object(kill_action, "stop_route", return_value=target.route),
              patch.object(kill_action, "deliver") as send):
            offers, _ = actions.options(15)
            _ = actions.stop(reference, offers[reference]["handle"], "")
            self.assertTrue(process_stop.slice_has_ended(run_slice))
        send_term.assert_called_once_with(ANY, run_slice)
        send.assert_not_called()
        saved = self.saved_action(target)
        self.assertEqual(saved.result["stop"], kill_action.StopState.STOPPING)
        with patch.object(process_stop, "CGROUP_ROOT", cgroups):
            self.finish_run(target)
        response = subprocess.CompletedProcess(["send.py"], 2, "", "send.py: fixture: retired producer")
        with (patch.object(detached_runs, "stop_command") as retry,
              patch.object(process_stop, "CGROUP_ROOT", cgroups),
              patch.object(send_budget, "seconds", return_value=1),
              patch.object(subprocess, "run", return_value=response) as send):
            result = self.resume()
        retry.assert_not_called()
        send.assert_called_once()
        self.assertEqual((result["stop"], result["delivery"]),
                         (kill_action.StopState.STOPPED, kill_action.DeliveryState.FAILED))

    def test_populated_slice_stays_pending_until_the_record_has_a_completion_stamp(self) -> None:
        target = self.detached_target()
        cgroups = self.root / "cgroups"
        folder = cgroups / Path(target.route.run_slice["path"]).relative_to("/")
        folder.mkdir(parents=True)
        identity = folder.stat()
        run_slice: process_stop.RunSliceIdentity = {**target.route.run_slice,
                                                    "device": identity.st_dev, "inode": identity.st_ino}
        target = replace(target, route=replace(target.route, run_slice=run_slice))
        self.write_run(target)
        events = folder / "cgroup.events"
        _ = events.write_text("populated 1\n")
        _ = write_config_fixture(self.root / "shutdown.conf", "stop_grace_seconds=2\nkill_grace_seconds=5")
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)

        with (patch.object(kill_action, "live_targets", return_value={reference: target}),
              patch.object(process_stop, "CGROUP_ROOT", cgroups),
              patch.object(detached_runs, "stop_builds_slice",
                           side_effect=process_stop.SliceStopFailed("fixture stop failed")),
              patch.object(memory_admit, "process_table", return_value={}),
              patch.object(kill_action, "stop_route", return_value=target.route),
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as send):
            offers, _ = actions.options(15)
            outcome = actions.stop(reference, offers[reference]["handle"], "")
            pending = self.saved_action(target)
            self.assertEqual(outcome, pending.result)
            self.assertIsInstance(pending.stage, kill_action.StopRequested)
            self.assertEqual((pending.result["stop"], pending.result["delivery"]),
                             (kill_action.StopState.STOPPING, kill_action.DeliveryState.PENDING))
            with (patch.object(time, "time", return_value=time.time() + 3600),
                  patch.object(threading.Thread, "start", autospec=True) as start):
                actions.retry_pending()
                start.assert_called_once()
                (worker,) = cast(tuple[threading.Thread], start.call_args.args)
                worker.run()
                self.assertEqual(actions.options(15), ({}, [pending.result]))
            self.assertFalse(process_stop.slice_has_ended(run_slice))
            send.assert_not_called()

            _ = events.write_text("populated 0\n")
            self.finish_run(target)
            result = self.resume()
            self.assertEqual((result["stop"], result["delivery"]),
                             (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT))
            send.assert_called_once()

    def test_finished_record_stays_pending_while_the_saved_slice_is_populated(self) -> None:
        target = self.detached_target()
        self.save_unfinished_request(target, committed=True)
        pending = self.saved_action(target)
        self.finish_run(target)
        actions = kill_action.KillActions(self.root)

        with (patch.object(process_stop, "slice_has_ended", side_effect=(False, True)) as empty,
              patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "request_stop") as request,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as send,
              patch.object(threading.Thread, "start", autospec=True) as start):
            actions.resume()
            start.assert_called_once()
            (first,) = cast(tuple[threading.Thread], start.call_args.args)
            first.run()

            self.assertEqual(actions.options(15), ({}, [pending.result]))
            self.assertEqual(self.saved_action(target), pending)
            send.assert_not_called()
            empty.assert_called_once_with(target.route.run_slice)

            actions.retry_pending()
            self.assertEqual(start.call_count, 2)
            (second,) = cast(tuple[threading.Thread], start.call_args.args)
            second.run()
            actions.retry_pending()
            self.assertEqual(start.call_count, 2)
            _, (result,) = actions.options(15)
            self.assertEqual(self.saved_action(target).result, result)

        request.assert_not_called()
        send.assert_called_once()
        self.assertEqual(empty.call_args_list, [((target.route.run_slice,), {})] * 2)
        self.assertEqual((result["stop"], result["delivery"]),
                         (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT))

    def test_recovery_retries_an_unconfirmed_send_with_the_same_key(self) -> None:
        target = self.detached_target()
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)
        attempts: list[tuple[list[str], str]] = []

        def stop(action: kill_action.SavedKillAction) -> bool:
            self.assertEqual(action, self.saved_action(target))
            self.finish_run(target, stop_reason=action.message.partition("\n")[0],
                            run_stop_committed=True, stop_notice_id=action.id)
            self.expire_run(target)
            return False

        def send(argv: list[str], *, input: str, **_options: object) -> subprocess.CompletedProcess[str]:
            attempts.append((argv, input))
            if len(attempts) == 1:
                return subprocess.CompletedProcess(argv, -signal.SIGTERM, "", "")
            path = target.route.record
            self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
            return subprocess.CompletedProcess(argv, 0, "KEPT: review", "")

        with (patch.object(send_budget, "seconds", return_value=1),
              patch.object(subprocess, "run", new=send),
              patch.object(kill_action, "live_targets", return_value={reference: target}),
              patch.object(kill_action, "request_stop", side_effect=stop)):
            offers, _ = actions.options(15)
            with patch.object(detached_runs, "acknowledge_stop_notice", side_effect=OSError("fixture write failed")):
                _ = actions.stop(reference, offers[reference]["handle"], "Use the next slot.")
            saved = self.saved_action(target)
            self.assertIsInstance(saved.stage, kill_action.SendingNotice)
            self.assertEqual((saved.result["stop"], saved.result["delivery"]),
                             (kill_action.StopState.STOPPED, kill_action.DeliveryState.PENDING))
            self.assertEqual(len(attempts), 1)
            with (patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
                  patch.object(process_stop, "slice_has_ended", return_value=True)):
                self.assertEqual(detached_runs.prune_finished(target.route.record.parent), [])
                result = self.resume()
        self.assertEqual((result["stop"], result["delivery"]),
                         (kill_action.StopState.STOPPED, kill_action.DeliveryState.QUEUED))
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        command, message = attempts[0]
        self.assertEqual(command[command.index("--key") + 1], f"builds-kill:{saved.id}")
        self.assertEqual(message, saved.message)
        self.assertTrue(saved.message.endswith("\nUse the next slot."))

    def press_kill(self, actions: kill_action.KillActions, reference: str) -> kill_action.KillResult:
        offers, _ = actions.options(15)
        offer = offers[reference]
        result = actions.stop(reference, offer["handle"], "", offer["kill_number"])
        assert not isinstance(result, kill_action.NoStopRoute)
        return result

    def poll_kill(self, actions: kill_action.KillActions, reference: str) -> kill_action.KillResult:
        """Do one recovery pass, as the server does while a stop is not finished."""
        actions._recover((reference,))  # pyright: ignore[reportPrivateUsage]
        return actions._read(reference).result  # pyright: ignore[reportPrivateUsage]

    def kept_target(self, *callers: staff.StaffRow, session: str = "session") -> kill_action.KeptPlaceKillTarget:
        """The Kill target of one kept place in a private queue view."""
        place = records.HeldPlace("report", "fixture", "test-all", 85, 90, 1890, "4242-99", ("natedev",), 1, "failed",
                                  move_id="a" * 32, session_id=session)
        view = replace(captured_reading(), held_places=(place,))
        with (patch.object(store, "host_name", return_value="natedev"),
              patch.object(admission_client, "view", return_value=view),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(callers))):
            target, = read_kept_targets(kill_action.LiveReads()).values()
        return target

    @contextmanager
    def kept_kill(self, target: kill_action.KeptPlaceKillTarget, *replies: admission_wire.Ok | admission_wire.Refused | BaseException,
                  ) -> Generator[tuple[kill_action.KillActions, MagicMock, MagicMock]]:
        """Offer the Kill of one kept place. The replies stand for the build queue service."""
        with (tempfile.TemporaryDirectory(dir=self.root) as folder,
              patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "live_kept_targets", return_value={target.candidate.reference: target}),
              patch.object(admission_client, "end_kept_place", side_effect=replies) as end,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver,
              redirect_stderr(StringIO())):
            yield kill_action.KillActions(Path(folder)), end, deliver

    KEPT_CALLER: ClassVar[staff.StaffRow] = staff.StaffRow(
        staff.StaffId("unit"), "unit", "report", staff.StaffRoot(), current_session=staff.StaffId("session"))

    def test_a_kept_place_kill_ends_the_place_and_tells_its_unit(self) -> None:
        target = self.kept_target(self.KEPT_CALLER)
        reference = target.candidate.reference
        for words, recorded in (("Start a new test.", "Start a new test."), ("", "Kill on the Builds page")):
            with self.subTest(words=words), self.kept_kill(target, admission_wire.Ok()) as (actions, end, deliver):
                offer = actions.options(15)[0][reference]
                self.assertEqual((offer["pid"], offer["step"], offer["recipient_name"]), (None, "report kept place: test all", "report"))
                self.assertRegex(offer["message"],
                                 r'^nate killed your kept place "test all" from the Builds page at \d\d:\d\d \S+\.$')
                result = actions.stop(reference, offer["handle"], words)
                assert not isinstance(result, kill_action.NoStopRoute)
                self.assertEqual((result["stop"], result["delivery"], result["pid"]),
                                 (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT, None))
                saved = actions._read(reference)  # pyright: ignore[reportPrivateUsage]
                end.assert_called_once_with(saved.id, "a" * 32, "nate", recorded, ANY)
                deliver.assert_called_once()
                self.assertEqual(saved.message.partition("\n")[2], words)
                # A second press of the same offer ends nothing and sends nothing.
                self.assertIsInstance(actions.stop(reference, offer["handle"], words), kill_action.NoStopRoute)
                self.assertNotIn(reference, actions.options(15)[0])
                end.assert_called_once()
                deliver.assert_called_once()

    def test_a_kept_place_that_is_gone_gives_a_plain_result(self) -> None:
        target = self.kept_target(self.KEPT_CALLER)
        reference = target.candidate.reference
        gone = admission_wire.Refused(admission_wire.KEPT_PLACE_GONE_REASON)
        with self.kept_kill(target, gone) as (actions, _end, deliver):
            offer = actions.options(15)[0][reference]
            # The place left the queue after the offer.
            with patch.object(kill_action, "live_kept_targets", return_value={}):
                result = actions.stop(reference, offer["handle"], "")
            assert not isinstance(result, kill_action.NoStopRoute)
            self.assertEqual((result["stop"], result.get("reason")), ("Kept place already gone", None))
            deliver.assert_not_called()

    def test_an_old_offer_of_a_kept_place_still_sends_the_request(self) -> None:
        target = self.kept_target(self.KEPT_CALLER)
        reference = target.candidate.reference
        gone = admission_wire.Refused(admission_wire.KEPT_PLACE_GONE_REASON)
        with self.kept_kill(target, gone) as (actions, end, deliver):
            offer = actions.options(15)[0][reference]
            with (patch.object(kill_action, "live_kept_targets", return_value={}),
                  patch.object(time, "time", return_value=time.time() + 3600)):
                self.assertNotIn(reference, actions.options(15)[0])
                self.assertIsInstance(actions.stop(reference, "0" * 64, ""), kill_action.NoStopRoute)
                end.assert_not_called()
                result = actions.stop(reference, offer["handle"], "")
                assert not isinstance(result, kill_action.NoStopRoute)
                self.assertEqual(result["stop"], "Kept place already gone")
                # The strip shows the result, although no row lists the place.
                self.assertEqual([shown["stop"] for shown in actions.options(15, frozenset())[1]], ["Kept place already gone"])
            end.assert_called_once()
            deliver.assert_not_called()

    def test_a_restart_without_an_offer_refuses_a_place_that_is_gone(self) -> None:
        target = self.kept_target(self.KEPT_CALLER)
        reference = target.candidate.reference
        with self.kept_kill(target) as (actions, end, _deliver):
            offer = actions.options(15)[0][reference]
            restarted = kill_action.KillActions(actions._folder.parent)  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(restarted.handle(target), offer["handle"])
            with patch.object(kill_action, "live_kept_targets", return_value={}):
                self.assertIsInstance(restarted.stop(reference, offer["handle"], "", stored=True), kill_action.NoStopRoute)
            end.assert_not_called()

    def test_a_lost_answer_of_the_service_is_asked_for_once_more(self) -> None:
        target = self.kept_target(self.KEPT_CALLER)
        reference = target.candidate.reference
        for lost in (TimeoutError("no answer"), admission_client.CheckerFailure("invalid")):
            # The first request ended the place. The second has the same request ID, so the service repeats its answer.
            with (self.subTest(lost=type(lost).__name__),
                  self.kept_kill(target, lost, admission_wire.Ok()) as (actions, end, deliver)):
                result = self.press_kill(actions, reference)
                self.assertEqual((result["stop"], result["delivery"]),
                                 (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT))
                first, second = end.call_args_list
                self.assertEqual(first, second)
                deliver.assert_called_once()

    def test_a_kept_place_kill_without_the_service_can_be_pressed_again(self) -> None:
        target = self.kept_target(self.KEPT_CALLER)
        reference = target.candidate.reference
        for failure in (TimeoutError("no answer"), ConnectionRefusedError("refused"), admission_client.CheckerFailure("invalid")):
            with (self.subTest(failure=type(failure).__name__),
                  self.kept_kill(target, failure, failure, admission_wire.Ok()) as (actions, end, deliver)):
                self.assert_unconfirmed(actions, self.press_kill(actions, reference), "The build queue service did not answer.")
                deliver.assert_not_called()
                self.assertEqual(self.press_kill(actions, reference)["stop"], kill_action.StopState.STOPPED)
                self.assertEqual(end.call_count, 3)
                deliver.assert_called_once()

    def test_a_server_restart_during_a_kept_place_kill_repeats_the_same_request(self) -> None:
        target = self.kept_target(self.KEPT_CALLER)
        reference = target.candidate.reference
        with self.kept_kill(target, KeyboardInterrupt(), admission_wire.Ok()) as (actions, end, deliver):
            with self.assertRaises(KeyboardInterrupt):
                _ = self.press_kill(actions, reference)
            self.assertEqual(self.poll_kill(actions, reference)["stop"], kill_action.StopState.STOPPED)
            first, second = end.call_args_list
            self.assertEqual(first, second)
            deliver.assert_called_once()

    def test_a_kept_place_names_its_unit_and_never_guesses_a_recipient(self) -> None:
        unit = replace(self.KEPT_CALLER, current_session=staff.StaffId("new-session"))
        other = replace(unit, id=staff.StaffId("other"), current_session=staff.StaffId("other-session"))
        self.assertEqual(self.kept_target(unit).recipient, "unit")
        self.assertEqual(self.kept_target(unit, session="").recipient, "unit")
        for callers in ((), (unit, other)):
            with self.subTest(callers=len(callers)):
                target = self.kept_target(*callers)
                self.assertEqual(target.recipient, "")
                with self.kept_kill(target, admission_wire.Ok()) as (actions, _end, deliver):
                    result = self.press_kill(actions, target.candidate.reference)
                    self.assertEqual((result["stop"], result["delivery"]),
                                     (kill_action.StopState.STOPPED, kill_action.DeliveryState.OFF))
                    deliver.assert_not_called()

    def test_the_kept_place_of_a_worker_run_tells_the_unit_of_the_worker(self) -> None:
        unit = replace(self.KEPT_CALLER, current_session=staff.StaffId("unit-session"))
        worker = staff.StaffRow(staff.StaffId("impl3"), "worker", "impl3", staff.ReportsTo(unit.id),
                                current_session=staff.StaffId("session"))
        target = self.kept_target(unit, worker)
        self.assertEqual((target.recipient, target.recipient_name), ("unit", "report"))
        # A worker with no unit never gets the message.
        alone = replace(worker, parent=staff.StaffRoot())
        self.assertEqual(self.kept_target(alone).recipient, "")
        self.assertEqual(self.kept_target(alone, unit).recipient, "unit")

    def test_a_kept_place_with_no_recorded_job_has_no_empty_name(self) -> None:
        place = kill_action.KeptPlaceCandidate("a" * 32, "report", "")
        self.assertEqual(place.step, "report kept place")
        self.assertRegex(kill_action.notification(place, datetime.now(timezone.utc)), r"^nate killed your kept place from the")

    def test_a_ci_row_needs_a_runner_a_github_run_and_a_start_time(self) -> None:
        local = LiveBuildRun(40, "123", CI_STARTED)
        step = replace(self.gate_step(local), pid=40, run=local, started_at=CI_STARTED, ci_runner="hana-linux-2",
                       github_run=CI_RUN)
        build = queue_view.MacBuild(213, "/fixture", CI_STARTED, "cargo build", ci_runner="hana-macos", github_run=CI_RUN)
        self.assertEqual(kill_action.ci_candidate(step, NO_JOBS), kill_action.CiRunCandidate(
            40, "", CI_RUN, "hana-linux-2", "natedev", CI_STARTED))
        self.assertEqual(kill_action.mac_ci_candidate(build, NO_JOBS), kill_action.CiRunCandidate(
            213, "", CI_RUN, "hana-macos", "mac", CI_STARTED))
        for refused in (replace(step, ci_runner=""), replace(step, started_at=0.0),
                        replace(step, pid=records.PidNotRecorded())):
            self.assertIsInstance(kill_action.ci_candidate(refused, NO_JOBS), kill_action.NoKillCandidate)
        for other in (replace(build, ci_runner=""), replace(build, started_at=0.0)):
            self.assertIsInstance(kill_action.mac_ci_candidate(other, NO_JOBS), kill_action.NoKillCandidate)

    def test_a_ci_row_without_a_recorded_run_gets_the_run_of_its_running_job(self) -> None:
        # List 1010: the pinned copy on natedev sends a runner and no run. The Mac row of the user hana-ci has neither.
        local = LiveBuildRun(40, "123", CI_STARTED)
        step = replace(self.gate_step(local), pid=40, run=local, started_at=CI_STARTED, ci_runner="hana-linux-2")
        build = queue_view.MacBuild(213, "", CI_STARTED, "cargo build", gate_label=queue_view.MacGateLabel.CI)
        mac_run = replace(CI_RUN, run_id=8)
        jobs = ci_runs.RunnerJobs(CI_STARTED + 5, (
            ci_runs.RunnerJob(CI_RUN, "hana-linux-2", "natedev", CI_STARTED - 10),
            ci_runs.RunnerJob(mac_run, "hana-macos", "mac", CI_STARTED - 10)))
        self.assertEqual(kill_action.ci_candidate(step, jobs), kill_action.CiRunCandidate(
            40, "", CI_RUN, "hana-linux-2", "natedev", CI_STARTED))
        self.assertEqual(kill_action.mac_ci_candidate(build, jobs), kill_action.CiRunCandidate(
            213, "", mac_run, "hana-macos", "mac", CI_STARTED))
        self.assertIsInstance(kill_action.ci_candidate(step, NO_JOBS), kill_action.CiRunMissing)
        self.assertIsInstance(kill_action.mac_ci_candidate(build, NO_JOBS), kill_action.CiRunMissing)
        reading = reservation_reading()
        (entry,) = reading.explanation.running
        view = replace(reading, explanation=replace(reading.explanation, running=(replace(entry, step=step),)))
        with (patch.object(store, "host_name", return_value="natedev"),
              patch.object(admission_client, "view", return_value=view),
              patch.object(ci_runs, "saved_answer", return_value=jobs),
              patch.object(ci, "gh_get", side_effect=AssertionError("the offer asked GitHub")),
              patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(time.time(), (build,)))):
            offered = read_ci_targets(kill_action.LiveReads())
        self.assertEqual({target.candidate.github_run for target in offered.values()}, {CI_RUN, mac_run})

    def test_the_rows_of_one_github_run_share_one_kill(self) -> None:
        local = LiveBuildRun(40, "123", CI_STARTED)
        step = replace(self.gate_step(local), pid=40, run=local, started_at=CI_STARTED, ci_runner="hana-linux-2",
                       github_run=CI_RUN)
        build = queue_view.MacBuild(213, "/fixture", CI_STARTED, "cargo build", ci_runner="hana-macos", github_run=CI_RUN)
        reading = reservation_reading()
        explanation = reading.explanation
        (entry,) = explanation.running
        view = replace(reading, explanation=replace(explanation, running=(
            replace(entry, step=step), replace(entry, step=replace(step, pid=41)))))
        with (patch.object(store, "host_name", return_value="natedev"),
              patch.object(admission_client, "view", return_value=view),
              patch.object(queue_view, "read_mac_builds", return_value=queue_view.MacBuildReading(time.time(), (build,)))):
            (target,) = read_ci_targets(kill_action.LiveReads()).values()
        self.assertEqual(target.recipient, "")
        actions = kill_action.KillActions(self.root)
        first = kill_action.ci_candidate(step, NO_JOBS)
        assert isinstance(first, kill_action.CiRunCandidate)
        for row in (first, replace(first, row_pid=41)):
            self.assertEqual(row.reference, target.candidate.reference)
            self.assertEqual(actions.handle(replace(target, candidate=row)), actions.handle(target))
        later = replace(first, github_run=replace(CI_RUN, attempt=3))
        self.assertNotEqual(later.reference, first.reference)
        self.assertNotEqual(actions.handle(replace(target, candidate=later)), actions.handle(target))

    def test_a_ci_row_matches_exactly_one_running_job(self) -> None:
        run = kill_action.CiRunCandidate(40, "", CI_RUN, "hana-linux-2", "natedev", CI_STARTED)
        mac = replace(run, runner="hana-macos", machine="mac")
        mac_job = github_job("hana-macos", "macOS")
        not_started: ci.GhJob = {**github_job(), "started_at": None}
        cases: tuple[tuple[str, kill_action.CiRunCandidate, list[ci.GhJob], bool], ...] = (
            ("one job", run, [github_job(), github_job("hana-linux-3")], True),
            ("start at the row start", run, [github_job(started=CI_STARTED)], True),
            ("Mac job", mac, [mac_job], True),
            ("wrong runner", run, [github_job("hana-linux-3")], False),
            ("Mac label on a natedev row", run, [github_job(label="macOS")], False),
            ("Linux label on a Mac row", mac, [github_job("hana-macos")], False),
            ("later start", run, [github_job(started=CI_STARTED + 1)], False),
            ("no start", run, [not_started], False),
            ("two matches", run, [github_job(), github_job()], False),
            ("no job", run, [], False))
        for name, row, jobs, matches in cases:
            with self.subTest(name), patch.object(ci, "running_jobs", return_value=jobs) as read:
                self.assertEqual(kill_action.ci_job_runs(row), matches)
                read.assert_called_once_with("fixture/repo", 7, 2)

    @contextmanager
    def ci_kill(self, github: FakeGitHub) -> Generator[tuple[kill_action.KillActions, str]]:
        """Offer one CI Kill with private GitHub answers. No CI Kill can send a message."""
        run = kill_action.CiRunCandidate(40, "", CI_RUN, "hana-linux-2", "natedev", CI_STARTED)
        target = kill_action.CiKillTarget(run, kill_action.GitHubCancel(), "GitHub CI on hana-linux-2")

        def limit(_key: str) -> int:
            return 120

        with (tempfile.TemporaryDirectory(dir=self.root) as folder,
              patch.object(ci, "warm", new=github.warm),
              patch.object(ci, "attempt_run", new=github.attempt_run),
              patch.object(ci, "running_jobs", new=github.running_jobs),
              patch.object(ci, "cancel_run", new=github.cancel_run),
              patch.object(conf, "read_or_repository", return_value=SimpleNamespace(number=limit)),
              patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "live_ci_targets", return_value={run.reference: target}),
              patch.object(kill_action, "deliver") as deliver,
              redirect_stderr(StringIO())):
            yield kill_action.KillActions(Path(folder)), run.reference
            deliver.assert_not_called()

    def assert_unconfirmed(self, actions: kill_action.KillActions, result: kill_action.KillResult, reason: str) -> None:
        """The row shows the reason and offers Kill again."""
        self.assertEqual((result["stop"], result.get("reason")), (kill_action.StopState.UNCONFIRMED, reason))
        self.assertEqual(actions.options(15)[0][result["reference"]]["kill_number"], 1)

    def test_a_ci_kill_cancels_once_and_waits_for_the_end_at_github(self) -> None:
        for conclusion, expected in (("cancelled", kill_action.StopState.STOPPED),
                                     ("success", kill_action.StopState.ALREADY_ENDED)):
            github = FakeGitHub()
            with self.subTest(conclusion=conclusion), self.ci_kill(github) as (actions, reference):
                self.assertEqual(self.press_kill(actions, reference)["stop"], kill_action.StopState.STOPPING)
                self.assertNotIn(reference, actions.options(15)[0])
                running = github.state
                for answer in (running, ci.GhError("no answer")):
                    github.state = answer
                    self.assertEqual(self.poll_kill(actions, reference)["stop"], kill_action.StopState.STOPPING)
                github.state = github_run("completed", conclusion)
                result = self.poll_kill(actions, reference)
                self.assertEqual((result["stop"], result["delivery"]), (expected, kill_action.DeliveryState.OFF))
                self.assertEqual(github.cancels, [("fixture/repo", 7)])

    def test_a_ci_kill_that_cannot_check_its_run_sends_no_cancel(self) -> None:
        ended, no_job, silent, cold = FakeGitHub(), FakeGitHub(), FakeGitHub(), FakeGitHub()
        ended.state = github_run("completed", "cancelled")
        no_job.jobs = []
        silent.state = ci.GhError("no answer")
        cold.signed_in = False
        with self.ci_kill(ended) as (actions, reference):
            self.assertEqual(self.press_kill(actions, reference)["stop"], kill_action.StopState.ALREADY_ENDED)
        for github, reason in ((no_job, "GitHub shows no single running job for this row."),
                               (silent, "GitHub did not answer."), (cold, "The GitHub sign-in is not ready.")):
            with self.subTest(reason=reason), self.ci_kill(github) as (actions, reference):
                self.assert_unconfirmed(actions, self.press_kill(actions, reference), reason)
        self.assertEqual([github.cancels for github in (ended, no_job, silent, cold)], [[], [], [], []])

    def test_a_ci_kill_without_a_confirmed_end_can_be_pressed_again(self) -> None:
        for answer, reason in ((github_run("in_progress"), "GitHub has not confirmed the end of the CI run."),
                               (ci.GhError("no answer"), "GitHub did not answer.")):
            github = FakeGitHub()
            with self.subTest(reason=reason), self.ci_kill(github) as (actions, reference):
                _ = self.press_kill(actions, reference)
                github.state = answer
                with patch.object(time, "time", return_value=time.time() + 121):
                    result = self.poll_kill(actions, reference)
                self.assert_unconfirmed(actions, result, reason)
                self.assertEqual(len(github.cancels), 1)
        github = FakeGitHub()
        github.cancel_error = ci.GhError("refused")
        with self.subTest("the cancel fails"), self.ci_kill(github) as (actions, reference):
            self.assert_unconfirmed(actions, self.press_kill(actions, reference), "GitHub did not answer.")

    def test_a_server_restart_during_the_ci_cancel_sends_no_second_cancel(self) -> None:
        github = FakeGitHub()
        github.cancel_error = InterruptedError("the server stopped")
        with self.ci_kill(github) as (actions, reference):
            _ = self.press_kill(actions, reference)
            saved = actions._read(reference)  # pyright: ignore[reportPrivateUsage]
            self.assertIsInstance(saved.stage, kill_action.ProcessStopPending)
            result = self.poll_kill(actions, reference)
            self.assert_unconfirmed(actions, result, "The cancel request was interrupted. The CI run still runs.")
            self.assertEqual(len(github.cancels), 1)

    def merge_fixture(self) -> tuple[kill_action.MergeTestCandidate, Path, Path]:
        """Use the verified run slice of scoped_target as the slice of one live merge run.

        Return the merge run, its detached record and the event file of its slice.
        """
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        target, _, member_scope = self.scoped_target(kind="unit")
        events = process_stop.CGROUP_ROOT / member_scope.parent.relative_to("/") / "cgroup.events"
        _ = events.write_text("populated 1\n")
        run = kill_action.MergeTestCandidate(target.route.group, target.route.started, "c-1")
        land: land_runs.LandRecord = {"pid": run.row_pid, "start": run.row_start, "commits": ["a" * 40], "claim_id": "c-1"}
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root),
                                                                                  "GATE_STATE_DIR": str(self.root)})))
        _ = self.enterContext(patch.object(land_runs, "running_land_records", return_value=(land,)))
        _ = self.enterContext(patch.object(kill_action, "live_targets", return_value={}))
        _ = self.enterContext(patch.object(kill_action, "live_merge_targets", new=read_merge_targets))
        return run, target.route.record, events

    def test_a_merge_test_kill_needs_a_live_run_with_a_record_and_a_staff_row(self) -> None:
        run, record, _ = self.merge_fixture()
        with patch.object(kill_action, "merge_can_stop", return_value=True):
            (target,) = read_merge_targets(kill_action.LiveReads()).values()
            self.assertEqual((target.candidate, target.route.record), (run, record))
            self.assertEqual((target.recipient, target.starter), ("fixture", "impl3, a unit director"))
            cases: tuple[tuple[object, str, object], ...] = (
                (kill_action, "merge_can_stop", False),
                (kill_action, "detached_record", kill_action.NoDetachedRecord()),
                (staff, "snapshot", staff.StaffSnapshot(())),
                (land_runs, "running_land_records", ()))
            for owner, name, value in cases:
                with self.subTest(name), patch.object(owner, name, return_value=value):
                    self.assertEqual(read_merge_targets(kill_action.LiveReads()), {})
            raw = worker_lifecycle.read_json_object(record)
            del raw["command_slice"]
            _ = record.write_text(json.dumps(raw))
            self.assertEqual(read_merge_targets(kill_action.LiveReads()), {})

    def test_the_owner_of_the_merge_line_gets_the_message_of_a_merge_test_kill(self) -> None:
        run, _, _ = self.merge_fixture()
        owner = staff.StaffRow(staff.StaffId("line"), "showrunner", "linus", staff.StaffRoot(),
                              current_session=staff.StaffId("line"))
        unit = staff.StaffRow(staff.StaffId("merge"), "unit", "merger", staff.ReportsTo(owner.id),
                             current_session=staff.StaffId("merge"))
        members = staff.StaffSnapshot((*staff.snapshot().rows, owner, unit))
        for found, expected in ((unit, ("line", "linus", "showrunner")), (None, ("fixture", "impl3", "unit director")),
                                (ValueError("no merge unit"), ("fixture", "impl3", "unit director"))):
            with (self.subTest(found=found), patch.object(kill_action, "merge_can_stop", return_value=True),
                  patch.object(staff, "snapshot", return_value=members),
                  patch.object(land_runs, "merge_unit", side_effect=[found])):
                (target,) = read_merge_targets(kill_action.LiveReads()).values()
                self.assertEqual((target.recipient, target.recipient_name, target.recipient_role), expected)
                self.assertEqual(target.starter, "impl3, a unit director")
        self.assertTrue(kill_action.notification(run, datetime(2026, 12, 24, 6, 10, tzinfo=timezone.utc)).endswith(
            'from the Builds page at 06:10 UTC. The merge stays stopped. To run it again: land_queue.py resume-group c-1'))

    def test_a_merge_test_kill_stops_the_whole_run_and_sends_one_message(self) -> None:
        run, record, events = self.merge_fixture()

        def end_slice(*_arguments: object) -> None:
            self.assertTrue(land_queue.killed("c-1"), "The hold comes before the stop")
            _ = events.write_text("populated 0\n")

        with (patch.object(kill_action, "merge_can_stop", return_value=True),
              patch.object(process_stop, "stop_slice", side_effect=end_slice) as stop_slice,
              patch.object(detached_runs, "stop_command", wraps=detached_runs.stop_command) as stop,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver):
            result = self.press_kill(kill_action.KillActions(self.root), run.reference)
        self.assertEqual((result["stop"], result["delivery"], result["recipient_name"]),
                         (kill_action.StopState.STOPPED, kill_action.DeliveryState.SENT, "impl3"))
        reason = str(worker_lifecycle.read_json_object(record)["stop_reason"])
        stop.assert_called_once_with(record, reason, check=ANY)
        self.assertTrue(reason.startswith(kill_action.merge_stop_words(run)))
        self.assertFalse(reason.startswith(detached_runs.BUILDS_STOP_REASON_PREFIX))
        stop_slice.assert_called_once()
        deliver.assert_called_once()
        self.assertTrue(land_queue.killed("c-1"))

    def test_a_merge_test_kill_names_each_end_that_it_cannot_confirm(self) -> None:
        for case in ("ended", "pushes", "survives", "controller"):
            with self.subTest(case=case):
                run, _, events = self.merge_fixture()
                actions = kill_action.KillActions(self.root)
                # The offer and the press both check the push. The locked stop then checks it again.
                can_stop = [True, True, False] if case == "pushes" else [True] * 6
                survives = [case == "survives"]

                def stop_slice(run_slice: process_stop.RunSliceIdentity, _grace: float, _kill_grace: float,
                               case: str = case, events: Path = events, survives: list[bool] = survives) -> None:
                    if survives[0]:
                        raise process_stop.SliceStopFailed("fixture slice busy")
                    _ = events.write_text("populated 0\n")
                    if case == "controller":
                        controller = self.root / "claude-gate-controllers" / run_slice["unit"] / "fixture.controller"
                        controller.parent.mkdir(parents=True)
                        _ = controller.write_text(json.dumps({"unit": "cloud-gate-" + "a" * 32, "timeout": 10,
                                                              "folder": str(self.root)}))
                        _ = controller.with_suffix(".unconfirmed").write_text("fixture cleanup unconfirmed\n")

                if case == "ended":
                    _ = events.write_text("populated 0\n")
                with (patch.object(kill_action, "merge_can_stop", side_effect=can_stop),
                      patch.object(process_stop, "stop_slice", side_effect=stop_slice) as stop,
                      patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver,
                      redirect_stderr(StringIO())):
                    result = self.press_kill(actions, run.reference)
                    deliver.assert_not_called()
                    if case == "ended":
                        self.assertEqual(result["stop"], kill_action.StopState.ALREADY_ENDED)
                        stop.assert_not_called()
                    elif case == "pushes":
                        self.assertEqual((result["stop"], result.get("reason")), (
                            kill_action.StopState.UNCONFIRMED, "The merge is already on its way to main."))
                        stop.assert_not_called()
                        self.assertFalse(land_queue.killed("c-1"), "A merge that continues has no hold")
                    elif case == "controller":
                        self.assertEqual((result["stop"], result.get("reason")), (
                            kill_action.StopState.UNCONFIRMED, "The end of a test part is not confirmed."))
                    else:
                        self.assert_unconfirmed(actions, result, "A process of the merge test still runs.")
                        survives[0] = False
                        self.assertEqual(self.press_kill(actions, run.reference)["stop"], kill_action.StopState.STOPPED)
                        deliver.assert_called_once()

    def test_a_server_restart_finishes_the_committed_merge_test_stop(self) -> None:
        run, record, events = self.merge_fixture()

        def end_slice(*_arguments: object) -> None:
            _ = events.write_text("populated 0\n")

        with (patch.object(kill_action, "merge_can_stop", return_value=True),
              patch.object(process_stop, "stop_slice", side_effect=ServerStopped),
              self.assertRaises(ServerStopped)):
            _ = self.press_kill(kill_action.KillActions(self.root), run.reference)
        reason = worker_lifecycle.read_json_object(record)["stop_reason"]
        # The stop already ended the merge process, so only the saved stop can authorize the rest.
        with (patch.object(land_runs, "running_land_records", return_value=()),
              patch.object(process_stop, "stop_slice", side_effect=end_slice) as stop,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver):
            result = self.poll_kill(kill_action.KillActions(self.root), run.reference)
        self.assertEqual(result["stop"], kill_action.StopState.STOPPED)
        self.assertEqual(worker_lifecycle.read_json_object(record)["stop_reason"], reason)
        stop.assert_called_once()
        deliver.assert_called_once()

    def test_a_step_below_a_copies_command_stops_through_its_copies_run(self) -> None:
        run = kill_action.KillCandidate(42, "102", 42, "102", "session", "build", "1")
        caller = staff.StaffRow(staff.StaffId("unit"), "unit", "report", staff.StaffRoot(),
                                current_session=staff.StaffId("session"))
        members = staff.StaffSnapshot((caller,))
        table = {39: memory_admit.ProcessIdentity(1, "99"), 40: memory_admit.ProcessIdentity(39, "100"),
                 41: memory_admit.ProcessIdentity(40, "101"), 42: memory_admit.ProcessIdentity(41, "102")}
        copies, shell = ["python3", "/fixture/copies.py", "run", "--", "bash"], ["bash", "-c", "cargo build"]
        commands = {39: ["zsh"], 40: copies, 41: shell, 42: ["cargo", "build"]}

        def arguments(process: Path, _start: str) -> list[str]:
            return commands[int(process.name)]

        with (patch.object(kill_action, "live", return_value=True),
              patch.object(kill_action, "live_process_arguments", side_effect=arguments),
              patch.object(kill_action, "detached_watcher", return_value=False),
              patch.object(kill_action, "resolved_target", return_value=kill_action.NoStopRoute())):
            expected = kill_action.GateKillTarget(
                kill_action.GateRunCandidate(40, "100", "session", "build"),
                kill_action.GateChild(40, "100", "copies.py"), staff.StaffId("unit"), "report, a unit director",
                "report", "unit director")
            with self.subTest("shell command"):
                self.assertEqual(kill_action.copies_command_target(run, members, table), expected)
                self.assertEqual(kill_action.queued_target(run, members, table), expected)
            refused = (("gate.py", 41, ["python3", "/fixture/gate.py"]),
                       ("validate_ci.sh", 41, ["bash", "/fixture/validate_ci.sh"]),
                       ("ci_cargo_front.py", 41, ["python3", "/fixture/ci_cargo_front.py"]),
                       ("another subcommand", 40, ["python3", "/fixture/copies.py", "list"]),
                       ("a gate above copies.py", 39, ["python3", "/fixture/gate.py"]))
            for name, pid, command in refused:
                with self.subTest(name), patch.dict(commands, {pid: command}):
                    self.assertIsInstance(kill_action.copies_command_target(run, members, table), kill_action.NoStopRoute)
            for rows in ((), (caller, replace(caller, id=staff.StaffId("other")))):
                with self.subTest(staff_rows=len(rows)):
                    self.assertIsInstance(kill_action.copies_command_target(run, staff.StaffSnapshot(rows), table),
                                          kill_action.NoStopRoute)
            with self.subTest("the Verify route is first"), patch.dict(commands, {41: ["bash", "/fixture/verify.sh", "test"]}):
                target = kill_action.queued_target(run, members, table)
                assert isinstance(target, kill_action.GateKillTarget)
                self.assertEqual(target.route, kill_action.GateChild(41, "101", "verify.sh"))

    def test_a_copies_command_kill_terms_copies_once_and_is_stopped_when_it_ends(self) -> None:
        script = self.root / "copies.py"
        _ = script.write_text(HOLDING_COPIES)
        copies = self.ready_fixture([sys.executable, str(script), "run", "--", "bash", "-c", HOLDING_VERIFY])
        processes = memory_admit.process_table(kill_action.PROC)
        # Only the fixture tree: the test's own ancestors can be a gate run.
        table = {pid: processes[pid] for pid in memory_admit.process_tree({copies.pid: processes[copies.pid].start},
                                                                            processes)}
        (shell,) = (pid for pid, process in table.items() if process.parent == copies.pid)
        (holder,) = (pid for pid, process in table.items() if process.parent == shell)
        start = table[holder].start
        run = kill_action.KillCandidate(holder, start, holder, start, "session", "build", "1")
        members = staff.StaffSnapshot((staff.StaffRow(staff.StaffId("unit"), "unit", "report", staff.StaffRoot(),
                                                      current_session=staff.StaffId("session")),))
        target = kill_action.copies_command_target(run, members, table)
        assert isinstance(target, kill_action.GateKillTarget)
        self.assertEqual((target.route.pid, target.route.program), (copies.pid, "copies.py"))
        reference = target.candidate.reference
        actions = kill_action.KillActions(self.root)
        with (patch.object(kill_action, "live_targets", return_value={reference: target}),
              patch.object(signal, "pidfd_send_signal", wraps=signal.pidfd_send_signal) as sent,
              patch.object(kill_action, "deliver", return_value=kill_action.DeliveryState.SENT) as deliver):
            self.assertEqual(self.press_kill(actions, reference)["stop"], kill_action.StopState.STOPPING)
            self.assertEqual(copies.wait(TEST_HANG_GUARD_SECS), 143)
            self.assertEqual(self.poll_kill(actions, reference)["stop"], kill_action.StopState.STOPPED)
            sent.assert_called_once_with(ANY, signal.SIGTERM)
            deliver.assert_called_once()

    def test_only_a_merge_test_and_a_ci_run_warn_that_kill_stops_more_than_the_row(self) -> None:
        merge = kill_action.MergeTestCandidate(17, "123", "c-1")
        run_slice: process_stop.RunSliceIdentity = {"unit": "fixture.slice", "device": 1, "inode": 2, "path": "/fixture.slice"}
        github = kill_action.CiRunCandidate(40, "", CI_RUN, "hana-linux-2", "natedev", CI_STARTED)
        gate = kill_action.GateRunCandidate(41, "100", "session", "test all")
        unit = staff.StaffId("unit")
        with (patch.object(kill_action, "live_targets", return_value={}),
              patch.object(kill_action, "live_merge_targets", return_value={merge.reference: kill_action.MergeTestKillTarget(
                  merge, kill_action.MergeTestRun(self.root / "run.json", run_slice), unit, "report", "report", "unit")}),
              patch.object(kill_action, "live_ci_targets", return_value={github.reference: kill_action.CiKillTarget(
                  github, kill_action.GitHubCancel(), "GitHub CI")}),
              patch.object(kill_action, "live_gate_targets", return_value={gate.reference: kill_action.GateKillTarget(
                  gate, kill_action.GateChild(42, "101"), unit, "report", "report", "unit")})):
            offers, _ = kill_action.KillActions(self.root).options(15)
        self.assertEqual({reference: offer.get("warning") for reference, offer in offers.items()}, {
            merge.reference: "This stops the whole merge test.", github.reference: "This cancels the whole CI run.",
            gate.reference: None})

    def test_a_kill_saved_before_the_shared_kills_still_loads(self) -> None:
        outside = kill_action.OutsideKillCandidate(214, "300", "unittest")
        gate = kill_action.GateRunCandidate(40, "123", "session", "test all")
        cases: tuple[tuple[kill_action.OutsideKillCandidate | kill_action.GateRunCandidate, dict[str, object],
                           dict[str, object], dict[str, object], object, object], ...] = (
            (outside, {"kind": "OutsideKillCandidate", "row_pid": 214, "row_start": "300", "step": "unittest"},
             {"kind": "ProcessStopAccepted", "request": "TERM", "deadline": 100.0}, {"kind": "RowProcess", "machine": "natedev"},
             kill_action.ProcessStopAccepted("TERM", 100.0), kill_action.RowProcess("natedev")),
            (gate, {"kind": "GateRunCandidate", "row_pid": 40, "row_start": "123", "session": "session", "step": "test all"},
             {"kind": "GateStopSent"}, {"kind": "GateChild", "pid": 41, "start": "101"},
             kill_action.GateStopSent(), kill_action.GateChild(41, "101")))
        actions = kill_action.KillActions(self.root)
        for run, saved_run, stage, route, expected_stage, expected_route in cases:
            with self.subTest(run=type(run).__name__):
                saved: dict[str, object] = {
                    "kind": "SavedKillAction", "id": "a" * 32, "run": saved_run, "recipient": "", "message": "fixture",
                    "stage": stage, "route": route, "remote_claims": [],
                    "result": {"reference": run.reference, "step": run.step, "pid": run.row_pid, "stop": "Stopping",
                               "delivery": "", "time": "07:40 EST", "recipient_name": "", "recipient_role": ""}}
                _ = (self.root / ".review-link-build-kill" / f"{run.reference}.json").write_text(json.dumps(saved))
                action = actions._read(run.reference)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual((action.run, action.stage, action.route), (run, expected_stage, expected_route))


if __name__ == "__main__":
    _ = unittest.main()
