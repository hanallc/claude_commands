"""CI cargo jobs share the admission queue and release their grants."""
from __future__ import annotations

from contextlib import ExitStack, redirect_stderr
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from typing import TextIO, cast
import unittest
from unittest import mock

from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.python_startup.sitecustomize import startup_pythonpath
from scripts.build_queue import admission_client, admission_protocol as wire
from scripts.build_queue import queue_place
from scripts.build_targets import target_config
from scripts.build_queue import admission_records as records
from scripts.build_queue import ci_cargo_front, ci_job_start
from scripts.build_queue.admission_test_support import AdmissionFixture, GIB, only_admitted
from scripts.build_queue.queue_fixture import write_memory_config, write_process
from scripts.lib import process_stat
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


DENIED_HOME_CLIENT = """
import sys
from unittest import mock
from scripts.build_queue import admission_client as client, admission_protocol as wire
from scripts.build_queue import admission_records as records, step_estimator
from scripts.buildlog import store
from scripts.lib import conf

request = wire.parse_request(sys.stdin.readline())
output = client.WaitOutput()
def held(reply):
    output(reply)
    print('WAIT', flush=True)
with mock.patch.object(records, 'read_memory_config', side_effect=PermissionError('runner config')), \\
     mock.patch.object(step_estimator, 'step_estimate', side_effect=PermissionError('runner history')), \\
     mock.patch.object(conf, 'read', side_effect=PermissionError('runner config path')), \\
     mock.patch.object(store, 'locked_rows', side_effect=PermissionError('runner history path')):
    grant = client.service_admit(request, held)
    output.finished()
    print(wire.encode_reply(grant), end='', flush=True)
    if isinstance(grant, wire.Admitted):
        print(wire.encode_reply(client.release(grant.reservation, 137, grant.cleanup_timing)), end='', flush=True)
"""

FAKE_CARGO = """#!/usr/bin/env python3
import json
import os
import signal
import sys
import threading
finished = threading.Event()
signal.signal(signal.SIGUSR1, lambda number, frame: finished.set())
descendant = 0
if '--descendant' in sys.argv:
    ready_read, ready_write = os.pipe()
    descendant = os.fork()
    if descendant == 0:
        os.close(ready_read)
        os.setsid()
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        os.write(ready_write, b'R')
        os.close(ready_write)
        finished.wait(20)
        os._exit(0)
    os.close(ready_write)
    os.read(ready_read, 1)
    os.close(ready_read)
print(json.dumps({'pid': os.getpid(), 'argv': sys.argv[1:],
    'descendant': descendant,
    'progress': os.environ.get('CARGO_TERM_PROGRESS_WHEN'),
    'width': os.environ.get('CARGO_TERM_PROGRESS_WIDTH')}), flush=True)
if '--version' not in sys.argv:
    finished.wait(20)
raise SystemExit(int(os.environ.get('FAKE_CARGO_STATUS', '0')))
"""

FAKE_CARGO_WITH_ORPHANS = """#!/usr/bin/env python3
import json
import os
import sys

release_read, release_write = os.pipe()
pid_read, pid_write = os.pipe()
parent = os.fork()
if parent == 0:
    os.close(release_write)
    os.close(pid_read)
    pids = []
    for _ in range(2):
        orphan = os.fork()
        if orphan == 0:
            os.close(pid_write)
            os.read(release_read, 1)
            os._exit(0)
        pids.append(orphan)
    os.write(pid_write, json.dumps(pids).encode())
    os._exit(0)
os.close(release_read)
os.close(pid_write)
os.waitpid(parent, 0)
with os.fdopen(pid_read) as pids:
    print(json.dumps({'orphans': json.load(pids)}), flush=True)
sys.stdin.readline()
os.close(release_write)
sys.stdin.readline()
raise SystemExit(int(sys.argv[-1]))
"""

FAKE_CARGO_WITH_CLEANUP_CHILDREN = """#!/usr/bin/env python3
import json
import os
import signal
import sys
import threading

ready_read, ready_write = os.pipe()
lingering = os.fork()
if lingering == 0:
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    os.close(ready_read)
    os.close(ready_write)
    if stopping.wait(20):
        print('cleanup started', flush=True)
        sys.stdin.readline()
    os._exit(0)
os.close(ready_write)
os.read(ready_read, 1)
os.close(ready_read)
ending = os.fork()
if ending == 0:
    signal.pause()
    os._exit(0)
print(json.dumps({'ending': ending}), flush=True)
sys.stdin.readline()
raise SystemExit(37)
"""

