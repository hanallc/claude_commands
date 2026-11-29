"""Merge gate suites contracts."""

from __future__ import annotations

import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import errno
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import select
import signal
import socket
import shutil
import subprocess
import sys
import tempfile
from typing import cast, final
from unittest import mock
from scripts.build_queue import admission_records
from scripts.lib import build_folders, process_start
from scripts.lib.process_start import Zombie
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.process_group import send_process_group
from scripts.production import merge_gate
from scripts.production.gate_modules import GateRefused
from scripts.direct.wait_for_test_state import wait_until
from scripts.production.merge_gate_test_support import gate_suites
from scripts.production.merge_gate_suites_test_support import GateSuitesFixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


@final
class GateProcessStateTests(unittest.TestCase):
    def test_recovery_keeps_canaries_and_saved_gate_folders(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="gate-recovery-test-")).resolve()
        self.addCleanup(shutil.rmtree, root)
        home = root / "home"
        directory = root / "recovery"
        directory.mkdir()
        recovery = merge_gate.GateRecovery(directory / "dead.json", str(root), 424242, "fixture")
        for location in (home, home / "rust", home / "worktrees", home / ".claude", root / "gate"):
            folder = location / "merge-gate-fixture"
            folder.mkdir(parents=True)
            _ = (folder / "keep").write_text("fixture data")
            recovery.folders.append(str(folder))
        recovery.save()
        with (mock.patch.object(merge_gate, "process_start", return_value=Zombie("dead")),
              mock.patch.object(admission_records, "read_memory_config",
                                return_value=mock.Mock(program_stop_seconds=0)),
              redirect_stderr(io.StringIO()) as error):
            merge_gate.recover_gate_directory(directory)
            merge_gate.recover_gate_directory(directory)
        self.assertEqual(error.getvalue().splitlines(), [
            f"kept for a manual removal list: {folder} (merge_gate, the gate owner ended)"
            for folder in recovery.folders
        ])
        for folder in recovery.folders:
            self.assertEqual((Path(folder) / "keep").read_text(), "fixture data")
        saved = cast(dict[str, object], json.loads(recovery.path.read_text()))
        self.assertEqual(saved["folders"], recovery.folders)
        self.assertIs(saved["finished"], True)

    def test_process_exit_counts_as_stopped_at_stat_read_or_pidfd_event(self) -> None:
        fixture = GateSuitesFixture()
        live_stat = b"1 (fixture) S " + b"0 " * 18 + b"123"
        for initial_state in (FileNotFoundError(), ProcessLookupError(), live_stat):
            status_read = mock.Mock(side_effect=[initial_state, live_stat])
            opened = mock.Mock(return_value=47)
            closed = mock.Mock()
            kernel = mock.Mock(pidfd_open=opened, close=closed)
            readiness = mock.Mock(poll=mock.Mock(return_value=[(47, select.POLLIN)]))
            with self.subTest(initial_state=initial_state), \
                    mock.patch.object(Path, "read_bytes", side_effect=status_read), \
                    mock.patch.object(process_start, "os", kernel), \
                    mock.patch.object(process_start, "sys", SimpleNamespace(platform="linux")), \
                    mock.patch.object(select, "poll", return_value=readiness):
                fixture.assert_process_stopped(1234)
                status_read.assert_called_once_with()
                self.assertEqual(opened.call_count, int(isinstance(initial_state, bytes)))
                if isinstance(initial_state, bytes):
                    closed.assert_called_once_with(47)
                else:
                    closed.assert_not_called()


