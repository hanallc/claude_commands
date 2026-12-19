"""Test the gate suite runner."""

from __future__ import annotations

from scripts.lib.process_supervisor import launch as launch_process

import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import tempfile
from textwrap import dedent
from typing import cast, final, override
from unittest import mock
from scripts.build_queue import admission_records
from scripts.copies import copies
from scripts.lib import build_folders, cancellation
from scripts.lib.process_start import Gone, Started, Unreadable, Zombie
from scripts.lib.python_startup.sitecustomize import GATE_PARENT_SOURCE_FD
from scripts.lib.process_group import fixture_process_lifeline, send_process_group
from scripts.production import gate, gate_suites_test_support
from scripts.production.gate_modules import GateRefused
from scripts.direct.wait_for_test_state import wait_until
from scripts.production.gate_test_support import SUITE_MODULE, gate_suites, write_nightly_child_program
from scripts.production.gate_suites_test_support import GateSuitesFixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


@final
class GateProcessStateTests(unittest.TestCase):
    def test_gate_jobs_only_name_descriptors_passed_to_them(self) -> None:
        request = build_folders.UniqueBuildFolder("gate-job-fds-", build_folders.InheritedTemporaryParent())
        with ExitStack() as stack:
            root = stack.enter_context(build_folders.temporary_build_folder(request))
            lease = stack.enter_context(Path(os.devnull).open("rb"))
            second_lease = stack.enter_context(Path(os.devnull).open("rb"))
            omitted = stack.enter_context(Path(os.devnull).open("rb"))
            source = stack.enter_context(Path(gate.__file__).open("rb"))
            leases = (lease.fileno(), second_lease.fileno())
            token = copies.COMMAND_LOCKS.set(leases)
            _ = stack.callback(copies.COMMAND_LOCKS.reset, token)
            _ = stack.enter_context(mock.patch.object(gate, "_gate_program_source", return_value=source))
            _ = stack.enter_context(mock.patch.object(gate, "python_shim", return_value=Path(sys.executable)))
            _ = stack.enter_context(mock.patch.object(cancellation, "defer_cleanup_signals", side_effect=ExitStack))
            environment = {
                "BUILDLOG_CALLER": "gate",
                build_folders.NUMBERED_COPY_LOCK_ENV: str(lease.fileno()),
                "BUILD_FOLDER_LOCK_FD": str(omitted.fileno()),
                "EXAMPLE_LOCK_FD": str(omitted.fileno()),
                "EXAMPLE_LEASE_FDS": f"{second_lease.fileno()},{omitted.fileno()},{lease.fileno()}",
                "LISTEN_FDS": str(lease.fileno()),
                "COPIES_COMMAND_LEASE_FDS": f"{lease.fileno()},{omitted.fileno()}",
                "COPIES_MIRROR_LEASE_FDS": str(omitted.fileno()),
                "COPIES_STEP_SOURCE_LOCK_FD": str(source.fileno()),
                "STAFF_ROW_FD_fixture": str(omitted.fileno()),
                GATE_PARENT_SOURCE_FD: str(omitted.fileno()),
            }

            for kind in (gate.GateJobKind.TEST_MODULE, gate.GateJobKind.TYPE_CHECK):
                with self.subTest(kind=kind), mock.patch.object(subprocess, "Popen") as launch:
                    job = gate.start_gate_job("hooks", root / "test_fixture.py", [], root, environment,
                                              root / "output.log", kind=kind)
                    job.output.close()
                    expected = {
                        "BUILDLOG_CALLER": "gate", "GATE_PARENT_PID": str(os.getpid()),
                        build_folders.NUMBERED_COPY_LOCK_ENV: str(lease.fileno()),
                        "COPIES_COMMAND_LEASE_FDS": str(lease.fileno()),
                        "EXAMPLE_LEASE_FDS": f"{second_lease.fileno()},{lease.fileno()}",
                    }
                    passed = leases
                    if kind is gate.GateJobKind.TEST_MODULE and sys.platform == "linux":
                        passed += (source.fileno(),)
                        expected[GATE_PARENT_SOURCE_FD] = str(source.fileno())
                    launch.assert_called_once()
                    self.assertEqual(cast(tuple[int, ...], launch.call_args.kwargs["pass_fds"]), passed)
                    self.assertEqual(cast(dict[str, str], launch.call_args.kwargs["env"]), expected)

    def test_recovery_keeps_canaries_and_saved_gate_folders(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="gate-recovery-test-")).resolve()
        self.addCleanup(shutil.rmtree, root)
        home = root / "home"
        directory = root / "recovery"
        directory.mkdir()
        recovery = gate.GateRecovery(directory / "dead.json", str(root), 424242, "fixture")
        for location in (home, home / "rust", home / "worktrees", home / ".claude", root / "gate"):
            folder = location / "merge-gate-fixture"
            folder.mkdir(parents=True)
            _ = (folder / "keep").write_text("fixture data")
            recovery.folders.append(str(folder))
        recovery.save()
        with (mock.patch.object(gate, "process_start", return_value=Zombie("dead")),
              mock.patch.object(admission_records, "read_memory_config",
                                return_value=mock.Mock(program_stop_seconds=0)),
              redirect_stderr(io.StringIO()) as error):
            gate.recover_gate_directory(directory, own_directory=directory)
            gate.recover_gate_directory(directory, own_directory=directory)
        self.assertEqual(error.getvalue().splitlines(), [
            f"kept for a manual removal list: {folder} (gate, the gate owner ended)"
            for folder in recovery.folders
        ])
        for folder in recovery.folders:
            self.assertEqual((Path(folder) / "keep").read_text(), "fixture data")
        saved = cast(dict[str, object], json.loads(recovery.path.read_text()))
        self.assertEqual(saved["folders"], recovery.folders)
        self.assertIs(saved["finished"], True)

    def test_recovery_reports_foreign_refusals_and_recovers_later_records(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="gate-recovery-test-")))
        checkout, other = root / "checkout", root / "other"
        _ = self.enterContext(mock.patch.object(gate, "gate_state_dir", return_value=root / "state"))
        directory = gate.gate_run_directory(other)
        directory.mkdir(parents=True)
        unreadable_owner = gate.GateRecovery(directory / "a-owner.json", str(other), 5000001, "fixture")
        unreadable_group = gate.GateRecovery(directory / "b-group.json", str(other), 5000002, "fixture",
                                             groups={5000003: "fixture"})
        recoverable = gate.GateRecovery(directory / "c-dead.json", str(other), 5000004, "fixture")
        for recovery in (unreadable_owner, unreadable_group, recoverable):
            recovery.save()
        identities = {
            unreadable_owner.pid: Unreadable("owner status\ncannot be read"),
            unreadable_group.pid: Gone(),
            5000003: Unreadable("group status cannot be read"),
            recoverable.pid: Gone(),
            os.getpid(): Started("caller"),
        }
        with (mock.patch.object(gate, "process_start", side_effect=identities.__getitem__) as read_start,
              mock.patch.object(admission_records, "read_memory_config",
                                return_value=mock.Mock(program_stop_seconds=0)),
              redirect_stderr(io.StringIO()) as report):
            gate.recover_gate_runs(checkout)
            with gate.gate_recovery(checkout) as current:
                self.assertTrue(current.path.is_file())
        self.assertEqual(read_start.call_args_list.count(mock.call(unreadable_owner.pid)), 2)
        self.assertEqual(report.getvalue().splitlines(), [
            f"Gate recovery kept {str(unreadable_owner.path)!r}: cannot recover gate 5000001: owner status cannot be read",
            f"Gate recovery kept {str(unreadable_group.path)!r}: cannot recover gate group 5000003: group status cannot be read",
        ])
        self.assertTrue(unreadable_owner.path.is_file())
        self.assertTrue(unreadable_group.path.is_file())
        self.assertFalse(recoverable.path.exists())

    def test_recovery_refuses_the_callers_checkout(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="gate-recovery-test-")))
        checkout = root / "checkout"
        _ = self.enterContext(mock.patch.object(gate, "gate_state_dir", return_value=root / "state"))
        directory = gate.gate_run_directory(checkout)
        directory.mkdir(parents=True)
        recovery = gate.GateRecovery(directory / "unreadable.json", str(checkout), 5000001, "fixture")
        recovery.save()
        with (mock.patch.object(gate, "process_start", return_value=Unreadable("owner status cannot be read")),
              self.assertRaisesRegex(GateRefused, "cannot recover gate 5000001: owner status cannot be read"),
              gate.gate_recovery(checkout)):
            self.fail("the gate started with an unreadable owner in its checkout")
        self.assertEqual(list(directory.iterdir()), [recovery.path])

    def test_process_exit_counts_as_stopped_at_stat_read_or_pidfd_event(self) -> None:
        fixture = GateSuitesFixture()
        for initial_state in (FileNotFoundError(), ProcessLookupError(), "1 (fixture) S"):
            status_read = mock.Mock(side_effect=[initial_state, "1 (fixture) S"])
            status = mock.Mock(read_text=status_read)
            opened = mock.Mock(return_value=47)
            closed = mock.Mock()
            kernel = mock.Mock(pidfd_open=opened, close=closed)
            readiness = mock.Mock(select=mock.Mock(return_value=([47], [], [])))
            with self.subTest(initial_state=initial_state), \
                    mock.patch.object(gate_suites_test_support, "Path", return_value=status), \
                    mock.patch.object(gate_suites_test_support, "os", kernel), \
                    mock.patch.object(gate_suites_test_support, "select", readiness):
                fixture.assert_process_stopped(1234)
                status_read.assert_called_once_with()
                self.assertEqual(opened.call_count, int(isinstance(initial_state, str)))
                if isinstance(initial_state, str):
                    closed.assert_called_once_with(47)
                else:
                    closed.assert_not_called()