DENIED_HOME_FRONT = """
import faulthandler
import runpy
import signal
from unittest import mock
from scripts.build_queue import admission_records as records, step_estimator
from scripts.build_queue.program_stop_test_support import killed_programs_end
from scripts.buildlog import store
from scripts.lib import conf
faulthandler.register(signal.SIGUSR2)
with killed_programs_end(), \\
     mock.patch.object(records, 'read_memory_config', side_effect=PermissionError('runner config')), \\
     mock.patch.object(step_estimator, 'step_estimate', side_effect=PermissionError('runner history')), \\
     mock.patch.object(conf, 'read', side_effect=PermissionError('runner config path')), \\
     mock.patch.object(store, 'locked_rows', side_effect=PermissionError('runner history path')):
    runpy.run_module('scripts.build_queue.ci_cargo_front', run_name='__main__')
"""


class CargoLifetimeTests(unittest.TestCase):
    def test_text_flags_skip_admission_before_the_program_arguments(self) -> None:
        for arguments, expected in (
            (("clippy", "--version"), False),
            (("build", "-V"), False),
            (("test", "--help"), False),
            (("nextest", "-h"), False),
            (("install", "--help"), False),
            (("install", "--version", "1.2", "foo"), True),
            (("run", "--", "--help"), True),
            (("test", "--", "--version"), True),
            (("clippy",), True),
            (("+stable", "--config", "build.jobs=2", "clippy", "--version"), False),
            (("--manifest-path", "Cargo.toml", "build"), True),
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(ci_cargo_front.building_call(arguments), expected)

    def test_packaged_wrapper_selects_the_next_cargo_and_admits_once(self) -> None:
        for use_shared, explicit, reason in ((False, False, ""), (True, False, ""), (False, True, ""),
                (False, False, "it edits the merged checkout on natedev with mend and fmt, and the push goes from there")):
            with self.subTest(use_shared=use_shared, explicit=explicit, reason=reason), AdmissionFixture() as fixture, fixture.serving():
                front_dir = fixture.root / "front-bin"
                cargo_dir = fixture.root / "cargo-bin"
                devshell_dir = fixture.root / "devshell-bin"
                shim_dir = fixture.root / "shim-bin"
                shared = fixture.root / "admission-shared"
                job_temporary = fixture.root / "job-temporary"
                for folder in (front_dir, cargo_dir, devshell_dir, shim_dir, shared, job_temporary):
                    folder.mkdir()
                expected_shared: list[Path] = []
                prefix = f"build-admission-ci-{os.getuid()}-"
                if use_shared:
                    with subprocess.Popen([sys.executable, "-c", "pass"]) as finished:
                        try:
                            status = finished.wait(timeout=TEST_HANG_GUARD_SECS)
                        except subprocess.TimeoutExpired:
                            finished.kill()
                            self.fail("The stale Cargo fixture process did not exit.")
                        self.assertEqual(status, 0)
                    live_start = records.process_start_time(os.getpid())
                    self.assertIsNotNone(live_start)
                    live_folder = shared / f"{prefix}{os.getpid()}-{live_start}-live"
                    for leftover in (shared / f"{prefix}{finished.pid}-1-dead", shared / f"{prefix}old", live_folder):
                        leftover.mkdir()
                        _ = (leftover / "cargo.cgroup").write_text("")
                    expected_shared = [live_folder]
                wrapper = front_dir / "cargo"
                cargo = cargo_dir / "cargo"
                compiler = devshell_dir / "cc"
                _ = compiler.write_text("#!/bin/sh\nexit 0\n")
                compiler.chmod(0o755)
                (shim_dir / "cargo").symlink_to(wrapper)
                script = Path(__file__).with_name("ci_cargo_front.py")
                shared_argument = " --shared-folder " + shlex.quote(str(shared)) if use_shared else ""
                cargo_argument = " --cargo " + shlex.quote(str(cargo)) if explicit else ""
                _ = wrapper.write_text("#!/bin/sh\nexec " + shlex.join((sys.executable, "-I", str(script)))
                    + ' --front "$0"' + shared_argument + cargo_argument + ' -- "$@"\n')
                wrapper.chmod(0o755)
                calls = fixture.root / "cargo-calls"
                _ = cargo.write_text(FAKE_CARGO.replace("descendant = 0", "with open(" + repr(str(calls))
                    + ", 'a') as output:\n    output.write('\\n'.join(os.environ[name] for name in"
                    + " ('PATH', 'TMPDIR', 'PYTHONPATH')) + '\\n')\ndescendant = 0"))
                cargo.chmod(0o755)
                environment = {**os.environ, "BUILD_QUEUE_LOCAL_REASON": reason, "GITHUB_ACTIONS": "",
                    "PYTHONPATH": "job-module-path", "TMPDIR": str(job_temporary),
                    "PATH": os.pathsep.join((str(front_dir), str(devshell_dir), str(shim_dir),
                                              str(cargo_dir), os.environ["PATH"]))}
                child = self.enterContext(launch([str(wrapper), "build"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, env=environment, cwd=fixture.root))
                data = self.started(child)
                self.supply_front_memory(fixture, child)
                with fixture.loop_turn():
                    record, = fixture.server.reservations.values()
                    self.assertEqual(records.waiter_route(record.queue_waiter),
                                     target_config.LocalRequired(reason) if reason else records.DIRECT_CARGO)
                    self.assertEqual(Path(record.sidecar).parent.parent, shared if use_shared else job_temporary)
                    if use_shared:
                        self.assertTrue(Path(record.sidecar).parent.name.startswith(
                            f"{prefix}{child.pid}-{record.owner.start_time}-"))
                os.kill(int(str(data["pid"])), signal.SIGUSR1)
                try:
                    output, errors = child.communicate(timeout=TEST_HANG_GUARD_SECS)
                except subprocess.TimeoutExpired:
                    self.fail("The Cargo wrapper did not exit after SIGUSR1.")
                self.assertEqual(child.returncode, 0, output + errors)
                paths, temporary, module_path = calls.read_text().splitlines()
                self.assertNotIn(str(front_dir), paths.split(os.pathsep))
                self.assertNotIn(str(shim_dir), paths.split(os.pathsep))
                expected_folders = (cargo_dir, devshell_dir) if explicit else (devshell_dir, cargo_dir)
                self.assertEqual(paths.split(os.pathsep),
                    [*(str(folder) for folder in expected_folders), *os.environ["PATH"].split(os.pathsep)])
                self.assertEqual((temporary, module_path), (str(job_temporary), startup_pythonpath("job-module-path")))
                self.assertEqual(list(shared.iterdir()), expected_shared)
                self.assertEqual(list(job_temporary.iterdir()), [])
                self.assertEqual(len(fixture.history()), 1)
                with fixture.loop_turn():
                    self.assertFalse(fixture.server.reservations)

    def test_killing_the_front_also_kills_its_cargo_process(self) -> None:
        with AdmissionFixture() as fixture, fixture.serving():
            child = self.start_front(fixture, "build")
            data = self.started(child)
            cargo = int(str(data["pid"]))
            descriptor = os.pidfd_open(cargo)
            try:
                self.assertFalse(select.select([descriptor], [], [], 0)[0])
                child.kill()
                _ = child.communicate(timeout=3)
                self.assertTrue(select.select([descriptor], [], [], 3)[0])
                self.assertEqual(child.returncode, -signal.SIGKILL)
            finally:
                try:
                    signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                finally:
                    os.close(descriptor)

    def start_front(self, fixture: AdmissionFixture, *arguments: str,
                    cargo_script: str = FAKE_CARGO) -> ManagedProcess[str]:
        cargo = fixture.root / "fake-cargo"
        _ = cargo.write_text(cargo_script)
        cargo.chmod(0o755)
        environment = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "lib/python_startup"),
            "HOME": str(fixture.root / "runner-home"), "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": str(fixture.root),
            "RUNNER_NAME": "hana-runner-a", "GITHUB_JOB": "compile", "GITHUB_ACTIONS": "",
            "GITHUB_REPOSITORY": "hanallc/hana", "GITHUB_RUN_ID": "4242", "GITHUB_RUN_ATTEMPT": "2"}
        return self.enterContext(launch([sys.executable, "-c", DENIED_HOME_FRONT,
            "--cargo", str(cargo), "--", *arguments], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, env=environment, cwd=fixture.root))

    def stop_front(self, child: ManagedProcess[str]) -> None:
        if child.poll() is None:
            child.terminate()
        try:
            _ = child.communicate(timeout=8)
        except subprocess.TimeoutExpired:
            child.kill()
            _ = child.communicate(timeout=3)

    def started(self, child: ManagedProcess[str]) -> dict[str, object]:
        stream = cast(TextIO, child.stdout)
        self.assertTrue(select.select([stream], [], [], TEST_HANG_GUARD_SECS)[0],
                        "the Cargo wrapper did not report startup")
        return cast(dict[str, object], json.loads(stream.readline()))

    def supply_front_memory(self, fixture: AdmissionFixture, child: ManagedProcess[str]) -> None:
        with fixture.loop_turn():
            record, = [record for record in fixture.server.reservations.values() if record.owner.pid == child.pid]
            write_process(fixture.proc.path, child.pid, GIB, start=record.owner.start_time)
            _ = fixture.run_pass()

    def test_fitting_cargo_calls_run_together_without_runner_home_reads(self) -> None:
        with AdmissionFixture() as fixture:
            write_memory_config(fixture.root / "build_admission.conf", **{"program_first_peak_gib.cargo": "4"})
            with fixture.serving():
                first = self.start_front(fixture, "build")
                first_data = self.started(first)
                self.supply_front_memory(fixture, first)
                fixture.allow_next_start()
                second = self.start_front(fixture, "+stable", "check")
                second_data = self.started(second)
                self.supply_front_memory(fixture, second)
                with fixture.loop_turn():
                    self.assertEqual(len(fixture.server.reservations), 2)
                self.assertIsNone(first.poll())
                self.assertIsNone(second.poll())
                for child, data in ((first, first_data), (second, second_data)):
                    self.assertEqual(data["progress"], "always")
                    self.assertEqual(data["width"], "80")
                    os.kill(int(str(data["pid"])), signal.SIGUSR1)
                    output, errors = child.communicate(timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(child.returncode, 0, output + errors)
                with fixture.loop_turn():
                    self.assertFalse(fixture.server.reservations)
            self.assertNotEqual(first_data["pid"], second_data["pid"])
            self.assertEqual(sorted(cast(int, row["status"]) for row in fixture.history()), [0, 0])

    def test_the_running_step_names_the_github_run_of_the_front(self) -> None:
        with AdmissionFixture() as fixture, fixture.serving():
            child = self.start_front(fixture, "build")
            data = self.started(child)
            self.supply_front_memory(fixture, child)
            with fixture.loop_turn():
                reply, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(reply, wire.ViewReply)
            step, = (step for step in reply.reading.view.running if step.pid == child.pid)
            self.assertEqual(step.github_run, records.GitHubRun("hanallc/hana", 4242, 2))
            os.kill(int(str(data["pid"])), signal.SIGUSR1)
            output, errors = child.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(child.returncode, 0, output + errors)

    def test_nonbuilding_cargo_passes_through_during_an_admission_outage(self) -> None:
        for arguments in (["--version"], ["clippy", "--version"]):
            with self.subTest(arguments=arguments), AdmissionFixture() as fixture:
                fixture.kill_socket_server()
                child = self.start_front(fixture, *arguments)
                output, errors = child.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(child.returncode, 0, errors)
                data = cast(dict[str, object], json.loads(output))
                self.assertEqual(data["argv"], arguments)
                self.assertIsNone(data["progress"])
                self.assertFalse(fixture.server.reservations)

    def test_cargo_that_does_not_fit_waits_until_the_first_cargo_releases(self) -> None:
        with AdmissionFixture() as fixture:
            write_memory_config(fixture.root / "build_admission.conf", **{"program_first_peak_gib.cargo": "4"})
            fixture.free(7 * GIB)
            with fixture.serving():
                first = self.start_front(fixture, "build")
                first_data = self.started(first)
                fixture.allow_next_start()
                second = self.start_front(fixture, "build")
                errors = cast(TextIO, second.stderr)
                self.assertTrue(select.select([errors], [], [], TEST_HANG_GUARD_SECS)[0],
                                "the second Cargo wrapper did not report its memory wait")
                self.assertIn("memory", errors.readline())
                with fixture.loop_turn():
                    self.assertEqual(len(fixture.server.reservations), 1)
                    self.assertEqual(len(fixture.server.waiters), 1)
                os.kill(int(str(first_data["pid"])), signal.SIGUSR1)
                first_output, first_errors = first.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(first.returncode, 0, first_output + first_errors)
                fixture.allow_next_start()
                second_data = self.started(second)
                os.kill(int(str(second_data["pid"])), signal.SIGUSR1)
                second_output, second_errors = second.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(second.returncode, 0, second_output + second_errors)
                with fixture.loop_turn():
                    self.assertFalse(fixture.server.reservations)
                    self.assertFalse(fixture.server.waiters)

    def test_cancelled_cargo_releases_and_records_a_failed_peak(self) -> None:
        with AdmissionFixture() as fixture, fixture.serving():
            child = self.start_front(fixture, "build")
            _ = self.started(child)
            self.supply_front_memory(fixture, child)
            child.terminate()
            output, errors = child.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(child.returncode, 143, output + errors)
            with fixture.loop_turn():
                self.assertFalse(fixture.server.reservations)
            row, = fixture.history()
            self.assertEqual((row["status"], row["outcome"]), (143, "killed"))

    def test_cargo_release_waits_until_a_surviving_descendant_stops(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.configure(program_sample_seconds=0.01, program_stop_seconds=0.2)
            with fixture.serving():
                child = self.start_front(fixture, "build", "--descendant")
                data = self.started(child)
                self.supply_front_memory(fixture, child)
                descendant = int(str(data["descendant"]))
                descriptor = os.pidfd_open(descendant)
                try:
                    self.assertFalse(select.select([descriptor], [], [], 0)[0])
                    with fixture.loop_turn():
                        self.assertEqual(len(fixture.server.reservations), 1)
                    os.kill(int(str(data["pid"])), signal.SIGUSR1)
                    try:
                        output, errors = child.communicate(timeout=TEST_HANG_GUARD_SECS)
                    except subprocess.TimeoutExpired:
                        os.kill(child.pid, signal.SIGUSR2)
                        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                        output, errors = child.communicate(timeout=TEST_HANG_GUARD_SECS)
                        self.fail("the cargo front did not finish descendant cleanup: " + output + errors)
                    self.assertEqual(child.returncode, 0, output + errors)
                    self.assertTrue(select.select([descriptor], [], [], 0)[0])
                    with fixture.loop_turn():
                        self.assertFalse(fixture.server.reservations)
                finally:
                    try:
                        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    finally:
                        os.close(descriptor)

    def test_cargo_reaps_orphans_before_exit_and_preserves_status(self) -> None:
        for status in (0, 37):
            with self.subTest(status=status), AdmissionFixture() as fixture, fixture.serving(), ExitStack() as cleanup:
                front = self.start_front(fixture, "build", str(status), cargo_script=FAKE_CARGO_WITH_ORPHANS)
                _ = cleanup.callback(self.stop_front, front)
                pids = cast(list[int], self.started(front)["orphans"])
                self.assertEqual(len(pids), 2)
                stream = cast(TextIO, front.stdin)
                descriptors: list[int] = []
                for pid in pids:
                    self.assertEqual(int(process_stat.process_fields(pid)[1]), front.pid)
                    descriptor = os.pidfd_open(pid)
                    _ = cleanup.callback(os.close, descriptor)
                    descriptors.append(descriptor)
                _ = stream.write("exit orphans\n")
                stream.flush()
                for descriptor in descriptors:
                    # A pidfd reports POLLHUP after the parent reaps the process.
                    poller = select.poll()
                    poller.register(descriptor, select.POLLHUP)
                    events = poller.poll(2000)
                    self.assertTrue(events and events[0][1] & select.POLLHUP,
                                    "an adopted child still belongs to the front while cargo runs")
                self.assertIsNone(front.poll())
                _ = stream.write("exit cargo\n")
                stream.flush()
                output, errors = front.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(front.returncode, status, output + errors)

    def test_cargo_reaps_an_ended_child_while_another_child_stops(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.configure(program_sample_seconds=0.01, program_stop_seconds=TEST_HANG_GUARD_SECS)
            with fixture.serving(), ExitStack() as cleanup:
                front = self.start_front(fixture, "build", cargo_script=FAKE_CARGO_WITH_CLEANUP_CHILDREN)
                ending = cast(int, self.started(front)["ending"])
                descriptor = os.pidfd_open(ending)
                _ = cleanup.callback(os.close, descriptor)
                stream = cast(TextIO, front.stdin)
                output = cast(TextIO, front.stdout)
                try:
                    _ = stream.write("exit cargo\n")
                    stream.flush()
                    self.assertTrue(select.select([output], [], [], TEST_HANG_GUARD_SECS)[0])
                    self.assertEqual(output.readline(), "cleanup started\n")
                    poller = select.poll()
                    poller.register(descriptor, select.POLLHUP)
                    events = poller.poll(3000)
                    self.assertTrue(events and events[0][1] & select.POLLHUP,
                                    "the ended child still belongs to the front during cleanup")
                    self.assertIsNone(front.poll())
                finally:
                    _ = stream.write("finish cleanup\n")
                    stream.flush()
                    words, errors = front.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(front.returncode, 37, words + errors)


class JobStartTests(unittest.TestCase):
    def test_job_start_is_the_start_of_the_runner_worker_ancestor(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            proc = Path(folder)
            write_process(proc, 50, parent=1, start="40", name="Runner.Listener")
            write_process(proc, 100, parent=50, start="12345", name="Runner.Worker")
            write_process(proc, 200, parent=100, start="12400", name="bash")
            write_process(proc, 300, parent=200, start="12500", name="a) (b c")
            self.assertEqual(ci_job_start.job_start(300, proc), 12345 / os.sysconf("SC_CLK_TCK"))

    def test_a_missing_parent_stat_means_no_job_start(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            proc = Path(folder)
            write_process(proc, 300, parent=200, start="12500", name="python3")
            self.assertIsNone(ci_job_start.job_start(300, proc))

    def test_a_parent_cycle_without_a_runner_worker_means_no_job_start(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            proc = Path(folder)
            write_process(proc, 200, parent=300, start="12400", name="bash")
            write_process(proc, 300, parent=200, start="12500", name="python3")
            self.assertIsNone(ci_job_start.job_start(300, proc))

    def test_no_runner_worker_ancestor_warns_only_in_a_github_job(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            proc = Path(folder) / "proc"
            write_process(proc, os.getpid(), parent=200, name="python3")
            write_process(proc, 200, parent=1, name="bash")
            write_process(proc, 1, parent=0, name="systemd")
            self.assertIsNone(ci_job_start.job_start(os.getpid(), proc))
            for actions, warning in (("", ""), ("true", "::warning::build queue: no readable Runner.Worker ancestor")):
                held = mock.Mock(side_effect=queue_place.QueuePlaceRefused("stopped by the test"))
                errors = io.StringIO()
                with self.subTest(actions=actions), mock.patch.object(ci_cargo_front, "PROC_ROOT", proc), \
                     mock.patch.object(queue_place, "held_reservation", held), \
                     mock.patch.dict(os.environ, {"GITHUB_ACTIONS": actions}), redirect_stderr(errors):
                    status = ci_cargo_front.run_cargo("cargo", ["build"], "", Path(folder))
                self.assertEqual(status, 1)
                held.assert_called_once()
                self.assertEqual(errors.getvalue().count("::warning::"), 1 if warning else 0, errors.getvalue())
                if warning:
                    self.assertTrue(errors.getvalue().startswith(warning), errors.getvalue())

    def test_queue_job_start_converts_boot_time_to_the_queue_clock(self) -> None:
        self.assertEqual(ci_job_start.queue_job_start(100.0, now=1_000_000.0, boot_now=400.0),
                         records.JobStart(999_700.0))
        self.assertEqual(ci_job_start.queue_job_start(None, now=1_000_000.0, boot_now=400.0), records.NO_JOB_START)

    def test_the_service_reader_puts_the_job_start_on_the_system_clock(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            proc = Path(folder)
            boot_start = time.clock_gettime(time.CLOCK_BOOTTIME) - 900
            worker_start = int(boot_start * os.sysconf("SC_CLK_TCK"))
            write_process(proc, 100, parent=1, start=str(worker_start), name="Runner.Worker")
            write_process(proc, 300, parent=100, start=str(worker_start + 1), name="python3")
            before = time.time()
            started = ci_job_start.read_queue_job_start(300, str(worker_start + 1), proc)
            assert isinstance(started, records.JobStart)
            self.assertAlmostEqual(started.started_at, before - 900, delta=2)
            self.assertEqual(ci_job_start.read_queue_job_start(100_000, "1", proc), records.NO_JOB_START)

    def test_a_reused_pid_gives_no_job_start(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            proc = Path(folder)
            write_process(proc, 100, parent=1, start="12345", name="Runner.Worker")
            write_process(proc, 300, parent=100, start="12500", name="python3")
            # The request process started at 12400, so pid 300 now belongs to another process.
            self.assertEqual(ci_job_start.read_queue_job_start(300, "12400", proc), records.NO_JOB_START)
            # A Runner.Worker that started after the process below it took a reused parent pid.
            write_process(proc, 100, parent=1, start="12600", name="Runner.Worker")
            self.assertIsNone(ci_job_start.job_start(300, proc))

    def test_a_parent_link_that_changes_between_reads_gives_no_job_start(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            proc = Path(folder)
            write_process(proc, 100, parent=1, start="12500", name="Runner.Worker")
            write_process(proc, 300, parent=100, start="12500", name="python3")
            real = process_stat.name_and_fields

            def reparent_after_parent_read(pid: int, root: Path) -> tuple[str, list[str]]:
                # pid 100 exits in the start tick of pid 300 and a new Runner.Worker takes pid 100.
                read = real(pid, root)
                if pid == 100:
                    write_process(proc, 300, parent=1, start="12500", name="python3")
                return read

            with mock.patch.object(process_stat, "name_and_fields", reparent_after_parent_read):
                self.assertIsNone(ci_job_start.job_start(300, proc))
            write_process(proc, 300, parent=100, start="12500", name="python3")
            self.assertEqual(ci_job_start.job_start(300, proc), 12500 / os.sysconf("SC_CLK_TCK"))

    def test_a_ci_step_reads_its_job_start_once_and_sends_it_on_the_queue_clock(self) -> None:
        class FixedClock:
            def now(self) -> float:
                return 1_000_000.0

        sent: list[wire.ServiceEstimateRequest] = []

        def refuse(request: wire.ServiceEstimateRequest) -> None:
            sent.append(request)
            raise queue_place.QueuePlaceRefused("stopped by the test")

        read = mock.Mock(return_value=100.0)
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(ci_cargo_front, "job_start", read), \
             mock.patch.object(admission_client, "CLOCK", FixedClock()), \
             mock.patch.object(time, "clock_gettime", return_value=400.0), \
             mock.patch.object(queue_place, "held_reservation", side_effect=refuse), \
             mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), redirect_stderr(io.StringIO()):
            self.assertEqual(ci_cargo_front.run_cargo("cargo", ["build"], "", Path(folder)), 1)
        read.assert_called_once()
        request, = sent
        self.assertEqual(request.since, 1_000_000.0)
        self.assertEqual(request.job_start, records.JobStart(999_700.0))


class GitHubRunTests(unittest.TestCase):
    def test_a_missing_or_malformed_value_gives_no_github_run(self) -> None:
        self.assertEqual(records.parse_github_run("hanallc/hana", "4242", "2"), records.GitHubRun("hanallc/hana", 4242, 2))
        for values in (("", "4242", "2"), ("hanallc/hana", "", "2"), ("hanallc/hana", "4242", ""),
                       ("hana", "4242", "2"), ("hanallc/hana/x", "4242", "2"), ("hanallc/hana\n", "4242", "2"),
                       ("hanallc/hana", "run", "2"), ("hanallc/hana", "-4", "2"), ("hanallc/hana", "4242", "0")):
            with self.subTest(values=values):
                self.assertEqual(records.parse_github_run(*values), records.GITHUB_RUN_NOT_RECORDED)


class RunnerHomeTests(unittest.TestCase):
    def test_service_estimate_wait_and_failed_release_need_no_client_config_or_history(self) -> None:
        with AdmissionFixture() as fixture:
            write_memory_config(fixture.root / "build_admission.conf", **{"program_first_peak_gib.cargo": "4"})
            _ = fixture.occupy_host()
            fixture.free(0)
            request = fixture.service_request()
            environment = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "lib/python_startup"),
                           "HOME": str(fixture.root / "runner-home"), "PYTHONDONTWRITEBYTECODE": "1"}
            with fixture.serving():
                child = subprocess.Popen([sys.executable, "-c", DENIED_HOME_CLIENT],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, env=environment, cwd=fixture.root)
                try:
                    if child.stdin is None or child.stdout is None:
                        self.fail("the runner client has no protocol pipes")
                    _ = child.stdin.write(wire.encode_request(request))
                    child.stdin.flush()
                    self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                    self.assertEqual(child.stdout.readline(), "WAIT\n")
                    with fixture.loop_turn():
                        self.assertIn(request.episode, fixture.server.waiters)
                        fixture.free(60 * GIB)
                        fixture.allow_next_start()
                        _ = fixture.server.run_pass()
                    output, errors = child.communicate(timeout=8)
                finally:
                    if child.poll() is None:
                        child.kill()
                    _ = child.wait(timeout=3)
            self.assertEqual(child.returncode, 0, errors)
            replies = [wire.parse_reply(line) for line in output.splitlines() if line != "WAIT"]
            grant, released = replies
            self.assertIsInstance(grant, wire.Admitted)
            if isinstance(grant, wire.Admitted):
                self.assertEqual(grant.need, 4 * GIB)
            self.assertEqual(released, wire.Ok())
            self.assertIn("waiting for memory", errors)
            self.assertIn("starting", errors)
            self.assertNotIn(request.episode, fixture.server.reservations)
            failed, = fixture.history()
            self.assertEqual(failed["status"], 137)


class CiJobItemTests(unittest.TestCase):
    def test_cargo_sends_the_item_of_the_ci_change_before_admission(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            environment = fixture_git_environment(root)
            _ = subprocess.run(["git", "init", "-q", str(root)], env=environment, check=True,
                               timeout=TEST_HANG_GUARD_SECS)
            commit = commit_repository(root, "Feature\n\nChange-Review-Item: L2467", allow_empty=True,
                                       env=environment)
            _ = commit_repository(root, "Other work (List 2468)", allow_empty=True, env=environment)
            held = mock.Mock(side_effect=queue_place.QueuePlaceRefused("stopped by the test"))
            with (mock.patch.dict(os.environ, {"GITHUB_SHA": commit, "GITHUB_ACTIONS": "true",
                                              admission_client.ITEM_ENV: "", admission_client.ITEM_SOURCE_ENV: ""}),
                  mock.patch.object(os, "getcwd", return_value=folder),
                  mock.patch.object(queue_place, "held_reservation", held),
                  redirect_stderr(io.StringIO())):
                self.assertEqual(ci_cargo_front.run_cargo("cargo", ["test"], "", root), 1)
            held.assert_called_once()
            request = cast(wire.ServiceEstimateRequest, held.call_args.args[0])
            self.assertEqual(request.item, records.ItemRecord("L2467", "SUBMITTED"))


class CiJobOrderTests(unittest.TestCase):
    def test_two_fitting_jobs_hold_reservations_at_the_same_time(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(24 * GIB)
            first, second = (fixture.request(need=8 * GIB) for _ in range(2))
            first_grant = only_admitted(fixture.server.handle_request(first))
            fixture.allow_next_start()
            second_grant = only_admitted(fixture.server.handle_request(second))
            self.assertNotEqual(first_grant.reservation, second_grant.reservation)
            self.assertEqual(set(fixture.server.reservations), {first.episode, second.episode})
            fixture.release(first_grant)
            self.assertEqual(set(fixture.server.reservations), {second.episode})
            fixture.release(second_grant)
            self.assertFalse(fixture.server.reservations)

    def test_jobs_that_do_not_fit_keep_arrival_order_until_each_release(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(14 * GIB)
            first, second, third = (fixture.request(need=8 * GIB) for _ in range(3))
            second = replace(second, since=first.since + 1)
            third = replace(third, since=first.since + 2)
            first_grant = only_admitted(fixture.server.handle_request(first))
            fixture.allow_next_start()
            second_wait, = fixture.server.handle_request(second)
            third_wait, = fixture.server.handle_request(third)
            self.assertIsInstance(second_wait, wire.Wait)
            self.assertIsInstance(third_wait, wire.Wait)
            self.assertEqual(fixture.queue_pids(), [second.owner.pid, third.owner.pid])
            fixture.release(first_grant)
            _ = fixture.run_pass()
            self.assertEqual(set(fixture.server.reservations), {second.episode})
            _ = fixture.run_pass()
            self.assertEqual(fixture.queue_pids(), [third.owner.pid])
            second_grant = only_admitted(fixture.server.handle_request(second))
            fixture.release(second_grant)
            fixture.allow_next_start()
            _ = fixture.run_pass()
            self.assertEqual(set(fixture.server.reservations), {third.episode})
            third_grant = only_admitted(fixture.server.handle_request(third))
            fixture.release(third_grant)
            self.assertFalse(fixture.server.reservations)