@final
class MergeGateSignalsTests(GateSuitesFixture):
    def abandoned_gate(self, recovery: merge_gate.GateRecovery) -> Path:
        folder = self.root / "gate" / "merge-gate-abandoned"
        folder.mkdir(parents=True, exist_ok=True)
        self.write(folder / "module-output", "unfinished")
        recovery.folders.append(str(folder))
        return folder

    def test_recovery_kills_a_term_ignoring_member_after_its_leader_ends(self) -> None:
        self.supply_jobserver(b"Q")
        source = """import subprocess, sys
child = subprocess.Popen([sys.executable, '-c',
    'import os, signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(os.getpid(), flush=True); signal.pause()'],
    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
print(child.stdout.readline(), end='', flush=True)
sys.stdin.read(1)
"""
        leader = subprocess.Popen([sys.executable, "-c", source], env=self.environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True)
        member = 0
        try:
            output = leader.stdout
            assert output is not None
            member = int(cast(str, output.readline()))
            recovery = merge_gate.GateRecovery(self.state / "dead-gate.json", str(self.checkout),
                                               leader.pid, "ended-owner")
            recovery.add_group(leader.pid)
            stdout, stderr = leader.communicate(input="x", timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(leader.returncode, 0, stdout + stderr)
            folder = self.abandoned_gate(recovery)
            _ = self.git(self.checkout, "merge", "--no-edit", self.checkpoint)
            recovery.rollback = self.base
            recovery.rollback_head = self.git(self.checkout, "rev-parse", "HEAD")
            recovery.rollback_source = self.checkpoint
            descriptor = os.open(self.environment["BUILDLOG_JOBSERVER_FIFO"], os.O_RDWR | os.O_NONBLOCK)
            try:
                with mock.patch.dict(os.environ, self.environment, clear=True):
                    recovery.tokens.append(recovery.token(descriptor, os.read(descriptor, 1)))
                    recovery.save()
                    recovery.recover()
            finally:
                os.close(descriptor)
            self.assert_process_stopped(member)
            self.assertEqual(self.jobserver_tokens(), b"Q")
            self.assertTrue(folder.is_dir())
            self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
            self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
            self.assertTrue(recovery.path.is_file())
        finally:
            if leader.poll() is None:
                leader.kill()
            _ = leader.communicate(timeout=TEST_HANG_GUARD_SECS)
            if member:
                try:
                    send_process_group(leader.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        for live_holder in (False, True):
            with self.subTest(live_holder=live_holder), mock.patch.dict(os.environ, self.environment, clear=True):
                with ExitStack() as holder:
                    if live_holder:
                        _ = holder.enter_context(merge_gate.gate_recovery(self.checkout))
                    directory = merge_gate.gate_run_directory(self.checkout)
                    directory.mkdir(parents=True, exist_ok=True)
                    recovery = merge_gate.GateRecovery(directory / "dead-owner.json", str(self.checkout),
                                                       leader.pid, "ended-owner")
                    folder = self.abandoned_gate(recovery)
                    _ = self.git(self.checkout, "merge", "--no-edit", self.checkpoint)
                    merged = self.git(self.checkout, "rev-parse", "HEAD")
                    recovery.rollback = self.base
                    recovery.rollback_head = merged
                    recovery.rollback_source = self.checkpoint
                    descriptor = os.open(self.environment["BUILDLOG_JOBSERVER_FIFO"], os.O_RDWR | os.O_NONBLOCK)
                    try:
                        recovery.tokens.append(recovery.token(descriptor, os.read(descriptor, 1)))
                        recovery.save()
                    finally:
                        os.close(descriptor)
                    if live_holder:
                        output = io.StringIO()
                        with redirect_stdout(output):
                            recovery.recover()
                        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), merged)
                        record = cast(dict[str, object], json.loads(recovery.path.read_text()))
                        self.assertEqual(record["rollback"], self.base)
                        self.assertEqual(record["groups"], {})
                        self.assertEqual(record["tokens"], [])
                        self.assertEqual(record["folders"], [str(folder)])
                        self.assertEqual(len(output.getvalue().splitlines()), 1)
                        self.assertIn("rollback waits for the live gate", output.getvalue())
                    else:
                        with merge_gate.gate_recovery(self.unit):
                            self.assertEqual(self.jobserver_tokens(), b"Q")
                    self.assertEqual(self.jobserver_tokens(), b"Q")
                    self.assertTrue(folder.is_dir())
                with merge_gate.gate_recovery(self.checkout):
                    self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
                    self.assertTrue(recovery.path.is_file())
                self.assertEqual(list(directory.glob("*.json")), [recovery.path])

    def test_recovery_drops_a_non_fifo_token_without_writing(self) -> None:
        pool = self.root / "token-pool"
        self.write(pool, "original pool")
        recovery = merge_gate.GateRecovery(self.state / "dead-gate.json", str(self.checkout),
                                           0, "ended-owner")
        environment = {**self.environment, "BUILDLOG_JOBSERVER_FIFO": str(pool)}
        with mock.patch.dict(os.environ, environment, clear=True):
            path = self.abandoned_gate(recovery)
            with pool.open("rb") as stream:
                recovery.tokens.append(recovery.token(stream.fileno(), b"Q"))
            recovery.save()
            recovery.recover()
            self.assertEqual(recovery.tokens, [])
            self.assertTrue(recovery.path.is_file())
            self.assertTrue(path.is_dir())
            self.assertEqual(pool.read_text(), "original pool")

    def test_module_timeout_removes_fixture_and_nested_gate_folders(self) -> None:
        parent = self.root / "nested-temporary"
        parent.mkdir()
        self.environment["TMPDIR"] = str(parent)
        host = socket.gethostname().partition(".")[0]
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.gate.{host}={parent}\n")
        record = self.state / "nested-folders.json"
        module = self.checkout / "scripts" / "hooks" / "test_first.py"
        program = f'''import json
from pathlib import Path
import signal
import sys
from contextlib import contextmanager

with open(Path({str(Path(merge_gate.__file__).parents[2])!r}) / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {{"__file__": package_root.name}})
from scripts.lib import build_folders
from scripts.production import merge_gate
from scripts.production.merge_gate_test_support import MergeGateFixture

MergeGateFixture.setUpClass()
allocate = build_folders.temporary_build_folder

@contextmanager
def hold_nested_gate(request):
    with allocate(request) as folder:
        Path({str(record)!r}).write_text(json.dumps([
            str(MergeGateFixture.fixture_root.parent), str(folder)]))
        signal.pause()
        yield folder

build_folders.temporary_build_folder = hold_nested_gate
merge_gate.run_suites(Path.cwd(), full=True)
'''
        helper = self.bin / "nested-gate.py"
        self.write(helper, program)
        shim = self.bin.parent / "scripts/lib/py"
        self.write(module, "import os\n" + f"os.execv({str(shim)!r}, [{str(shim)!r}, {str(helper)!r}])\n")
        preamble = f'''import time
from scripts.production.merge_gate_test_support import wait_for_file
start = merge_gate.start_gate_job
def start_nested_module(*arguments, **options):
    job = start(*arguments, **options)
    try:
        wait_for_file(Path({str(record)!r}))
    except BaseException as error:
        error.add_note(job.log.read_text(errors="replace"))
        try:
            merge_gate.kill_job_group(job)
        finally:
            job.output.close()
        raise
    job.started = time.monotonic()
    return job
merge_gate.start_gate_job = start_nested_module
'''
        result = self.run_gate("--tests-only", "--module-time-limit-s", "10", own_process=True, preamble=preamble)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("killed: still running after 10 s, the module time limit", result.stdout)
        paths = cast(list[str], json.loads(record.read_text()))
        self.assertEqual(len(paths), 2)
        outer, nested = (Path(value).resolve() for value in paths)
        self.assertTrue(outer.is_relative_to(parent), str(outer))
        self.assertTrue(nested.is_relative_to(parent), str(nested))
        self.assertFalse(nested.exists())
        self.assertEqual(list(parent.iterdir()), [])

    def test_cancellation_sends_term_to_all_jobs_before_reaping(self) -> None:
        for failure in ("none", "watcher", "TERM", "KILL", "waitid", "observation-live", "ECHILD", "zombie-only",
                        "zombie-descendant", "TERM-exit", "config"):
            with self.subTest(failure=failure):
                with merge_gate.private_gate_recovery(self.checkout, self.state) as recovery:
                    self.check_cancellation_of_two_jobs(failure, recovery)
                if failure == "ECHILD":
                    self.assertTrue(recovery.path.is_file())

    def cancellation_jobs(self, failure: str, member_file: Path) -> list[merge_gate.RunningGateJob]:
        jobs: list[merge_gate.RunningGateJob] = []
        for name in ("first", "second"):
            ready = self.state / f"{failure}-{name}.ready"
            exits_before_cleanup = name == "first" and failure in ("waitid", "ECHILD", "zombie-only", "zombie-descendant")
            ending = "raise SystemExit(7)" if exits_before_cleanup else "signal.pause()"
            source = "import signal; from pathlib import Path\n"
            if name == "first" and failure in ("KILL", "ECHILD", "zombie-descendant"):
                member = ("import os, signal; from pathlib import Path; "
                          "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM}); "
                          f"Path({str(member_file)!r}).write_text(str(os.getpid())); signal.pause()")
                source += ("import subprocess, sys, time\n"
                           f"subprocess.Popen([sys.executable, '-c', {member!r}], start_new_session={failure == 'ECHILD'})\n"
                           f"while not Path({str(member_file)!r}).exists(): time.sleep(0.01)\n")
            source += f"Path({str(ready)!r}).touch(); {ending}\n"
            job = merge_gate.start_gate_job(
                "hooks", Path(f"test_{name}.py"), [sys.executable, "-c", source],
                self.checkout, self.environment, self.state / f"{failure}-{name}.log")
            self.addCleanup(job.output.close)
            self.addCleanup(merge_gate.kill_job_group, job)
            jobs.append(job)
            wait_until(ready.exists, self.state)
            if exits_before_cleanup:
                self.assertTrue(process_start.wait_for_process_exit({job.process.pid}, TEST_HANG_GUARD_SECS))
        return jobs

    def check_cancellation_of_two_jobs(self, failure: str, recovery: merge_gate.GateRecovery) -> None:
        member_file = self.state / f"{failure}-member.pid"
        jobs = self.cancellation_jobs(failure, member_file)
        first, second = jobs
        if failure == "ECHILD":
            pid, status, usage = os.wait4(first.process.pid, 0)
            self.assertEqual(pid, first.process.pid)
            self.assertEqual(os.waitstatus_to_exitcode(status), 7)
            self.assertGreater(usage.ru_utime + usage.ru_stime, 0.0)
            self.addCleanup(setattr, first.process, "returncode", 7)
        all_pids = [first.process.pid, second.process.pid]
        signaled_pids = [second.process.pid] if failure in ("waitid", "observation-live", "ECHILD") else all_pids
        sent: list[int] = []
        killed: list[int] = []
        closed: list[int] = []
        observation_failures: list[int] = []
        reap = merge_gate.reap_gate_job
        kill = merge_gate.kill_job_group
        waitid = os.waitid

        def record_close(job: merge_gate.RunningGateJob) -> None:
            if isinstance(job.mac_watcher, merge_gate.MacGateWatcher):
                self.assertIsNone(job.process.returncode)
                flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
                if failure == "ECHILD" and job is first:
                    with self.assertRaises(ChildProcessError):
                        _ = waitid(os.P_PID, job.process.pid, flags)
                elif failure != "observation-live" or job is not first:
                    observed = waitid(os.P_PID, job.process.pid, flags)
                    assert observed is not None
                    self.assertEqual(observed.si_pid, job.process.pid)
                else:
                    observed = waitid(os.P_PID, job.process.pid, flags)
                    self.assertTrue(observed is None or observed.si_pid == 0)
            closed.append(job.process.pid)

        for job in jobs:
            _ = job.owner_pipe.callback(record_close, job)

        def send_record(pid: int, number: int) -> None:
            if number == signal.SIGTERM:
                sent.append(pid)
            if number == signal.SIGKILL:
                killed.append(pid)
            if pid == first.process.pid and ((failure == "TERM" and number == signal.SIGTERM) or
                                            (failure == "KILL" and number == signal.SIGKILL)):
                if failure == "KILL":
                    member = int(member_file.read_text())
                    self.assertEqual(os.getpgid(member), pid)
                    self.assertIsInstance(process_start.host_process_start(member), process_start.Started)
                raise PermissionError(errno.EPERM, "group signal refused")
            if failure == "TERM-exit" and pid == first.process.pid and number == signal.SIGTERM:
                os.kill(pid, signal.SIGTERM)
                self.assertTrue(process_start.wait_for_process_exit({pid}, TEST_HANG_GUARD_SECS))
            send_process_group(pid, number)
            if failure == "TERM" and pid == first.process.pid and number == signal.SIGKILL:
                exited = waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
                assert exited is not None
                self.assertEqual(exited.si_pid, pid)

        def fail_observation(id_type: int, pid: int, options: int) -> os.waitid_result | None:
            if failure in ("waitid", "observation-live") and pid == first.process.pid:
                observation_failures.append(pid)
                if failure == "observation-live":
                    raise PermissionError(errno.EPERM, "exit observation was denied")
                raise ChildProcessError(errno.ECHILD, "exit observation failed")
            return waitid(id_type, pid, options)

        def reap_after_all_terms(job: merge_gate.RunningGateJob, *, block: bool = False) -> None:
            self.assertEqual(sent, signaled_pids)
            if isinstance(job.mac_watcher, merge_gate.MacGateWatcher):
                self.assertEqual(job.mac_watcher.process.returncode, 0)
            reap(job, block=block)

        def check_watcher(job: merge_gate.RunningGateJob) -> None:
            kill(job)
            if failure == "watcher" and job is first:
                raise GateRefused("the first watcher refused cleanup")

        with (ExitStack() as cleanup,
              mock.patch("scripts.production.merge_gate.process_group.send_process_group", side_effect=send_record),
              mock.patch.object(os, "waitid", new=fail_observation),
              mock.patch.object(merge_gate, "reap_gate_job", side_effect=reap_after_all_terms),
              mock.patch.object(merge_gate, "kill_job_group", side_effect=check_watcher)):
            if failure == "config":
                config = SimpleNamespace(read_memory_config=mock.Mock(side_effect=OSError("cleanup cannot read configuration")))
                _ = cleanup.enter_context(mock.patch.object(merge_gate, "admission_records", new=config))
            if failure == "watcher":
                with self.assertRaisesRegex(GateRefused, "the first watcher refused cleanup"):
                    merge_gate.stop_gate_jobs(jobs)
            elif failure in ("TERM", "KILL"):
                with self.assertRaisesRegex(PermissionError, "group signal refused"):
                    merge_gate.stop_gate_jobs(jobs)
            elif failure == "observation-live":
                with self.assertRaisesRegex(PermissionError, "exit observation was denied"):
                    merge_gate.stop_gate_jobs(jobs)
            elif failure in ("waitid", "ECHILD"):
                with self.assertRaises(ChildProcessError) as observed_error:
                    merge_gate.stop_gate_jobs(jobs)
                self.assertEqual(observed_error.exception.errno, errno.ECHILD)
                if failure == "waitid":
                    self.assertIn("exit observation failed", str(observed_error.exception))
            else:
                merge_gate.stop_gate_jobs(jobs)

        self.assertEqual(sent, signaled_pids)
        self.assertEqual(killed, sent)
        self.assertEqual(closed, all_pids)
        self.assertEqual(observation_failures, [first.process.pid] if failure in ("waitid", "observation-live") else [])
        expected_first = {"waitid": 7, "ECHILD": None, "zombie-only": 7, "zombie-descendant": 7,
                          "TERM": -signal.SIGKILL, "observation-live": -signal.SIGKILL}.get(failure, -signal.SIGTERM)
        self.assertEqual(first.process.returncode, expected_first)
        self.assertEqual(second.process.returncode, -signal.SIGTERM)
        for job in jobs:
            if failure != "ECHILD" or job is not first:
                self.assertGreater(job.cpu_seconds, 0.0)
            with self.assertRaises(ChildProcessError):
                _ = os.waitpid(job.process.pid, os.WNOHANG)
        if member_file.exists():
            self.assertTrue(process_start.wait_for_process_exit({int(member_file.read_text())}, 5))
        if failure == "ECHILD":
            self.assertIn(first.process.pid, recovery.groups)
            self.assertNotIn(second.process.pid, recovery.groups)

    def test_gate_removes_its_folder_on_normal_exit(self) -> None:
        parent = self.root / "gate-temporary"
        parent.mkdir()
        with mock.patch.dict(os.environ, self.environment, clear=True):
            with merge_gate.private_gate_recovery(self.checkout, parent) as recovery:
                with merge_gate.gate_temporary(recovery, "merge-gate", parent) as folder:
                    self.assertTrue(folder.is_dir())
                    self.assertEqual(recovery.folders, [str(folder)])
                    self.assertEqual(build_folders.build_folder_state(folder), "held")
                self.assertFalse(folder.exists())
                saved = cast(dict[str, object], json.loads(recovery.path.read_text()))
                self.assertEqual(saved["folders"], [])
        self.assertEqual(list(parent.iterdir()), [])

    def test_gate_keeps_its_folder_and_record_when_removal_refuses(self) -> None:
        parent = self.root / "kept-gate"
        parent.mkdir()
        with mock.patch.dict(os.environ, self.environment, clear=True):
            for scope in ("shared", "private"):
                with self.subTest(scope=scope):
                    recovery_scope = (merge_gate.gate_recovery(self.checkout) if scope == "shared"
                                      else merge_gate.private_gate_recovery(self.checkout, parent))
                    with (recovery_scope as recovery,
                          mock.patch.object(build_folders, "remove_build_folder", return_value=False) as remove,
                          redirect_stderr(io.StringIO()) as report):
                        with merge_gate.gate_temporary(recovery, "merge-gate", parent) as folder:
                            self.assertTrue(folder.is_dir())
                    remove.assert_called_once()
                    self.assertTrue(folder.is_dir())
                    saved = cast(dict[str, object], json.loads(recovery.path.read_text()))
                    self.assertEqual(saved["folders"], [str(folder)])
                    self.assertIs(saved["finished"], True)
                    self.assertEqual(report.getvalue().splitlines(), [
                        f"kept for a manual removal list: {folder} (merge_gate, the gate could not remove its folder)"
                    ])

    def test_gate_keeps_the_recovery_entry_when_a_lease_file_stays(self) -> None:
        parent = self.root / "gate-with-lease-file"
        parent.mkdir()
        unlink = os.unlink

        with mock.patch.dict(os.environ, self.environment, clear=True):
            for suffix in (".lease.json", ".lock"):
                with (self.subTest(suffix=suffix),
                      redirect_stderr(io.StringIO()) as report,
                      merge_gate.private_gate_recovery(self.checkout, parent) as recovery,
                      ExitStack() as gate):
                    folder = gate.enter_context(merge_gate.gate_temporary(recovery, "merge-gate", parent))
                    blocked = folder.with_name(folder.name + suffix)
                    self.assertTrue(blocked.is_file())

                    def refuse_lease_file(path: str | bytes | Path, *, dir_fd: int | None = None) -> None:
                        if dir_fd is not None and path == blocked.name:
                            raise PermissionError("fixture refuses the lease file")
                        unlink(path, dir_fd=dir_fd)

                    with (self.assertRaisesRegex(PermissionError, "fixture refuses the lease file"),
                          mock.patch.object(os, "unlink", side_effect=refuse_lease_file)):
                        gate.close()
                    self.assertFalse(folder.exists())
                    self.assertTrue(blocked.is_file())
                    self.assertEqual(recovery.folders, [str(folder)])
                saved = cast(dict[str, object], json.loads(recovery.path.read_text()))
                self.assertEqual(saved["folders"], [str(folder)])
                self.assertIs(saved["finished"], True)
                [notice] = report.getvalue().splitlines()
                self.assertTrue(notice.startswith("kept for a manual removal list: "))
                self.assertIn(str(blocked), notice)

    def test_failed_gate_removes_its_folder(self) -> None:
        parent = self.root / "gate-temporary"
        parent.mkdir()
        self.environment["TMPDIR"] = str(parent)
        host = socket.gethostname().partition(".")[0]
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.gate.{host}={parent}\n")
        self.write(self.state / "red-hooks", "red")

        result = self.run_gate(own_process=True)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(list(parent.iterdir()), [], result.stdout + result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assert_not_pushed()

    def test_stop_after_launch_reaps_child_before_returning_capacity(self) -> None:
        self.supply_jobserver(b"Q")
        self.write(self.state / "hold-module", "hold")
        launched = self.state / "launched-job"
        preamble = f"""start = merge_gate.start_gate_job
def stop_after_start(*arguments, **options):
    job = start(*arguments, **options)
    if arguments[0] == "hooks":
        from scripts.direct.wait_for_test_state import wait_until
        wait_until((Path(os.environ["MERGE_GATE_TEST_STATE"]) / "module-held").exists,
                   Path(os.environ["MERGE_GATE_TEST_STATE"]), timeout={TEST_HANG_GUARD_SECS})
        Path({str(launched)!r}).write_text(str(job.process.pid))
        os.kill(os.getpid(), signal.SIGTERM)
    return job
merge_gate.start_gate_job = stop_after_start
"""
        result = self.run_gate("--tests-only", own_process=True, preamble=preamble)
        self.assertEqual(result.returncode, -signal.SIGTERM, result.stdout + result.stderr)
        self.assertEqual(len(launched.read_text().splitlines()), 1)
        (self.state / "hold-module").unlink()
        recovered = self.run_gate("--tests-only", "--full", own_process=True)
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        self.assert_process_stopped(int(launched.read_text()))
        self.assertEqual(self.jobserver_tokens(), b"Q")
        self.assert_gate_released()

    @gate_suites("hooks", "lib")
    def test_stop_with_pending_modules_returns_owned_slot_and_reservation(self) -> None:
        self.supply_jobserver(b"S")
        self.write(self.state / "hold-module", "hold")
        process = subprocess.Popen(
            [*self.gate_command(), "--tests-only", "--repo", str(self.checkout)],
            env=self.environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        try:
            wait_until(lambda: (self.state / "module-held").exists() or process.poll() is not None,
                       self.state, timeout=TEST_HANG_GUARD_SECS, processes=(process,))
            self.assertTrue((self.state / "module-held").exists())
            self.assertEqual(self.jobserver_tokens(), b"")
            self.assertEqual(len(self.admission.server.reservations), 1)
            process.send_signal(signal.SIGTERM)
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, -signal.SIGTERM, output + errors)
            (self.state / "hold-module").unlink()
            recovered = self.run_gate("--tests-only", "--full", own_process=True)
            self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
            self.assertEqual(self.jobserver_tokens(), b"S")
            self.assert_gate_released()
            self.assert_process_stopped(int((self.state / "module-held").read_text()))
        finally:
            if process.poll() is None:
                process.kill()
            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            held = self.state / "module-held"
            if held.exists():
                try:
                    send_process_group(int(held.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_finished_module_leaves_no_running_child(self) -> None:
        cases = ["grouped", "detached"]
        cases.extend(("new-group",) if sys.platform == "darwin" else ())
        for placement in cases:
            with self.subTest(placement=placement):
                self.write(self.state / "leak-child", "leak")
                (self.state / "detached-child").unlink(missing_ok=True)
                (self.state / "child-in-new-group").unlink(missing_ok=True)
                if placement == "detached":
                    self.write(self.state / "detached-child", "detached")
                if placement == "new-group":
                    self.write(self.state / "child-in-new-group", "new-group")
                (self.state / "child-pid").unlink(missing_ok=True)
                result = self.run_gate("--tests-only", "--full")
                child = int((self.state / "child-pid").read_text())
                try:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assert_process_stopped(child)
                finally:
                    try:
                        os.kill(child, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_termination_signals_roll_back_and_clean_module_groups(self) -> None:
        active_runs = self.state / "runner/active-runs"
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(sig=sig):
                child = 0
                previous_records = set(active_runs.glob("*/*.json"))
                (self.state / "module-held").unlink(missing_ok=True)
                self.write(self.state / "hold-module", "hold")
                self.write(self.state / "leak-child", "leak")
                self.write(self.state / "detached-child", "detached")
                # Each signal gets its own pool, so a failed subtest leaves no token for the next.
                pool = self.root / f"jobserver-{sig.name}"
                os.mkfifo(pool)
                self.addCleanup(os.close, os.open(pool, os.O_RDWR | os.O_NONBLOCK))
                self.environment["BUILDLOG_JOBSERVER_FIFO"] = str(pool)
                self.supply_jobserver(b"Q")
                parent = self.root / f"interrupted-{sig.name}"
                parent.mkdir()
                self.environment["TMPDIR"] = str(parent)
                # The supported whole-machine path has no queue-owned handlers.
                preamble = """signal.signal(signal.SIGINT, signal.SIG_DFL)
def whole_gate(repo, module_time_limit_s, **options):
    with merge_gate.shared_cpu_pool() as pool:
        pool.try_acquire()
        return merge_gate.run_suites(repo, module_time_limit_s=module_time_limit_s, machine=merge_gate.WholeMachine())
merge_gate.run_gate_suites = whole_gate
"""
                process = subprocess.Popen(
                    [*self.gate_command(preamble=preamble), "--repo", str(self.checkout), "--merge-branch", "integration",
                     "--unit-branch", "unit-phase", "--checkpoint", self.checkpoint, "--previous-checkpoint", self.base,
                     "--unit", "fixture", "--phase", "repair",
                     "--production", "quiet"], env=self.environment, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    wait_until(lambda: (self.state / "module-held").exists() or process.poll() is not None,
                               self.state, timeout=TEST_HANG_GUARD_SECS, processes=(process,))
                    if not (self.state / "module-held").exists():
                        self.fail("fixture module never became ready")
                    child = int((self.state / "module-held").read_text())
                    leftover = int((self.state / "child-pid").read_text())
                    self.assertEqual((os.getpgid(leftover), os.getsid(leftover)), (leftover, leftover))
                    self.assertEqual(self.jobserver_tokens(), b"")
                    process.send_signal(sig)
                    output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(process.returncode, -sig, output + errors)
                    self.assert_process_stopped(child)
                    self.assert_process_stopped(leftover)
                    records = set(active_runs.glob("*/*.json"))
                    self.assertLessEqual(previous_records, records)
                    records = records - previous_records
                    self.assertEqual(len(records), 1)
                    record_path, = records
                    record = cast(dict[str, object], json.loads(record_path.read_text()))
                    self.assertEqual(record["pid"], process.pid)
                    self.assertEqual(record["rollback"], self.base)
                    folders = [Path(folder) for folder in cast(list[str], record["folders"])]
                    self.assertTrue(folders)
                    self.assertTrue(all(folder.is_dir() for folder in folders))
                    (self.state / "hold-module").unlink()
                    (self.state / "leak-child").unlink()
                    if sig == signal.SIGTERM:
                        merged = self.git(self.checkout, "rev-parse", "HEAD")
                        self.write(self.checkout / "later.txt", "an unrelated later commit")
                        later = self.commit(self.checkout, "Add an unrelated later commit")
                        refused = self.run_gate("--tests-only", "--full", own_process=True)
                        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                        self.assertIn("differs from the recorded merge", refused.stderr)
                        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), later)
                        self.assertTrue(record_path.is_file())
                        _ = self.git(self.checkout, "reset", "--hard", merged)
                    recovered = self.run_gate("--tests-only", "--full", own_process=True)
                    self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
                    self.assertIn("merge undone", recovered.stdout)
                    self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
                    self.assert_process_stopped(child)
                    self.assert_process_stopped(leftover)
                    self.assertTrue(all(folder.is_dir() for folder in folders))
                    saved = cast(dict[str, object], json.loads(record_path.read_text()))
                    self.assertEqual(saved["folders"], record["folders"])
                    self.assertIs(saved["finished"], True)
                    self.assertEqual(self.jobserver_tokens(), b"Q")
                    self.assert_not_pushed()
                finally:
                    if process.poll() is None:
                        process.kill()
                    _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    if child:
                        try:
                            send_process_group(child, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    _ = self.git(self.checkout, "reset", "--keep", self.base)

    def test_signal_during_merge_aborts_pending_merge_and_its_hook(self) -> None:
        ready = self.state / "merge-hook-ready"
        hook = self.checkout / ".git" / "hooks" / "prepare-commit-msg"
        # The pid is published by rename, so the test never reads a created but
        # still empty file.
        self.write(hook, f"#!{sys.executable}\nimport os, signal\nfrom pathlib import Path\n"
                   + f"Path({str(ready) + '.tmp'!r}).write_text(str(os.getpid()))\n"
                   + f"os.replace({str(ready) + '.tmp'!r}, {str(ready)!r})\nsignal.pause()\n")
        hook.chmod(0o755)
        process = subprocess.Popen(
            [*self.gate_command(), "--repo", str(self.checkout), "--merge-branch", "integration",
             "--unit-branch", "unit-phase", "--checkpoint", self.checkpoint, "--previous-checkpoint", self.base,
             "--unit", "fixture", "--phase", "repair",
             "--production", "quiet"],
            env=self.environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        hook_pid = 0
        try:
            wait_until(lambda: ready.exists() or process.poll() is not None,
                       self.state, timeout=TEST_HANG_GUARD_SECS, processes=(process,))
            if not ready.exists():
                self.fail("merge hook did not become ready")
            hook_pid = int(ready.read_text())
            process.send_signal(signal.SIGTERM)
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, -signal.SIGTERM, output + errors)
            hook.unlink()
            recovered = self.run_gate("--tests-only", "--full", own_process=True)
            self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
            self.assertIn("merge undone", recovered.stdout)
            self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
            self.assertFalse((self.checkout / ".git" / "MERGE_HEAD").exists())
            self.assert_process_stopped(hook_pid)
            self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
            self.assert_not_pushed()
        finally:
            if process.poll() is None:
                process.kill()
            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            if hook_pid:
                try:
                    os.kill(hook_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


if __name__ == "__main__":
    _ = unittest.main()