@final
class MergeGateSignalsTests(GateSuitesFixture):
    @override
    def write(self, path: Path, content: str) -> None:
        super().write(path, content)
        if content == SUITE_MODULE:
            source = path.read_text(encoding="utf-8")
            child = 'subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"],'
            hold = 'signal.alarm(TEST_HANG_GUARD_SECS)\n            signal.pause()'
            self.assertIn(child, source)
            self.assertIn(hold, source)
            source = source.replace(child, '''subprocess.Popen([sys.executable, "-c",
                "import os, signal; control = os.environ.get('GATE_FIXTURE_LIFELINE'); "
                "open(control, 'rb').read(1) if control else signal.pause()"],''')
            source = source.replace(hold, '''signal.alarm(TEST_HANG_GUARD_SECS)
            if control := os.environ.get("GATE_FIXTURE_LIFELINE"):
                with open(control, "rb") as release:
                    release.read(1)
            else:
                signal.pause()''')
            super().write(path, source)

    def process_lifeline(self, name: str) -> Path:
        path = self.state / name
        self.environment["GATE_FIXTURE_LIFELINE"] = str(path)
        return path

    def abandoned_gate(self, recovery: gate.GateRecovery) -> Path:
        folder = self.root / "gate" / "merge-gate-abandoned"
        folder.mkdir(parents=True, exist_ok=True)
        self.write(folder / "module-output", "unfinished")
        recovery.folders.append(str(folder))
        return folder

    def test_recovery_saves_the_token_removal_before_returning_it(self) -> None:
        self.supply_jobserver(b"")
        fifo = Path(self.environment["BUILDLOG_JOBSERVER_FIFO"])
        status = fifo.stat()
        token = gate.HeldGateToken(str(fifo), status.st_dev, status.st_ino, b"Q".hex())
        path = self.state / "dead-token-owner.json"
        recovery = gate.GateRecovery(path, str(self.checkout), 5_000_001, "dead", tokens=[token])
        recovery.save()
        save = gate.GateRecovery.save

        def fail_token_save(record: gate.GateRecovery) -> None:
            if not record.tokens:
                raise OSError("cannot save the token removal")
            save(record)

        with (mock.patch.dict(os.environ, self.environment, clear=True),
              mock.patch.object(gate, "process_start", return_value=Gone())):
            with (mock.patch.object(gate.GateRecovery, "save", new=fail_token_save),
                  self.assertRaisesRegex(OSError, "cannot save the token removal")):
                gate.recover_gate_record(path)
            self.assertEqual(self.jobserver_tokens(), b"")
            gate.recover_gate_record(path)
            gate.recover_gate_record(path)
        self.assertEqual(self.jobserver_tokens(), b"Q")

    def test_recovery_kills_a_term_ignoring_member_after_its_leader_ends(self) -> None:
        self.supply_jobserver(b"Q")
        source = """import subprocess, sys
child = subprocess.Popen([sys.executable, '-c',
    'import os, signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(os.getpid(), flush=True); signal.pause()'],
    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
print(child.stdout.readline(), end='', flush=True)
sys.stdin.read(1)
"""
        leader = self.enterContext(launch_process([sys.executable, "-c", source], env=self.environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True))
        member = 0
        try:
            output = leader.stdout
            assert output is not None
            member = int(cast(str, output.readline()))
            recovery = gate.GateRecovery(self.state / "dead-gate.json", str(self.checkout),
                                               leader.pid, "ended-owner")
            recovery.add_group(leader.pid)
            assert leader.stdin is not None
            _ = leader.stdin.write("x")
            stdout, stderr = leader.communicate(timeout=TEST_HANG_GUARD_SECS)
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
                        _ = holder.enter_context(gate.gate_recovery(self.checkout))
                    directory = gate.gate_run_directory(self.checkout)
                    directory.mkdir(parents=True, exist_ok=True)
                    recovery = gate.GateRecovery(directory / "dead-owner.json", str(self.checkout),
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
                        with gate.gate_recovery(self.unit):
                            self.assertEqual(self.jobserver_tokens(), b"Q")
                    self.assertEqual(self.jobserver_tokens(), b"Q")
                    self.assertTrue(folder.is_dir())
                with gate.gate_recovery(self.checkout):
                    self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
                    self.assertTrue(recovery.path.is_file())
                self.assertEqual(list(directory.glob("*.json")), [recovery.path])

    def test_rollback_refusal_only_blocks_the_checkout_it_names(self) -> None:
        self.supply_jobserver(b"Q")
        _ = self.git(self.checkout, "merge", "--no-ff", "--no-edit", self.checkpoint)
        merged = self.git(self.checkout, "rev-parse", "HEAD")
        self.write(self.checkout / "concurrent.txt", "concurrent change\n")
        head = self.commit(self.checkout, "concurrent change")
        with mock.patch.dict(os.environ, self.environment, clear=True):
            directory = gate.gate_run_directory(self.checkout)
            directory.mkdir(parents=True)
            refused = gate.GateRecovery(directory / "a-refused.json", str(self.checkout), os.getpid(),
                                        "ended-owner", rollback=self.base, rollback_head=merged,
                                        rollback_source=self.checkpoint)
            refused.save()
            resources = gate.GateRecovery(directory / "z-resources.json", str(self.checkout), os.getpid(), "ended-owner")
            with launch_process([sys.executable, "-c", "import signal; signal.pause()"], env=self.environment,
                                stdin=subprocess.DEVNULL) as child:
                try:
                    resources.add_group(child.pid)
                    descriptor = os.open(self.environment["BUILDLOG_JOBSERVER_FIFO"], os.O_RDWR | os.O_NONBLOCK)
                    try:
                        resources.tokens.append(resources.token(descriptor, os.read(descriptor, 1)))
                        resources.save()
                    finally:
                        os.close(descriptor)
                    with mock.patch.object(gate, "run_gate_suites",
                                           return_value=gate.GateRun((), 0, 0, tests_reused=True)):
                        other = self.run_gate("--tests-only", "--repo", str(self.unit))
                    self.assertEqual(other.returncode, 0, other.stdout + other.stderr)
                    self.assertIn(f"rollback kept HEAD {head}", other.stderr)
                    self.assert_process_stopped(child.pid)
                    self.assertEqual(self.jobserver_tokens(), b"Q")
                    self.assertFalse(resources.path.exists())
                finally:
                    if child.poll() is None:
                        child.kill()

            blocked = self.run_gate("--tests-only")
            self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
            self.assertIn(f"rollback kept HEAD {head}", blocked.stderr)
            self.assertTrue(refused.path.is_file())
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), head)
        self.assertEqual(self.git(self.checkout, "status", "--porcelain"), "")
        self.assert_not_pushed()

    def test_recovery_drops_a_non_fifo_token_without_writing(self) -> None:
        pool = self.root / "token-pool"
        self.write(pool, "original pool")
        recovery = gate.GateRecovery(self.state / "dead-gate.json", str(self.checkout),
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
        record = self.state / "nested-folders.json"
        module = self.checkout / "scripts" / "hooks" / "test_first.py"
        program = f'''import json
from pathlib import Path
import signal
import sys
from contextlib import contextmanager

with open(Path({str(Path(gate.__file__).parents[2])!r}) / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {{"__file__": package_root.name}})
from scripts.lib import build_folders
from scripts.production import gate
from scripts.production.gate_test_support import MergeGateFixture

class NestedGateFixture(MergeGateFixture):
    @classmethod
    def fixture_configuration(cls, directory):
        from scripts.lib.build_copies_test_support import private_copy_config
        return dict(private_copy_config(directory).environment)

NestedGateFixture.setUpClass()
allocate = build_folders.temporary_build_folder

@contextmanager
def hold_nested_gate(request, **options):
    with allocate(request, **options) as folder:
        Path({str(record)!r}).write_text(json.dumps([
            str(NestedGateFixture.fixture_root.parent), str(folder)]))
        signal.pause()
        yield folder

build_folders.temporary_build_folder = hold_nested_gate
gate.run_suites(Path.cwd(), full=True)
'''
        helper = self.bin / "nested-gate.py"
        self.write(helper, program)
        shim = self.bin.parent / "scripts/lib/py"
        self.write(module, "import os\n" + f"os.execv({str(shim)!r}, [{str(shim)!r}, {str(helper)!r}])\n")
        # Age the running job only after the child records both allocated folders.
        preamble = dedent(f"""\
            record = Path({str(record)!r})
            reap = gate.reap_gate_job
            def reap_timed_job(job, **options):
                reap(job, **options)
                if (job.path.name == "test_first.py" and not job.killed_for
                        and record.exists() and record.read_text().endswith("]")):
                    job.started -= 10
            gate.reap_gate_job = reap_timed_job
            """)
        result = self.run_gate("--tests-only", "--module-time-limit-s", "10", own_process=True, preamble=preamble)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("killed: still running after 10 s, the module time limit", result.stdout, result.stderr)
        paths = cast(list[str], json.loads(record.read_text()))
        self.assertEqual(len(paths), 2)
        outer, nested = (Path(value).resolve() for value in paths)
        self.assertTrue(outer.is_relative_to(parent), str(outer))
        self.assertTrue(nested.is_relative_to(parent), str(nested))
        self.assertFalse(nested.exists())
        self.assertEqual(list(parent.iterdir()), [parent / "gate-test-runs"])
        self.assertEqual(list((parent / "gate-test-runs").iterdir()), [])

    def test_cancellation_sends_term_to_all_jobs_before_reaping(self) -> None:
        jobs: list[gate.RunningGateJob] = []
        for name in ("first", "second"):
            job = gate.start_gate_job(
                "hooks", Path(f"test_{name}.py"),
                [sys.executable, "-c", "import signal; signal.pause()"],
                self.checkout, self.environment, self.state / f"{name}.log")
            self.addCleanup(job.output.close)
            self.addCleanup(gate.kill_job_group, job)
            jobs.append(job)
        sent: list[int] = []
        reap = gate.reap_gate_job

        def send_record(pid: int, number: int) -> None:
            if number == signal.SIGTERM:
                sent.append(pid)
            send_process_group(pid, number)

        def reap_after_all_terms(job: gate.RunningGateJob, *, block: bool = False) -> None:
            self.assertEqual(sent, [item.process.pid for item in jobs])
            reap(job, block=block)

        with mock.patch("scripts.production.gate.process_group.send_process_group", side_effect=send_record), \
                mock.patch.object(gate, "reap_gate_job", side_effect=reap_after_all_terms):
            gate.stop_gate_jobs(jobs)
        for job in jobs:
            self.assertIsNotNone(job.process.returncode)

    def test_gate_removes_its_folder_on_normal_exit(self) -> None:
        temporary = self.root / "gate-temporary"
        temporary.mkdir()
        environment = {**self.environment, "TMPDIR": str(temporary)}
        with mock.patch.dict(os.environ, environment, clear=True):
            parent = gate.gate_suite_parent(self.checkout, gate.CHECKOUT_TEST_RUNS)
            self.assertEqual(parent, temporary / "gate-test-runs")
            with gate.private_gate_recovery(self.checkout, parent) as recovery:
                self.assertEqual(recovery.path.parent.parent, parent)
                self.assertTrue(recovery.path.parent.name.startswith("gate-recovery-"))
                with gate.gate_temporary(recovery, "g", parent) as folder:
                    self.assertEqual(folder.parent, parent)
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
        expected_mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, ())
        self.assertNotIn(signal.SIGTERM, expected_mask)
        original_report = gate.report_retained_gate_folder

        def report_with_restored_mask(path: str, reason: str) -> None:
            self.assertEqual(signal.pthread_sigmask(signal.SIG_UNBLOCK, ()), expected_mask)
            original_report(path, reason)

        with mock.patch.dict(os.environ, self.environment, clear=True):
            for scope in ("shared", "private"):
                with self.subTest(scope=scope):
                    recovery_scope = (gate.gate_recovery(self.checkout) if scope == "shared"
                                      else gate.private_gate_recovery(self.checkout, parent))
                    with (recovery_scope as recovery,
                          mock.patch.object(build_folders, "_remove_folder", return_value=False) as remove,
                          mock.patch.object(gate, "report_retained_gate_folder", side_effect=report_with_restored_mask),
                          redirect_stderr(io.StringIO()) as report):
                        with gate.gate_temporary(recovery, "merge-gate", parent) as folder:
                            self.assertTrue(folder.is_dir())
                    remove.assert_called_once()
                    self.assertEqual(remove.call_args.args[0], folder)
                    self.assertTrue(folder.is_dir())
                    saved = cast(dict[str, object], json.loads(recovery.path.read_text()))
                    self.assertEqual(saved["folders"], [str(folder)])
                    self.assertIs(saved["finished"], True)
                    self.assertEqual(report.getvalue().splitlines(), [
                        f"kept for a manual removal list: {folder} (gate, the gate could not remove its folder)"
                    ])

    def test_gate_keeps_the_recovery_entry_when_a_lease_file_stays(self) -> None:
        parent = self.root / "gate-with-lease-file"
        parent.mkdir()
        unlink = os.unlink

        with mock.patch.dict(os.environ, self.environment, clear=True):
            for suffix in (".lease.json", ".lock"):
                with (self.subTest(suffix=suffix),
                      redirect_stderr(io.StringIO()) as report,
                      gate.private_gate_recovery(self.checkout, parent) as recovery,
                      ExitStack() as cleanup):
                    folder = cleanup.enter_context(gate.gate_temporary(recovery, "merge-gate", parent))
                    blocked = folder.with_name(folder.name + suffix)
                    self.assertTrue(blocked.is_file())

                    def refuse_lease_file(path: str | bytes | Path, *, dir_fd: int | None = None) -> None:
                        if dir_fd is not None and path == blocked.name:
                            raise PermissionError("fixture refuses the lease file")
                        unlink(path, dir_fd=dir_fd)

                    with (self.assertRaisesRegex(PermissionError, "fixture refuses the lease file"),
                          mock.patch.object(os, "unlink", side_effect=refuse_lease_file)):
                        cleanup.close()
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
        self.write(self.state / "red-hooks", "red")

        result = self.run_gate(forked=True)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(list(parent.iterdir()), [parent / "gate-test-runs"], result.stdout + result.stderr)
        self.assertEqual(list((parent / "gate-test-runs").iterdir()), [], result.stdout + result.stderr)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
        self.assert_not_pushed()

    def test_stop_after_launch_reaps_child_before_returning_capacity(self) -> None:
        self.supply_jobserver(b"Q")
        self.write(self.state / "hold-module", "hold")
        launched = self.state / "launched-job"
        preamble = f"""start = gate.start_gate_job
def stop_after_start(*arguments, **options):
    job = start(*arguments, **options)
    if arguments[0] == "hooks":
        from scripts.direct.wait_for_test_state import wait_until
        wait_until((Path(os.environ["GATE_TEST_STATE"]) / "module-held").exists,
                   Path(os.environ["GATE_TEST_STATE"]), timeout={TEST_HANG_GUARD_SECS})
        Path({str(launched)!r}).write_text(str(job.process.pid))
        os.kill(os.getpid(), signal.SIGTERM)
    return job
gate.start_gate_job = stop_after_start
"""
        result = self.run_gate("--tests-only", forked=True, preamble=preamble)
        self.assertEqual(result.returncode, -signal.SIGTERM, result.stdout + result.stderr)
        self.assertEqual(len(launched.read_text().splitlines()), 1)
        (self.state / "hold-module").unlink()
        recovered = self.run_gate("--tests-only", "--full", forked=True)
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        self.assert_process_stopped(int(launched.read_text()))
        self.assertEqual(self.jobserver_tokens(), b"Q")
        self.assert_gate_released()

    def test_guest_sigterm_removes_the_suite_folder_and_lease(self) -> None:
        saved_folder = self.state / "guest-suite-folder"
        preamble = f"""from contextlib import contextmanager
from scripts.lib import build_folders
allocate = gate.gate_temporary

@contextmanager
def terminate_after_allocation(*args):
    with allocate(*args) as folder:
        assert build_folders.lease_path(folder).is_file()
        Path({str(saved_folder)!r}).write_text(str(folder))
        signal.raise_signal(signal.SIGTERM)
        yield folder

gate.gate_temporary = terminate_after_allocation
gate.run_suites(Path({str(self.checkout)!r}), machine=gate.WholeMachine())
"""
        result = self.run_gate_fork(preamble=preamble)
        self.assertEqual(result.returncode, -signal.SIGTERM, result.stdout + result.stderr)
        folder = Path(saved_folder.read_text())
        self.assertEqual(build_folders.temporary_allocation_entries(folder), ())

    def test_sigterm_at_allocation_mask_release_clears_the_recovery_entry(self) -> None:
        marker = self.state / "allocation"
        parent = self.root / "gate-allocating"
        parent.mkdir()
        preamble = f"""save = gate.GateRecovery.save

def signal_after_folder_save(recovery):
    save(recovery)
    if recovery.folders:
        assert signal.SIGTERM in signal.pthread_sigmask(signal.SIG_BLOCK, ())
        Path({str(marker)!r}).write_text(str(recovery.path) + '\\n' + recovery.folders[0])
        signal.raise_signal(signal.SIGTERM)
        assert signal.SIGTERM in signal.sigpending()

gate.GateRecovery.save = signal_after_folder_save
with gate.unwind_gate_on_sigterm(), gate.gate_recovery(Path({str(self.checkout)!r})) as recovery:
    recovery.rollback = {self.base!r}
    with gate.gate_temporary(recovery, "merge-gate", Path({str(parent)!r})):
        raise AssertionError("the gate entered the suite after SIGTERM")
"""
        result = self.run_gate_fork(preamble=preamble)
        self.assertEqual(result.returncode, -signal.SIGTERM, result.stdout + result.stderr)
        record_path, folder = map(Path, marker.read_text().splitlines())
        record = cast(dict[str, object], json.loads(record_path.read_text()))
        self.assertEqual(record["rollback"], self.base)
        self.assertEqual(record["folders"], [])
        self.assertEqual(build_folders.temporary_allocation_entries(folder), ())

    def test_sigterm_after_lease_release_finishes_suite_cleanup(self) -> None:
        marker = self.state / "suite-cleanup"
        parent = self.root / "gate-cleanup"
        parent.mkdir()
        preamble = f"""from scripts.lib import build_folders
release = build_folders._release_build_folder

with gate.unwind_gate_on_sigterm(), gate.gate_recovery(Path({str(self.checkout)!r})) as recovery:
    recovery.rollback = {self.base!r}
    with gate.gate_temporary(recovery, "merge-gate", Path({str(parent)!r})) as folder:
        Path({str(marker)!r}).write_text(str(recovery.path) + '\\n' + str(folder))

        def release_then_signal(path, *, descriptor=None):
            release(path, descriptor=descriptor)
            if path == folder:
                assert folder.is_dir()
                signal.raise_signal(signal.SIGTERM)

        build_folders._release_build_folder = release_then_signal
"""
        result = self.run_gate_fork(preamble=preamble)
        self.assertEqual(result.returncode, -signal.SIGTERM, result.stdout + result.stderr)
        record_path, folder = map(Path, marker.read_text().splitlines())
        record = cast(dict[str, object], json.loads(record_path.read_text()))
        self.assertEqual(record["rollback"], self.base)
        self.assertEqual(record["folders"], [])
        self.assertEqual(build_folders.temporary_allocation_entries(folder), ())

    def test_nightly_skips_the_sweep_on_sigterm(self) -> None:
        sweep_started = self.state / "nightly-sweep"
        for stage in ("fetch", "child"):
            with self.subTest(stage=stage):
                preamble = f"""from contextlib import nullcontext

def terminate_nightly(*args, **kwargs):
    signal.raise_signal(signal.SIGTERM)
    raise AssertionError("the nightly continued after SIGTERM")

gate.scratch.copy_lock = lambda checkout: nullcontext()
gate._sweep_nightly_build_folders = lambda: Path({str(sweep_started)!r}).touch()
"""
                if stage == "fetch":
                    preamble += """
def fetch(repo, action, *args):
    if action == "fetch":
        terminate_nightly()
    return ""

gate.nightly_git = fetch
"""
                    arguments = ("--nightly",)
                else:
                    preamble += f"""
gate.__file__ = {str(self.checkout / "scripts/production/gate.py")!r}
gate.nightly_owner = lambda args: "fixture"
gate.run_gate_suites = terminate_nightly
"""
                    arguments = ("--nightly", "--nightly-copy-commit", self.base)
                result = self.run_gate(*arguments, own_process=True, preamble=preamble)
                self.assertEqual(result.returncode, -signal.SIGTERM, result.stdout + result.stderr)
                self.assertFalse(sweep_started.exists())

    def test_nightly_stops_and_reaps_its_child_before_releasing_the_copy(self) -> None:
        cases = (
            ("term", signal.SIGTERM, -signal.SIGTERM, 0.25),
            ("interrupt", signal.SIGINT, 128 + signal.SIGINT, 0),
            ("cleanup", signal.SIGTERM, -signal.SIGTERM, 0.25),
        )
        for case, signum, status, cleanup_time in cases:
            with self.subTest(case=case, signum=signum):
                ready = self.state / f"nightly-child-{case}"
                forwarded = self.state / f"nightly-forwarded-{case}"
                ended = self.state / f"nightly-ended-{case}"
                write_nightly_child_program(self.checkout, dedent(f"""\
                    from contextlib import nullcontext
                    import os
                    import signal
                    import time
                    from scripts.direct.wait_for_test_state import wait_for_file
                    from scripts.lib import cancellation
                    from scripts.production import nightly_run

                    gate.nightly_owner = lambda args: "fixture"
                    gate.gate_suite_target = lambda *args: nullcontext("natedev")
                    gate._sweep_nightly_build_folders = lambda: None
                    nightly_run.tell_not_run = lambda *args: None

                    def stop_the_launcher(*args, **kwargs):
                        Path({str(ready)!r}).write_text(str(os.getpid()))
                        try:
                            # Keep the stop request until the launcher records the forward.
                            with cancellation.deferred_stops():
                                os.kill(os.getppid(), {int(signum)})
                                wait_for_file(Path({str(forwarded)!r}))
                        except (KeyboardInterrupt, SystemExit) as error:
                            time.sleep({cleanup_time})
                            observed = signal.SIGINT if isinstance(error, KeyboardInterrupt) else signal.SIGTERM
                            Path({str(ended)!r}).write_text(observed.name)
                            raise
                        raise AssertionError("The nightly child did not receive the forwarded stop")

                    gate.run_gate_suites = stop_the_launcher
                    raise SystemExit(gate.main())
                    """))
                _ = self.commit(self.checkout, "Set up a nightly child that stops its launcher")
                _ = self.git(self.checkout, "push", "origin", "integration")
                preamble = dedent(f"""\
                    from contextlib import contextmanager, suppress
                    from scripts.copies import copies

                    standing = copies.standing
                    send_process_group = gate.process_group.send_process_group

                    def record_forwarded_stop(pid, signum):
                        send_process_group(pid, signum)
                        child = Path({str(ready)!r})
                        if child.is_file() and child.read_text() == str(pid):
                            Path({str(forwarded)!r}).touch()

                    @contextmanager
                    def watch_child_reap(*args, **kwargs):
                        with standing(*args, **kwargs) as clone:
                            try:
                                yield clone
                            finally:
                                ready = Path({str(ready)!r})
                                if ready.is_file():
                                    pid = int(ready.read_text())
                                    try:
                                        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
                                    except ChildProcessError:
                                        ended = Path({str(ended)!r})
                                        print("Child cleanup before copy release:", ended.read_text()
                                              if ended.is_file() else "missing", flush=True)
                                    else:
                                        print("Copy release before child reap", flush=True)
                                        with suppress(ProcessLookupError):
                                            os.kill(pid, signal.SIGKILL)
                                        os.waitpid(pid, 0)

                    copies.standing = watch_child_reap
                    gate.process_group.send_process_group = record_forwarded_stop
                    gate._sweep_nightly_build_folders = lambda: None
                    """)
                if case == "term":
                    # Scale the normal stop interval with the simulated cleanup time.
                    preamble += "gate.process_group.STOP_WAIT_SECONDS = 0.1\n"
                if case == "cleanup":
                    preamble += dedent("""\
                        import subprocess

                        gate.process_group.STOP_WAIT_SECONDS = 0.1
                        wait_for_process = subprocess.Popen.wait

                        def shorten_finite_wait(process, timeout=None):
                            if timeout is not None and "--nightly-copy-commit" in process.args:
                                timeout = min(timeout, gate.process_group.STOP_WAIT_SECONDS)
                            return wait_for_process(process, timeout)

                        subprocess.Popen.wait = shorten_finite_wait
                        """)
                result = self.run_gate("--nightly", own_process=True, preamble=preamble)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, status, output)
                self.assertIn(f"Child cleanup before copy release: {signum.name}", output)

    @gate_suites("hooks", "lib")
    def test_stop_with_pending_modules_returns_owned_slot_and_reservation(self) -> None:
        fixture_parent = self.fixture_root.parents[3]
        self.assertTrue(fixture_parent.name == "gate-test-runs" or "test-runs" in fixture_parent.parts)
        self.assertFalse(any((parent / ".git").exists() for parent in (fixture_parent, *fixture_parent.parents)))
        self.enterContext(fixture_process_lifeline(self.process_lifeline("pending-lifeline")))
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
            recovered = self.run_gate("--tests-only", "--full", forked=True)
            self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
            self.assertEqual(self.jobserver_tokens(), b"S")
            self.assert_gate_released()
            self.assert_process_stopped(int((self.state / "module-held").read_text()))
        finally:
            if process.poll() is None:
                process.kill()
            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    def test_finished_module_leaves_no_running_child(self) -> None:
        self.enterContext(fixture_process_lifeline(self.process_lifeline("module-lifeline")))
        self.write(self.state / "leak-child", "leak")
        result = self.run_gate("--tests-only")
        child = int((self.state / "child-pid").read_text())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_process_stopped(child)

    def test_termination_signals_roll_back_and_clean_module_groups(self) -> None:
        active_runs = self.state / "runner/active-runs"
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with (self.subTest(sig=sig),
                  fixture_process_lifeline(self.process_lifeline(f"rollback-{sig.name}-lifeline"))):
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
    with gate.shared_cpu_pool() as pool:
        pool.try_acquire()
        return gate.run_suites(repo, module_time_limit_s=module_time_limit_s, machine=gate.WholeMachine())
gate.run_gate_suites = whole_gate
"""
                process = subprocess.Popen(
                    [*self.gate_command(preamble=preamble), "--repo", str(self.checkout), "--merge-branch", "integration",
                     "--unit-branch", "unit-phase", "--checkpoint", self.checkpoint, "--previous-checkpoint", self.base,
                     "--unit", "fixture", "--phase", "l4",
                     "--production", "quiet"], env=self.environment, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    wait_until(lambda: (self.state / "module-held").exists() or process.poll() is not None,
                               self.state, timeout=TEST_HANG_GUARD_SECS, processes=(process,))
                    if not (self.state / "module-held").exists():
                        self.fail("fixture module never became ready")
                    child = int((self.state / "module-held").read_text())
                    leftover = int((self.state / "child-pid").read_text())
                    fields = Path(f"/proc/{leftover}/stat").read_text().rsplit(")", 1)[1].split()
                    self.assertEqual(fields[2:4], [str(leftover), str(leftover)])
                    self.assertEqual(self.jobserver_tokens(), b"")
                    records = set(active_runs.glob("*/*.json")) - previous_records
                    self.assertEqual(len(records), 1)
                    record_path, = records
                    live = cast(dict[str, object], json.loads(record_path.read_text()))
                    folders = [Path(folder) for folder in cast(list[str], live["folders"])]
                    self.assertTrue(folders)
                    for folder in folders:
                        self.assertTrue(folder.is_dir())
                        self.assertTrue(build_folders.lease_path(folder).is_file())
                    process.send_signal(sig)
                    output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(process.returncode, -sig, output + errors)
                    self.assert_process_stopped(child)
                    records = set(active_runs.glob("*/*.json"))
                    self.assertLessEqual(previous_records, records)
                    records = records - previous_records
                    self.assertEqual(len(records), 1)
                    record_path, = records
                    record = cast(dict[str, object], json.loads(record_path.read_text()))
                    self.assertEqual(record["pid"], process.pid)
                    self.assertEqual(record["rollback"], self.base)
                    if sig == signal.SIGTERM:
                        self.assertEqual(record["folders"], [])
                        for folder in folders:
                            self.assertEqual(build_folders.temporary_allocation_entries(folder), ())
                        self.assertEqual(self.jobserver_tokens(), b"Q")
                    else:
                        self.assertEqual(record["folders"], live["folders"])
                        self.assertTrue(all(folder.is_dir() for folder in folders))
                    (self.state / "hold-module").unlink()
                    (self.state / "leak-child").unlink()
                    if sig == signal.SIGTERM:
                        merged = self.git(self.checkout, "rev-parse", "HEAD")
                        self.write(self.checkout / "later.txt", "an unrelated later commit")
                        later = self.commit(self.checkout, "Add an unrelated later commit")
                        refused = self.run_gate("--tests-only", "--full", forked=True)
                        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                        self.assertIn(f"rollback kept HEAD {later}: it differs from the gate merge", refused.stderr)
                        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), later)
                        self.assertTrue(record_path.is_file())
                        _ = self.git(self.checkout, "reset", "--hard", merged)
                    recovered = self.run_gate("--tests-only", "--full", forked=True)
                    self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
                    self.assertIn("merge undone", recovered.stdout)
                    self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), self.base)
                    self.assert_process_stopped(child)
                    self.assert_process_stopped(leftover)
                    if sig == signal.SIGTERM:
                        self.assertFalse(record_path.exists())
                    else:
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
                    _ = self.git(self.checkout, "reset", "--keep", self.base)

    def test_signal_during_merge_aborts_pending_merge_and_its_hook(self) -> None:
        ready = self.state / "merge-hook-ready"
        hook = self.checkout / ".git" / "hooks" / "prepare-commit-msg"
        lifeline = self.state / "merge-hook-lifeline"
        self.enterContext(fixture_process_lifeline(lifeline))
        # Rename the PID file after writing its contents.
        self.write(hook, f"#!{sys.executable}\nimport os\nfrom pathlib import Path\n"
                   + f"Path({str(ready) + '.tmp'!r}).write_text(str(os.getpid()))\n"
                   + f"os.replace({str(ready) + '.tmp'!r}, {str(ready)!r})\n"
                   + f"Path({str(lifeline)!r}).read_bytes()\n")
        hook.chmod(0o755)
        process = subprocess.Popen(
            [*self.gate_command(), "--repo", str(self.checkout), "--merge-branch", "integration",
             "--unit-branch", "unit-phase", "--checkpoint", self.checkpoint, "--previous-checkpoint", self.base,
             "--unit", "fixture", "--phase", "l4",
             "--production", "quiet"],
            env=self.environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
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
            recovered = self.run_gate("--tests-only", "--full", forked=True)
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


if __name__ == "__main__":
    _ = unittest.main()
