"""A queued program owns one reservation from before launch through finalization."""
from __future__ import annotations

from scripts.lib import atomic_file, cancellation, process_start

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import errno
import functools
import io
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Unpack, cast
from unittest import mock

from scripts.build_queue import queue_place as queue, admission_client as client, admission_service as service, admission_protocol as wire
from scripts.build_queue.admission_test_support import AdmissionFixture
from scripts.build_queue.queue_fixture import write_process
from scripts.lib.process_group import send_process_group
from scripts.lib.process_start import process_exit_descriptor
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.build_queue import admission_records as records, step_estimator
from scripts.lint import memory_admit as gate

from scripts.buildlog import store

from scripts.lint.memory_test_support import commit_config_fixture, fake_memory_readings, gate_isolation_environment
from scripts.build_queue.queue_fixture import write_memory_config

MACOS: bool = sys.platform == "darwin"
GIB = records.GIB
CHILD = "import sys; data=sys.stdin.buffer.read(); sys.stdout.buffer.write(data); sys.exit(int(sys.argv[1]))"
LIFELINE_WAIT = "os.read(int(os.environ['QUEUE_TEST_LIFELINE']), 1)"
BLOCKING_CHILD = "import os,sys; print('ready', flush=True); " + LIFELINE_WAIT
PRIVATE_SLICE_PREFIX = "queueplacetest_"
TERM_RESISTANT_CHILD = ("import os,signal; signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM}); "
                        + "print('ready',flush=True); " + LIFELINE_WAIT)
DESCENDANT_CHILD = """
import os, signal, sys
read_fd, write_fd = os.pipe()
descendant = os.fork()
if descendant == 0:
    os.close(read_fd)
    if len(sys.argv) > 2 and sys.argv[2] == 'detach':
        os.setsid()
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    os.write(write_fd, b'ready')
    os.close(write_fd)
    os.read(int(os.environ["QUEUE_TEST_LIFELINE"]), 1)
    os._exit(0)
os.close(write_fd)
os.read(read_fd, 5)
os.close(read_fd)
print(descendant, flush=True)
if sys.argv[1] == 'exit':
    sys.exit(0)
os.read(int(os.environ["QUEUE_TEST_LIFELINE"]), 1)
"""
BEFORE_SCOPE_START = """
import os, sys
ready_fd, continue_fd = map(int, sys.argv[1:3])
os.write(ready_fd, str(os.getpid()).encode())
os.close(ready_fd)
resume = os.read(continue_fd, 1)
os.close(continue_fd)
if resume != b'G':
    sys.exit(98)
os.execvp(sys.argv[3], sys.argv[3:])
"""
UNSAMPLED_DESCENDANT = """
import os, signal, sys
fork_fd, exit_fd = map(int, sys.argv[1:3])
signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
print(os.getpid(), flush=True)
if os.read(fork_fd, 1) != b'F':
    sys.exit(98)
os.close(fork_fd)
ready_read, ready_write = os.pipe()
descendant = os.fork()
if descendant == 0:
    os.close(ready_read)
    os.close(exit_fd)
    os.setsid()
    os.write(ready_write, b'R')
    os.close(ready_write)
    os.read(int(os.environ["QUEUE_TEST_LIFELINE"]), 1)
    os._exit(0)
os.close(ready_write)
os.read(ready_read, 1)
os.close(ready_read)
print(descendant, flush=True)
if os.read(exit_fd, 1) != b'E':
    sys.exit(98)
os.close(exit_fd)
os._exit(0)
"""


def helper_lifeline_owner() -> None:
    """Start helpers with one pipe writer owned by this process."""
    read_fd, write_fd = os.pipe()
    os.environ["QUEUE_TEST_LIFELINE"] = str(read_fd)
    children: list[subprocess.Popen[bytes]] = []
    pids: list[int] = []
    for source, arguments in ((BLOCKING_CHILD, []), (TERM_RESISTANT_CHILD, []),
                              (DESCENDANT_CHILD, ["term", "group"]),
                              (DESCENDANT_CHILD, ["term", "detach"]),
                              (DESCENDANT_CHILD, ["exit", "detach"])):
        child = subprocess.Popen([sys.executable, "-c", source, *arguments],
                                 pass_fds=(read_fd,), stdout=subprocess.PIPE)
        children.append(child)
        assert child.stdout is not None
        if not select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)[0]:
            raise AssertionError("helper did not become ready")
        ready = cast(bytes, child.stdout.readline())
        if source in (BLOCKING_CHILD, TERM_RESISTANT_CHILD):
            pids.append(child.pid)
        else:
            pids.append(int(ready))
            if arguments[0] == "exit":
                _ = child.wait(timeout=3)
            else:
                pids.append(child.pid)
    fork_read, fork_write = os.pipe()
    exit_read, exit_write = os.pipe()
    child = subprocess.Popen([sys.executable, "-c", UNSAMPLED_DESCENDANT, str(fork_read), str(exit_read)],
                             pass_fds=(read_fd, fork_read, exit_read), stdout=subprocess.PIPE)
    children.append(child)
    assert child.stdout is not None
    _ = cast(bytes, child.stdout.readline())
    _ = os.write(fork_write, b"F")
    pids.append(int(cast(bytes, child.stdout.readline())))
    _ = os.write(exit_write, b"E")
    _ = child.wait(timeout=3)
    for descriptor in (fork_read, fork_write, exit_read, exit_write):
        os.close(descriptor)
    print(json.dumps(pids), flush=True)
    os.close(read_fd)
    # Keep the only writer open until the regression kills this process.
    _ = os.read(sys.stdin.fileno(), 1)
    os.close(write_fd)


class HelperLifelineTests(unittest.TestCase):
    def test_helpers_exit_after_the_test_process_is_killed(self) -> None:
        owner = subprocess.Popen([str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c",
            "from scripts.build_queue.test_queue_place import helper_lifeline_owner; helper_lifeline_owner()"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        pids: list[int] = []
        exit_watches = ExitStack()
        try:
            assert owner.stdout is not None
            self.assertTrue(select.select([owner.stdout], [], [], TEST_HANG_GUARD_SECS)[0], "helper owner did not become ready")
            pids = cast(list[int], json.loads(cast(bytes, owner.stdout.readline())))
            descriptors = [exit_watches.enter_context(process_exit_descriptor(pid)) for pid in pids]
            owner.kill()
            self.assertEqual(owner.wait(timeout=3), -signal.SIGKILL)
            pending = set(descriptors)
            deadline = time.monotonic() + 3
            while pending and (remaining := deadline - time.monotonic()) > 0:
                ready, _, _ = select.select(list(pending), [], [], remaining)
                pending.difference_update(ready)
            self.assertFalse(pending, "helpers survived the test process")
        finally:
            if owner.poll() is None:
                owner.kill()
            _ = owner.wait(timeout=3)
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    _ = os.waitpid(pid, 0)
                except ChildProcessError:
                    pass
            exit_watches.close()
            for stream in (owner.stdin, owner.stdout):
                if stream is not None:
                    stream.close()


def private_scope_start() -> None:
    """Use the real startup rule with a private kernel path at its input boundary."""
    private_slice, action, sidecar, holder, start, record, *argv = sys.argv[1:]
    if action != "--scope-start":
        raise AssertionError("the private scope wrapper received another action")
    cgroup_path = Path("/proc/self/cgroup")
    actual = cgroup_path.read_text()
    if not any(private_slice in Path(line[3:]).parts for line in actual.splitlines() if line.startswith("0::")):
        raise AssertionError("the program did not enter the private test slice")
    read_text = Path.read_text
    publish = atomic_file.atomic_sample

    def kernel_path(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if path == cgroup_path:
            return actual.replace("0::/", "0::/builds.slice/")
        return read_text(path, encoding=encoding, errors=errors)

    def publish_actual_path(path: Path, value: str) -> None:
        publish(path, value.replace("/sys/fs/cgroup/builds.slice/", "/sys/fs/cgroup/", 1))

    with mock.patch.object(Path, "read_text", new=kernel_path), \
         mock.patch.object(atomic_file, "atomic_sample", side_effect=publish_actual_path):
        queue.scope_start(Path(sidecar), int(holder), start, argv, record=Path(record))


def private_slice_name() -> str:
    """Name a private test slice after the test process that owns it."""
    return f"{PRIVATE_SLICE_PREFIX}{os.getpid()}_{time.monotonic_ns()}.slice"


@functools.cache
def stop_orphan_private_slices(
    owner_start: Callable[[int], process_start.ProcessStart] = process_start.host_process_start,
) -> None:
    """Stop empty private test slices whose owning test process has ended."""
    command = ["systemctl", "--user"]
    try:
        listed = subprocess.run([*command, "list-units", "--all", "--plain", "--no-legend",
                                 f"{PRIVATE_SLICE_PREFIX}*.slice"], capture_output=True, text=True, timeout=10, check=False)
        for unit in (line.split()[0] for line in listed.stdout.splitlines() if line.strip()):
            owner = unit.removeprefix(PRIVATE_SLICE_PREFIX).split("_", 1)[0]
            if not owner.isdigit() or not isinstance(owner_start(int(owner)), process_start.Gone):
                continue
            tasks = subprocess.run([*command, "show", "--property=TasksCurrent", "--value", unit],
                                   capture_output=True, text=True, timeout=10, check=False)
            if tasks.stdout.strip() == "0":
                _ = subprocess.run([*command, "stop", unit], capture_output=True, timeout=10, check=False)
    except subprocess.TimeoutExpired:
        return


class PrivateSliceSweepTests(unittest.TestCase):
    def test_sweep_stops_only_empty_slices_of_ended_test_processes(self) -> None:
        live, ended, unreadable = 10, 20, 30
        owners: dict[int, process_start.ProcessStart] = {
            live: process_start.Started("100"),
            ended: process_start.Gone(),
            unreadable: process_start.Unreadable("owner state unavailable"),
        }
        units = {f"{PRIVATE_SLICE_PREFIX}{ended}_1.slice": "0", f"{PRIVATE_SLICE_PREFIX}{ended}_2.slice": "1",
                 f"{PRIVATE_SLICE_PREFIX}{live}_3.slice": "0", f"{PRIVATE_SLICE_PREFIX}name_4.slice": "0",
                 f"{PRIVATE_SLICE_PREFIX}{unreadable}_5.slice": "0"}
        stopped: list[str] = []

        def systemctl(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            if argv[2] == "list-units":
                return subprocess.CompletedProcess(argv, 0, "".join(f"{unit} loaded active active\n" for unit in units))
            if argv[2] == "show":
                return subprocess.CompletedProcess(argv, 0, units[argv[-1]] + "\n")
            stopped.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, "")

        stop_orphan_private_slices.cache_clear()
        self.addCleanup(stop_orphan_private_slices.cache_clear)
        with mock.patch.object(subprocess, "run", side_effect=systemctl):
            stop_orphan_private_slices(owners.__getitem__)
        self.assertEqual(stopped, [f"{PRIVATE_SLICE_PREFIX}{ended}_1.slice"])


class QueuePlaceFixture(ExitStack):
    """Private config, ledger and memory files shared by all helper scenarios."""

    def __init__(self, *, private_slice: str = "") -> None:
        super().__init__()
        self.private_slice: str = private_slice or private_slice_name()
        self.enter_context(LauncherHangGuard("queue place fixture").protect())
        self.lifeline_read: int
        self.lifeline_write: int
        self.lifeline_read, self.lifeline_write = os.pipe()
        _ = self.callback(os.close, self.lifeline_read)
        _ = self.callback(os.close, self.lifeline_write)
        self.root: Path = Path(self.enter_context(tempfile.TemporaryDirectory(
            prefix="queue-place-test-", dir=os.environ.get("TMPDIR"))))
        self.log: Path = self.root / "log"
        self.proc: Path = self.root / "proc"
        self.proc.mkdir()
        self.config: Path = self.root / "build_admission.conf"
        # A short stop grace and sample interval: a test waits seconds on each with the live values.
        write_memory_config(self.config, program_stop_seconds="0.2", program_sample_seconds="0.1",
                            **{"program_first_peak_gib.rust-analyzer": "18"})
        self.enter_context(mock.patch.dict(os.environ, {
            **gate_isolation_environment(self.root), **fake_memory_readings(self.root),
            "LINT_CONFIG_FILE": str(self.config.with_name("lint.conf")), "BUILDLOG_DIR": str(self.log),
            "BUILDLOG_PROC": str(self.proc),
            "BUILDLOG_SCOPE": "0", "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
            "UNIT_SESSION_DIR": "", "UNIT_RUN_DIR": "", "CLAUDE_CODE_SESSION_ID": "queue-place-test",
            "QUEUE_TEST_LIFELINE": str(self.lifeline_read),
        }))
        self.admission: AdmissionFixture = self.enter_context(AdmissionFixture(root=self.root, skip_idle_spacing=True))
        self.admission.clock.epoch = time.time()
        _ = self.enter_context(self.admission.serving())
        self.children: list[subprocess.Popen[bytes]] = []
        self.complete_scoped_launch: bool = False
        self.supply_process(os.getpid(), 0, parent=1)
        spawn = subprocess.Popen

        def start(argv: list[str], **kwargs: Unpack[queue.PopenArguments]) -> subprocess.Popen[bytes]:
            if "--scope-start" in argv:
                index = argv.index("--scope-start") - 2
                argv = [*argv[:index], str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c",
                        "from scripts.build_queue.test_queue_place import private_scope_start; private_scope_start()",
                        self.private_slice, *argv[index + 2:]]
            read_only = Path(argv[0]).name in {"git", "ps", "sysctl"} or argv == ["/bin/sh", "-c", "exit 0"]
            if not read_only:
                kwargs["pass_fds"] = (*kwargs.get("pass_fds", ()), self.lifeline_read)
            child = spawn(argv, **kwargs)
            if read_only:
                return child
            self.children.append(child)
            self.supply_process(child.pid, GIB)
            if self.complete_scoped_launch and (argv[0] == "systemd-run" or "--program-start" in argv):
                _ = child.wait(timeout=TEST_HANG_GUARD_SECS)
            return child

        _ = self.enter_context(mock.patch.object(subprocess, "Popen", side_effect=start))
        _ = self.callback(self.stop_children)

    def use_private_scope(self) -> None:
        """Keep the real user manager outside the live build slice."""
        # A test process that ends without its cleanups leaves its slice; a later run stops it.
        stop_orphan_private_slices()
        prefix = ["systemd-run", "--user", "--scope", "--quiet", "--collect",
                  "--expand-environment=no", f"--slice={self.private_slice}", "--"]
        probe = subprocess.run([*prefix, "true"], capture_output=True, timeout=TEST_HANG_GUARD_SECS, check=False)
        if probe.returncode:
            raise unittest.SkipTest("the user manager cannot create a private test slice")
        _ = self.enter_context(mock.patch.object(queue, "probe_scope_prefix", return_value=prefix))
        holder_scope = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
                            if line.startswith("0::"))
        if self.private_slice not in Path(holder_scope).parts:
            _ = self.callback(subprocess.run, ["systemctl", "--user", "stop", self.private_slice],
                              capture_output=True, timeout=TEST_HANG_GUARD_SECS, check=False)

    @property
    def directory(self) -> Path:
        return gate.admission_dir(self.log)

    def supply_process(self, pid: int, used: int, *, parent: int | None = None) -> None:
        write_process(self.proc, pid, used, parent=os.getpid() if parent is None else parent,
                      start=records.process_start_time(pid) or "gone")

    def stop_children(self) -> None:
        for child in self.children:
            if child.poll() is None:
                child.kill()
            _ = child.wait(timeout=3)
            for stream in (child.stdin, child.stdout, child.stderr):
                if stream is not None:
                    stream.close()

    def reservation(self) -> tuple[Path, records.Reservation]:
        record, = self.admission.server.reservations.values()
        path, row = Path(record.path), service.reservation_row(record)
        if not row.get("reservation_id"):
            raise AssertionError("place has no finalization identity")
        return path, row

    def history(self) -> list[dict[str, object]]:
        path = self.directory / "anon_peaks.jsonl"
        return list(step_estimator.anonymous_history_rows(path))

    def seed(self, values: list[int], *, program: str = "rust-analyzer", host: str = "") -> None:
        with (self.directory / "anon_peaks.jsonl").open("a") as output:
            for value in values:
                _ = output.write(json.dumps({"step": program, "host": host or store.host_name(),
                    "anon_peak_bytes": value, "ended_at": datetime.now(UTC).isoformat()}) + "\n")

    def assert_cleaned(self, test: unittest.TestCase) -> None:
        test.assertFalse(self.admission.server.reservations)
        test.assertFalse(self.admission.server.waiters)
        for suffix in ("reservation", "waiting", "max", "wave"):
            test.assertEqual(list(self.directory.glob(f"*.{suffix}")), [], suffix)
        tripwire = Path(os.environ["BUILDLOG_LIVE_MEMORY_TRIPWIRE"])
        test.assertFalse(tripwire.exists() and tripwire.read_text(), "live memory tripwire fired")

    def assert_released(self, test: unittest.TestCase, reservation_id: str, *, status: int | None = None,
                        outcome: str | None = None) -> None:
        self.assert_cleaned(test)
        rows = [row for row in self.history() if row.get("reservation_id") == reservation_id]
        test.assertEqual(len(rows), 1, rows)
        if status is not None:
            test.assertEqual(rows[0].get("status"), status)
        if outcome is not None:
            test.assertEqual(rows[0].get("outcome"), outcome)

    def start_blocked(self, place: queue.QueuePlace) -> subprocess.Popen[bytes]:
        child = place.popen([sys.executable, "-c", BLOCKING_CHILD], stdout=subprocess.PIPE)
        assert child.stdout is not None
        if not select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)[0] or child.stdout.readline() != b"ready\n":
            raise AssertionError("short program never became ready")
        return child

    def supply_scope_memory(self, anon_bytes: int, file_bytes: int = 0) -> None:
        read_text = Path.read_text
        guard = gate.check_memory_reading
        readings = {"memory.stat": f"anon {anon_bytes}\nshmem 0\nfile {file_bytes}\ninactive_file 0\n",
                    "memory.current": str(anon_bytes + file_bytes), "memory.swap.current": "0"}

        def supplied_text(path: Path, *args: object, **kwargs: object) -> str:
            if path.is_relative_to("/sys/fs/cgroup") and path.name in readings:
                return readings[path.name]
            return read_text(path, *args, **kwargs)  # pyright: ignore[reportArgumentType]

        def membership_or_private_sample(path: Path) -> None:
            if path.is_relative_to("/sys/fs/cgroup") and (path.name in readings or path.name == "cgroup.procs"):
                return
            guard(path)

        _ = self.enter_context(mock.patch.object(Path, "read_text", autospec=True, side_effect=supplied_text))
        _ = self.enter_context(mock.patch.object(gate, "check_memory_reading", side_effect=membership_or_private_sample))


class QueuePlaceTests(unittest.TestCase):
    def test_fixture_removes_child_folders_after_exit_term_int_and_kill(self) -> None:
        source = """
from pathlib import Path
import sys
from scripts.build_queue.queue_place import queue_place
with queue_place('rust-analyzer', Path(sys.argv[1])) as place:
    print(place.sidecar.parent, flush=True)
    sys.stdin.buffer.read(1)
"""
        for ending in (0, signal.SIGTERM, signal.SIGINT, signal.SIGKILL):
            with self.subTest(ending=ending), tempfile.TemporaryDirectory(prefix="queue-caller-") as directory:
                caller = Path(directory)
                with mock.patch.dict(os.environ, {"TMPDIR": str(caller)}):
                    with QueuePlaceFixture() as fixture:
                        child = subprocess.Popen([sys.executable, "-c", source, str(fixture.root)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                        assert child.stdout is not None
                        self.assertTrue(select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                        folder = Path(cast(bytes, child.stdout.readline()).decode().strip())
                        self.assertTrue(folder.is_relative_to(fixture.admission.temporary))
                        self.assertTrue(folder.is_dir())
                        if ending:
                            child.send_signal(ending)
                        else:
                            assert child.stdin is not None
                            _ = child.stdin.write(b"G")
                            child.stdin.flush()
                        status = child.wait(timeout=TEST_HANG_GUARD_SECS)
                        self.assertEqual(status, -ending if ending in (signal.SIGTERM, signal.SIGKILL)
                                         else -signal.SIGINT if ending == signal.SIGINT else 0)
                        self.assertEqual(folder.exists(), ending in (signal.SIGTERM, signal.SIGKILL))
                        with queue.queue_place("rust-analyzer", fixture.root):
                            pass
                        self.assertFalse(folder.exists(), "the next start kept a dead holder's folder")
                    self.assertEqual(list(caller.iterdir()), [])

    def test_scope_sampler_uses_the_shared_anonymous_reader_and_skips_unavailable_use(self) -> None:
        from scripts.lint.memory_test_support import admission_configuration_fixture

        class SingleScopeSample(queue.QueuePlace):
            def sample_once(self) -> None:
                stopped = threading.Event()
                stopped.set()
                self._sample(queue.ScopedProgram(), stopped)

        with tempfile.TemporaryDirectory(prefix="scope-sample-test-") as directory:
            root = Path(directory)
            scope = root / "program.scope"
            scope.mkdir()
            _ = (scope / "memory.current").write_text(str(11 * GIB))
            _ = (scope / "memory.swap.current").write_text(str(2 * GIB))
            sidecar = root / "program.cgroup"
            _ = sidecar.write_text(str(scope) + "\n")
            for available in (True, False):
                with self.subTest(anonymous_available=available):
                    contents = f"file {7 * GIB}\ninactive_file {GIB}\n"
                    if available:
                        contents += f"anon {3 * GIB}\nshmem 0\n"
                    _ = (scope / "memory.stat").write_text(contents)
                    samples = root / str(available)
                    samples.mkdir()
                    place = SingleScopeSample(samples / "program", sidecar,
                                              configuration=admission_configuration_fixture())
                    with mock.patch.object(gate, "slice_working_set", wraps=gate.slice_working_set) as reader, \
                         mock.patch.object(place, "observe", wraps=place.observe) as observe:
                        place.sample_once()
                    reader.assert_called_once_with(scope)
                    if available:
                        observe.assert_called_once_with(3 * GIB, 3 * GIB)
                        self.assertEqual(place.peak_bytes, 3 * GIB)
                        self.assertEqual(int(place.path.with_suffix(".max").read_text()), 3 * GIB)
                    else:
                        observe.assert_not_called()
                        self.assertEqual(place.peak_bytes, 0)
                        self.assertEqual(list(samples.iterdir()), [])

    def test_program_admission_carries_the_unit_override(self) -> None:
        with QueuePlaceFixture() as fixture, mock.patch.dict(os.environ, {records.BUILDLOG_UNIT: "queue-unit"}):
            with queue.queue_place("rust-analyzer", fixture.root):
                _, row = fixture.reservation()
                self.assertIn("queue_waiter", row)
                assert "queue_waiter" in row
                waiter = row["queue_waiter"]
                self.assertEqual(waiter.get("unit"), "queue-unit")
                self.assertEqual(waiter.get("session_id"), records.waiter_identity("", "")["session_id"])

    def analyzer(self, fixture: QueuePlaceFixture, source: str) -> Path:
        executable = fixture.root / "rust-analyzer"
        _ = executable.write_text(f"#!{sys.executable}\n" + source)
        executable.chmod(0o755)
        return executable

    def test_version_probe_starts_without_admission(self) -> None:
        with QueuePlaceFixture() as fixture:
            executable = self.analyzer(fixture, "print('private analyzer version')\n")
            with fixture.admission.loop_turn():
                fixture.admission.free(0)
                older = fixture.admission.request(age=900)
                _ = fixture.admission.server.handle_request(older)
                self.assertTrue(fixture.admission.server.waiters)
                saved = fixture.admission.state_text()
            with mock.patch.object(client, "admit", side_effect=AssertionError("probe requested admission")), \
                 mock.patch.object(client, "release", side_effect=AssertionError("probe released admission")), \
                 mock.patch.object(queue, "probe_scope_prefix", side_effect=AssertionError("probe requested a scope")), \
                 mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "1"}):
                argv = [str(executable), "--version"]
                with queue.queue_place(argv, fixture.root) as place:
                    process = place.popen(argv, stdout=subprocess.PIPE)
                    output, _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(process.returncode, 0)
                    self.assertEqual(output, b"private analyzer version\n")
                    self.assertEqual(place.peak_bytes, 0)
                    self.assertFalse(place.path.with_suffix(".max").exists())
            self.assertEqual(fixture.admission.state_text(), saved)
            self.assertFalse(fixture.admission.server.reservations)
            self.assertEqual(fixture.history(), [])

    def test_probe_arguments_are_exact_and_read_from_configuration(self) -> None:
        with QueuePlaceFixture() as fixture:
            for argument in ("--version", "--help", "-V", "-h"):
                self.assertEqual(queue.program_purpose(["/tools/rust-analyzer", argument]), queue.ProgramPurpose.PROBE)
            for argv in (["rust-analyzer", "--version", "analysis-stats"],
                         ["rust-analyzer", "analysis-stats", "--help"],
                         ["rust-analyzer", "--version=other"], ["cargo", "--version"]):
                self.assertEqual(queue.program_purpose(argv), queue.ProgramPurpose.BATCH)
            write_memory_config(fixture.config, **{"program_probe_arguments.rust-analyzer": "--private-probe"})
            self.assertEqual(queue.program_purpose(["rust-analyzer", "--private-probe"]), queue.ProgramPurpose.PROBE)
            self.assertEqual(queue.program_purpose(["rust-analyzer", "--version"]), queue.ProgramPurpose.BATCH)
            self.assertEqual(queue.program_purpose(["rust-analyzer"]), queue.ProgramPurpose.EDITOR_SERVER)
            self.assertEqual(queue.program_purpose(["rust-analyzer"], batch=True), queue.ProgramPurpose.BATCH)
            with self.assertRaisesRegex(queue.QueuePlaceRefused, "empty"):
                _ = queue.program_purpose([])

    def test_editor_server_starts_while_builds_wait(self) -> None:
        scoped = not MACOS
        with QueuePlaceFixture() as fixture, ExitStack() as exit_watches:
            if scoped:
                fixture.use_private_scope()
                fixture.supply_scope_memory(2 * GIB)
            with fixture.admission.loop_turn():
                fixture.admission.free(0)
                older = fixture.admission.request(age=900)
                _ = fixture.admission.server.handle_request(older)
                self.assertTrue(fixture.admission.server.waiters)
                _ = (fixture.root / "pressure").write_text(
                    "some avg10=50.0 avg60=50.0 avg300=50.0 total=1\n"
                    + "full avg10=50.0 avg60=50.0 avg300=50.0 total=1\n")
                # Editor startup does not require a configured fallback.
                write_memory_config(fixture.config, **{"program_first_peak_gib.rust-analyzer": None})
            executable = self.analyzer(fixture, BLOCKING_CHILD)
            argv = [str(executable)]
            with mock.patch.object(client, "admit", side_effect=AssertionError("editor joined the FIFO")), \
                 mock.patch.object(client, "release", side_effect=AssertionError("editor released a reservation")), \
                 mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "1" if scoped else "0"}):
                with queue.queue_place(argv, fixture.root) as place:
                    child = place.popen(argv, stdout=subprocess.PIPE)
                    assert child.stdout is not None
                    self.assertTrue(select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)[0], "editor did not start")
                    self.assertEqual(child.stdout.readline(), b"ready\n")
                    scope = Path(place.sidecar.read_text().strip())
                    descriptor = -1
                    if scoped:
                        self.assertIn(child.pid, gate.scope_members(scope))
                    else:
                        descriptor = exit_watches.enter_context(process_exit_descriptor(child.pid))
                        self.assertFalse(select.select([descriptor], [], [], 0)[0])
                    self.assertFalse(fixture.admission.server.reservations)
                    place.observe(2 * GIB, 2 * GIB)
                    self.assertEqual(place.peak_bytes, 2 * GIB)
            self.assertIsNotNone(child.poll())
            if scoped:
                self.assertEqual(gate.scope_members(scope), set())
            else:
                self.assertTrue(select.select([descriptor], [], [], 0)[0])
            self.assertEqual(fixture.history(), [])

    def test_probe_history_does_not_size_server(self) -> None:
        with QueuePlaceFixture() as fixture:
            executable = self.analyzer(fixture, "print('probe')\n")
            fixture.seed([4 * GIB] * 5)
            history = fixture.history()
            argv = [str(executable), "--version"]
            with queue.queue_place(argv, fixture.root) as place:
                process = place.popen(argv, stdout=subprocess.DEVNULL)
                self.assertEqual(process.wait(timeout=2), 0)
            self.assertEqual(fixture.history(), history)
            with mock.patch.object(step_estimator, "program_peak_estimate", side_effect=AssertionError("editor sized from history")):
                with queue.queue_place([str(executable)], fixture.root) as place:
                    self.assertEqual(place.purpose, queue.ProgramPurpose.EDITOR_SERVER)
                    self.assertFalse(fixture.admission.server.reservations)
            with queue.queue_place([str(executable), "analysis-stats"], fixture.root) as place:
                _, row = fixture.reservation()
                self.assertEqual(row["need"], 4 * GIB)
                self.assertEqual(place.arguments, (str(executable), "analysis-stats"))

    def test_batch_admission_receives_the_complete_command(self) -> None:
        with QueuePlaceFixture() as fixture:
            argv = ["rust-analyzer", "analysis-stats", ".", "--no-sysroot"]
            with mock.patch.object(client, "step_request", wraps=client.step_request) as requests:
                with queue.queue_place(argv, fixture.root) as place:
                    _, row = fixture.reservation()
                    self.assertEqual(row["need"], 18 * GIB)
                    self.assertEqual(place.purpose, queue.ProgramPurpose.BATCH)
                    with self.assertRaisesRegex(queue.QueuePlaceRefused, "arguments changed"):
                        _ = place.popen(["rust-analyzer", "--version"])
            self.assertTrue(requests.call_args_list)
            self.assertTrue(all(call.args[0] == argv for call in requests.call_args_list))

    def test_cargo_command_sizes_from_its_step_history(self) -> None:
        with QueuePlaceFixture() as fixture:
            argv = ["/tools/cargo", "check", "--workspace"]
            with mock.patch.object(step_estimator, "program_peak_estimate",
                                   side_effect=AssertionError("cargo sized from program history")), \
                 mock.patch.object(client, "step_request", wraps=client.step_request) as requests:
                with queue.queue_place(argv, fixture.root) as place:
                    _, row = fixture.reservation()
                    self.assertEqual((row["step"], row["need"]), ("check", 12 * GIB))
                    self.assertEqual(place.purpose, queue.ProgramPurpose.BATCH)
            self.assertTrue(requests.call_args_list)
            self.assertTrue(all(call.args[0] == argv and call.args[6] is records.INFER_FROM_ARGV
                                for call in requests.call_args_list))

    def require_transient_scope(self) -> None:
        if not Path("/sys/fs/cgroup/cgroup.controllers").exists():
            reason = "transient scope test needs cgroup v2 (not available on the Mac)"
            print(reason, file=sys.stderr)
            self.skipTest(reason)
        with AdmissionFixture() as support:
            _, _, stop = support.transient_scope()
            stop()

    def test_scope_cleanup_and_release_finish_after_configuration_becomes_unusable(self) -> None:
        scoped = not MACOS
        with QueuePlaceFixture() as fixture, ExitStack() as exit_watches:
            if scoped:
                fixture.use_private_scope()
                fixture.supply_scope_memory(2 * GIB)
            with mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "1" if scoped else "0"}), \
                    mock.patch.object(queue, "in_builds_slice", return_value=False):
                with queue.queue_place("rust-analyzer", fixture.root) as place:
                    child = fixture.start_blocked(place)
                    sidecar = place.sidecar
                    scope = Path(sidecar.read_text().strip())
                    descriptor = -1
                    if scoped:
                        self.assertIn(child.pid, gate.scope_members(scope))
                    else:
                        descriptor = exit_watches.enter_context(process_exit_descriptor(child.pid))
                        self.assertFalse(select.select([descriptor], [], [], 0)[0])
                    write_memory_config(fixture.config, program_stop_seconds="invalid")
            self.assertIsNotNone(child.poll())
            if scoped:
                self.assertEqual(gate.scope_members(scope), set())
            else:
                self.assertTrue(select.select([descriptor], [], [], 0)[0])
            fixture.assert_cleaned(self)
            self.assertFalse(sidecar.exists())

    def test_failed_scope_probe_refuses_before_starting_a_program(self) -> None:
        failures = (FileNotFoundError("systemd-run is unavailable"),
                    subprocess.TimeoutExpired("systemd-run", 10),
                    subprocess.CompletedProcess[bytes](["systemd-run"], 1, stdout=b"", stderr=b""))
        run = cast(Callable[..., subprocess.CompletedProcess[bytes] | subprocess.CompletedProcess[str]],
                   subprocess.run)
        for failure in failures:
            def run_probe(argv: list[str], **options: object) -> subprocess.CompletedProcess[bytes] | subprocess.CompletedProcess[str]:
                if argv[0] != "systemd-run":
                    return run(argv, **options)
                if isinstance(failure, subprocess.CompletedProcess):
                    return failure
                raise failure

            with self.subTest(failure=failure), mock.patch.object(subprocess, "run", new=run_probe):
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(queue.probe_scope_prefix(), [])
                self.assertIn("probe failed", output.getvalue())
                if not MACOS:
                    self.assert_required_scope_refuses_start()

        if MACOS:
            with self.subTest(failure="Mac scope request"), mock.patch.object(
                queue, "probe_scope_prefix", side_effect=AssertionError("Mac launch probed systemd-run"),
            ):
                self.assert_required_scope_refuses_start()

    def assert_required_scope_refuses_start(self) -> None:
        with QueuePlaceFixture() as fixture:
            marker = fixture.root / "program-ran"
            with mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "1"}), redirect_stderr(io.StringIO()):
                with queue.queue_place("rust-analyzer", fixture.root) as place:
                    with self.assertRaisesRegex(queue.QueuePlaceRefused, "requires a memory scope"):
                        _ = place.popen([sys.executable, "-c",
                            "from pathlib import Path; import sys; Path(sys.argv[1]).touch()", str(marker)])
                    self.assertFalse(marker.exists(), "the refused program executed")
                    self.assertEqual(fixture.children, [], "the failed probe still started a program")
                    _ = fixture.reservation()
            fixture.assert_cleaned(self)
            self.assertEqual(fixture.history(), [], "the refused program recorded a measured peak")

    def test_nested_scope_stops_an_unsampled_setsid_descendant_before_release(self) -> None:
        self.assert_nested_scope_cleanup(fork_during_scope_read=False)

    def test_scope_empties_before_release_when_a_parent_forks_during_cleanup(self) -> None:
        self.assert_nested_scope_cleanup(fork_during_scope_read=True)

    def assert_nested_scope_cleanup(self, *, fork_during_scope_read: bool) -> None:
        if MACOS:
            self.assert_nested_scope_stops_unsampled_descendant(
                fork_during_scope_read=fork_during_scope_read, private_slice="")
            return
        self.require_transient_scope()
        private_slice = private_slice_name()
        unit = f"queue-place-holder-{os.getpid()}-{time.monotonic_ns()}.scope"
        command = ["systemd-run", "--user", "--scope", "--quiet", "--collect",
                   "--expand-environment=no", f"--slice={private_slice}", f"--unit={unit}", "--",
                   str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", "from scripts.build_queue.test_queue_place import QueuePlaceTests; "
                   + "QueuePlaceTests().assert_nested_scope_stops_unsampled_descendant("
                   + f"fork_during_scope_read={fork_during_scope_read!r}, private_slice={private_slice!r})"]
        try:
            result = subprocess.run(command, capture_output=True, timeout=TEST_HANG_GUARD_SECS, check=False,
                                    cwd=Path(__file__).resolve().parents[2])
            self.assertEqual(result.returncode, 0, result.stdout.decode() + result.stderr.decode())
        finally:
            _ = subprocess.run(["systemctl", "--user", "stop", unit, private_slice],
                               capture_output=True, timeout=3, check=False)

    def assert_nested_scope_stops_unsampled_descendant(self, *, fork_during_scope_read: bool = False,
                                                      private_slice: str) -> None:
        scoped = not MACOS
        holder_scope = ""
        if scoped:
            holder_scope = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
                                if line.startswith("0::"))
            self.assertIn(private_slice, Path(holder_scope).parts, "the holder did not enter its private test slice")
        with QueuePlaceFixture(private_slice=private_slice) as fixture, ExitStack() as exit_watches:
            if scoped:
                fixture.use_private_scope()
                fixture.supply_scope_memory(3 * GIB)
            write_memory_config(fixture.config, program_stop_seconds="0.1",
                                **{"program_first_peak_gib.rust-analyzer": "18"})
            sampler_started = threading.Event()
            fork_read, fork_write = os.pipe()
            exit_read, exit_write = os.pipe()
            leader_descriptor = -1
            descendant_descriptor = -1
            descendant = 0
            scope_name = ""
            raced_scope_read = False
            cleanup_scans = 0
            release = client.release
            read_text = Path.read_text

            def hold_sampler(_tracking: object, stopped: threading.Event) -> None:
                sampler_started.set()
                if not stopped.wait(TEST_HANG_GUARD_SECS):
                    raise AssertionError("the sampler barrier exceeded its test deadline")

            def release_after_descendant_exit(path: str, status: int, configuration: records.MemoryConfig | wire.CleanupTiming) -> None:
                if fork_during_scope_read:
                    if scoped:
                        self.assertTrue(raced_scope_read, "cleanup did not read the scope before release")
                        scope_pids = {int(pid) for procs in Path(scope_name).rglob("cgroup.procs")
                                      for pid in read_text(procs).split()}
                        self.assertFalse(scope_pids, "the reservation ended while the scope held a process")
                    else:
                        self.assertGreaterEqual(cleanup_scans, 2, "cleanup did not scan again before release")
                if descendant_descriptor >= 0:
                    self.assertTrue(select.select([descendant_descriptor], [], [], 0)[0],
                                    "the reservation ended while its detached descendant still ran")
                _ = release(path, status, configuration)

            def fork_and_exit() -> None:
                nonlocal descendant, descendant_descriptor
                assert child.stdout is not None
                _ = os.write(fork_write, b"F")
                self.assertTrue(select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                descendant = int(cast(bytes, child.stdout.readline()))
                descendant_descriptor = exit_watches.enter_context(process_exit_descriptor(descendant))
                self.assertEqual(os.getsid(descendant), descendant)
                self.assertNotEqual(os.getpgid(descendant), leader)
                _ = os.write(exit_write, b"E")
                self.assertTrue(select.select([leader_descriptor], [], [], 3)[0],
                                "the parent did not exit before the first sample")
                self.assertFalse(select.select([descendant_descriptor], [], [], 0)[0])

            def fork_after_scope_snapshot(path: Path, encoding: str | None = None,
                                          errors: str | None = None) -> str:
                nonlocal raced_scope_read
                snapshot = read_text(path, encoding=encoding, errors=errors)
                if path == Path(scope_name) / "cgroup.procs" and not raced_scope_read:
                    raced_scope_read = True
                    self.assertIn(str(leader), snapshot.split(), "the snapshot did not contain the parent")
                    fork_and_exit()
                    self.assertEqual(child.wait(timeout=3), 0, "the leader did not preserve its exit status")
                    self.assertNotIn(str(descendant), snapshot.split(), "the snapshot already contained the child")
                    self.assertIsNone(records.process_start_time(leader), "the parent still had a process identity")
                return snapshot

            read_process_rows = process_start.darwin_process_rows
            stop_marked_processes = process_start.stop_darwin_marked_processes

            def fork_after_process_snapshot() -> list[process_start.DarwinProcessRow]:
                nonlocal cleanup_scans
                rows = read_process_rows()
                if threading.current_thread() is not threading.main_thread():
                    return rows
                cleanup_scans += 1
                if cleanup_scans == 1:
                    self.assertIn(leader, {row.pid for row in rows})
                    fork_and_exit()
                    self.assertEqual(child.wait(timeout=3), 0)
                    self.assertNotIn(descendant, {row.pid for row in rows})
                    self.assertIsInstance(process_start.host_process_start(leader), process_start.Gone)
                return rows

            def stop_after_fork(variable: str, owner: str, timeout: float, *,
                                leader: process_start.DarwinProcessIdentity | process_start.NoDarwinJobLeader) -> None:
                with mock.patch.object(process_start, "darwin_process_rows", new=fork_after_process_snapshot):
                    stop_marked_processes(variable, owner, timeout, leader=leader)

            try:
                with mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "1" if scoped else "0"}), \
                     mock.patch.object(queue.QueuePlace, "_sample", side_effect=hold_sampler), \
                     mock.patch.object(client, "release", side_effect=release_after_descendant_exit) as released:
                    with queue.queue_place("rust-analyzer", fixture.root) as place:
                        child = place.popen([sys.executable, "-c", UNSAMPLED_DESCENDANT,
                                             str(fork_read), str(exit_read)],
                                            pass_fds=(fork_read, exit_read), stdout=subprocess.PIPE)
                        self.assertTrue(sampler_started.wait(TEST_HANG_GUARD_SECS), "the sampler never reached its barrier")
                        assert child.stdout is not None
                        self.assertTrue(select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                        leader = int(cast(bytes, child.stdout.readline()))
                        leader_descriptor = exit_watches.enter_context(process_exit_descriptor(leader))
                        _, row = fixture.reservation()
                        scope_name = Path(row["sidecar"]).read_text().strip()
                        directory = Path(scope_name)
                        if scoped:
                            self.assertTrue(directory.is_relative_to("/sys/fs/cgroup"))
                            self.assertIn(fixture.private_slice, Path(scope_name).parts)
                            self.assertNotEqual(directory, Path("/sys/fs/cgroup") / holder_scope.lstrip("/"))
                            scope_pids = {int(pid) for path in directory.rglob("cgroup.procs")
                                          for pid in path.read_text().split()}
                            self.assertIn(leader, scope_pids)
                        else:
                            saved_path, = queue.program_starts().glob("*.json")
                            saved = wire.parse_record(saved_path.read_text(), queue.ProgramStart)
                            self.assertEqual(saved.program.pid, leader)
                            assert isinstance(saved.native_leader, queue.MacProgramLeader)
                            self.assertEqual(saved.native_leader.identity.unique_id,
                                             process_start.darwin_process_identity(leader).unique_id)
                        if not fork_during_scope_read:
                            fork_and_exit()
                            if scoped:
                                self.assertIn(str(descendant), (directory / "cgroup.procs").read_text().split())
                        self.assertFalse(place.path.with_suffix(".max").exists(), "a sample escaped the barrier")
                        if scoped:
                            memory = gate.reservation_memory(place.path, row, datetime.now(UTC),
                                gate.process_table(fixture.proc), fixture.proc, records.read_memory_config().policy)
                            self.assertIsInstance(memory, records.MeasuredMemory)
                            assert isinstance(memory, records.MeasuredMemory)
                            self.assertEqual(memory.bytes, 3 * GIB)
                        place.observe(3 * GIB, 3 * GIB)
                        reservation_id = str(row.get("reservation_id", ""))
                        if fork_during_scope_read:
                            if scoped:
                                _ = fixture.enter_context(mock.patch.object(Path, "read_text",
                                    new=fork_after_scope_snapshot))
                            else:
                                _ = fixture.enter_context(mock.patch.object(process_start, "stop_darwin_marked_processes",
                                    new=stop_after_fork))
                    released.assert_called_once()
                fixture.assert_released(self, reservation_id)
            finally:
                for descriptor in (fork_read, fork_write, exit_read, exit_write):
                    os.close(descriptor)
                if descendant:
                    try:
                        os.kill(descendant, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if scope_name:
                    _ = subprocess.run(["systemctl", "--user", "stop", Path(scope_name).name],
                                       capture_output=True, timeout=3, check=False)

    def test_normal_exit_records_the_exit_code_and_one_peak(self) -> None:
        rows = [(0, "clean", False), (7, "clean", False), (0, "permission", True),
                (7, "permission", True), (7, "wide exit code", True), (0, "invalid exit kind", True)]
        if MACOS:
            rows.extend(((7, "unreadable", False), (7, "clean", True), (7, "unreadable", True),
                         (0, "recycled pid", True), (0, "missing record", True)))
        with QueuePlaceFixture() as fixture:
            for status, cleanup, unreaped in rows:
                with self.subTest(status=status, cleanup=cleanup, unreaped=unreaped), \
                        ExitStack() as patches:
                    def check_child_before_reap() -> None:
                        self.assertIsNone(child.returncode)
                        self.assertTrue(process_start.wait_for_child_exit(child.pid, block=False))

                    before_reap = mock.Mock(wraps=check_child_before_reap)
                    replacement: subprocess.Popen[bytes] | None = None
                    with ExitStack() as outcome:
                        if cleanup == "unreadable":
                            _ = outcome.enter_context(self.assertRaisesRegex(queue.QueuePlaceRefused, "unreadable descendant"))
                        elif cleanup == "permission":
                            _ = outcome.enter_context(self.assertRaisesRegex(PermissionError, "program cleanup denied"))
                        elif cleanup == "missing record":
                            _ = outcome.enter_context(self.assertRaisesRegex(queue.QueuePlaceRefused, "missing program record"))
                        elif cleanup == "invalid exit kind":
                            _ = outcome.enter_context(self.assertRaisesRegex(OSError, "unexpected termination kind"))
                        with queue.queue_place("rust-analyzer", fixture.root) as place:
                            child = place.popen([sys.executable, "-c", CHILD, str(status)],
                                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                            payload = b"queued protocol\x00\xff"
                            if unreaped:
                                assert child.stdin is not None and child.stdout is not None
                                with process_exit_descriptor(child.pid) as descriptor:
                                    _ = child.stdin.write(payload)
                                    child.stdin.close()
                                    self.assertTrue(select.select([descriptor], [], [], TEST_HANG_GUARD_SECS)[0])
                                self.assertTrue(process_start.wait_for_child_exit(child.pid))
                                output = cast(bytes, child.stdout.read())
                                place.before_reap = before_reap
                            else:
                                output, _ = child.communicate(payload, timeout=3)
                            self.assertEqual(output, b"queued protocol\x00\xff")
                            _, row = fixture.reservation()
                            place.observe(GIB, GIB)
                            reservation_id = str(row.get("reservation_id", ""))
                            assert isinstance(place.program, queue.StartedProgram)
                            program = place.program
                            published = program.record.read_bytes()
                            waited = patches.enter_context(mock.patch.object(child, "wait", wraps=child.wait))
                            if cleanup == "unreadable":
                                _ = patches.enter_context(mock.patch.object(process_start, "stop_darwin_marked_processes",
                                    side_effect=process_start.DarwinCleanupUnreadable("unreadable descendant")))
                            elif cleanup == "permission":
                                _ = patches.enter_context(mock.patch.object(queue.QueuePlace, "_stop_program",
                                    side_effect=PermissionError("program cleanup denied")))
                            elif cleanup == "missing record":
                                program.record.unlink()
                            elif cleanup in ("wide exit code", "invalid exit kind"):
                                waitid = os.waitid
                                changed_result = False

                                def change_exit_result(id_type: int, pid: int, options: int) -> os.waitid_result | None:
                                    nonlocal changed_result
                                    result = waitid(id_type, pid, options)
                                    if pid == child.pid and result is not None and not changed_result:
                                        changed_result = True
                                        code = os.CLD_STOPPED if cleanup == "invalid exit kind" else result.si_code
                                        status_value = 0x100 | result.si_status
                                        return os.waitid_result((result.si_pid, result.si_uid, result.si_signo,
                                                                 status_value, code))
                                    return result

                                _ = patches.enter_context(mock.patch.object(os, "waitid", new=change_exit_result))
                            elif cleanup == "recycled pid":
                                replacement = subprocess.Popen([sys.executable, "-c", BLOCKING_CHILD],
                                    stdout=subprocess.PIPE, start_new_session=True)
                                assert replacement.stdout is not None
                                self.assertTrue(select.select([replacement.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                                self.assertEqual(replacement.stdout.readline(), b"ready\n")
                                start = records.process_start_time(replacement.pid)
                                assert start is not None
                                members = queue.program_members

                                def stale_sample(tree: queue.ProgramTree, sidecar: Path) -> dict[int, str]:
                                    if threading.current_thread() is threading.main_thread():
                                        assert replacement is not None and start is not None
                                        return {replacement.pid: start}
                                    return members(tree, sidecar)

                                _ = patches.enter_context(mock.patch.object(queue, "program_members", new=stale_sample))
                    waited.assert_called_once_with(timeout=queue.TERMINATION_WAIT_SECONDS)
                    if unreaped:
                        before_reap.assert_called_once_with()
                        self.assertEqual(child.returncode, status)
                        with self.assertRaises(ChildProcessError):
                            _ = os.waitpid(child.pid, os.WNOHANG)
                    if replacement is not None:
                        self.assertIsNone(replacement.poll(), "cleanup signaled an unrelated replacement")
                    self.assertTrue(program.stopped.is_set())
                    assert isinstance(program.sampler, threading.Thread)
                    self.assertFalse(program.sampler.is_alive())
                    if cleanup in ("unreadable", "permission", "invalid exit kind"):
                        self.assertEqual(program.record.read_bytes(), published)
                        if not MACOS:
                            program.record.unlink()
                    failed_cleanup = cleanup in ("permission", "missing record", "invalid exit kind")
                    expected_status = status or int(failed_cleanup)
                    self.assertEqual(place.status, expected_status)
                    fixture.assert_released(self, reservation_id, status=expected_status)

    def test_exception_after_a_successful_program_still_releases_with_failure(self) -> None:
        with QueuePlaceFixture() as fixture:
            places: list[queue.QueuePlace] = []
            reservation_id = ""
            with self.assertRaisesRegex(RuntimeError, "holder failed"):
                with queue.queue_place("rust-analyzer", fixture.root) as place:
                    places.append(place)
                    child = place.popen([sys.executable, "-c", "pass"])
                    self.assertEqual(child.wait(timeout=3), 0)
                    _, row = fixture.reservation()
                    reservation_id = str(row.get("reservation_id", ""))
                    place.observe(GIB, GIB)
                    raise RuntimeError("holder failed")
            self.assertEqual(places[0].status, 1)
            fixture.assert_released(self, reservation_id, status=1)

    def test_sampler_start_failure_stops_and_reaps_the_program_before_release(self) -> None:
        with QueuePlaceFixture() as fixture, mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "0"}):
            release = client.release

            def release_after_reaping(path: str, status: int, configuration: records.MemoryConfig | wire.CleanupTiming) -> None:
                self.assertEqual(len(fixture.children), 1)
                child = fixture.children[0]
                self.assertIsNotNone(child.returncode)
                with self.assertRaises(ChildProcessError):
                    _ = os.waitpid(child.pid, os.WNOHANG)
                _ = release(path, status, configuration)

            with mock.patch.object(client, "release", side_effect=release_after_reaping) as released:
                with queue.queue_place("rust-analyzer", fixture.root) as place:
                    with self.assertRaisesRegex(RuntimeError, "sampler start failed"), \
                            mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("sampler start failed")):
                        _ = place.popen([sys.executable, "-c", BLOCKING_CHILD], stdout=subprocess.PIPE)
            released.assert_called_once()
            self.assertIsInstance(place.program, queue.StartedProgram)
            self.assertEqual(place.status, 1)
            fixture.assert_cleaned(self)

    def test_running_program_is_stopped_before_its_place_is_released(self) -> None:
        for observation_fails in (False, True):
            with self.subTest(observation_fails=observation_fails), QueuePlaceFixture() as fixture, ExitStack() as patches:
                write_memory_config(fixture.config, program_stop_seconds="0.1", program_sample_seconds="0.02",
                                    **{"program_first_peak_gib.rust-analyzer": "18"})
                release = client.release
                denied = mock.Mock(side_effect=PermissionError("exit observation denied"))

                def release_after_stop(path: str, status: int, configuration: records.MemoryConfig | wire.CleanupTiming) -> None:
                    self.assertIsNotNone(child.poll(), "reservation released while its program still ran")
                    _ = release(path, status, configuration)
                with mock.patch.object(client, "release", side_effect=release_after_stop) as released, ExitStack() as outcome:
                    if observation_fails:
                        _ = outcome.enter_context(self.assertRaisesRegex(PermissionError, "exit observation denied"))
                    with queue.queue_place("rust-analyzer", fixture.root) as place:
                        source = TERM_RESISTANT_CHILD if observation_fails else BLOCKING_CHILD
                        child = place.popen([sys.executable, "-c", source], stdout=subprocess.PIPE)
                        assert child.stdout is not None
                        self.assertTrue(select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                        self.assertEqual(child.stdout.readline(), b"ready\n")
                        _, row = fixture.reservation()
                        reservation_id = str(row.get("reservation_id", ""))
                        place.observe(GIB, GIB)
                        self.assertIsNone(child.poll())
                        self.assertFalse(released.called)
                        if observation_fails:
                            place.before_reap = lambda: None
                            wait = child.wait

                            def bounded_wait(timeout: float | None = None) -> int:
                                assert timeout is not None
                                self.assertGreater(timeout, 0)
                                return wait(timeout=timeout)

                            _ = patches.enter_context(mock.patch.object(child, "wait", new=bounded_wait))
                            _ = patches.enter_context(mock.patch.object(os, "waitid", new=denied))
                self.assertIsNotNone(child.poll())
                self.assertTrue(released.called)
                if observation_fails:
                    denied.assert_called_once()
                    self.assertEqual(child.returncode, -signal.SIGKILL)
                    with self.assertRaises(ChildProcessError):
                        _ = os.waitpid(child.pid, os.WNOHANG)
                fixture.assert_released(self, reservation_id)

    def test_term_resistant_program_is_killed_before_release(self) -> None:
        with QueuePlaceFixture() as fixture:
            with queue.queue_place("rust-analyzer", fixture.root) as place:
                child = place.popen([sys.executable, "-c",
                    TERM_RESISTANT_CHILD],
                    stdout=subprocess.PIPE)
                assert child.stdout is not None
                self.assertTrue(select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                self.assertEqual(child.stdout.readline(), b"ready\n")
                _, row = fixture.reservation()
                reservation_id = str(row.get("reservation_id", ""))
                place.observe(GIB, GIB)
            self.assertEqual(child.returncode, -signal.SIGKILL)
            fixture.assert_released(self, reservation_id)

    def assert_descendant_stopped_before_release(self, *, leader_exits: bool, descendant_detaches: bool = False,
                                                 reap_externally: bool = False) -> None:
        with QueuePlaceFixture() as fixture, ExitStack() as exit_watch:
            write_memory_config(fixture.config, program_stop_seconds="0.1", program_sample_seconds="0.02",
                                **{"program_first_peak_gib.rust-analyzer": "18"})
            release = client.release
            observe = queue.QueuePlace.observe
            sampled = threading.Event()
            descriptor = -1
            descendant = 0

            def observed(place: queue.QueuePlace, peak: int, current: int) -> None:
                observe(place, peak, current)
                if current == 3 * GIB:
                    sampled.set()

            def release_after_descendant_exit(path: str, status: int, configuration: records.MemoryConfig | wire.CleanupTiming) -> None:
                self.assertTrue(select.select([descriptor], [], [], 0)[0],
                                "reservation released while its descendant still ran")
                _ = release(path, status, configuration)

            try:
                with (mock.patch.object(client, "release", side_effect=release_after_descendant_exit) as released,
                      mock.patch.object(queue.QueuePlace, "observe", autospec=True, side_effect=observed),
                      ExitStack() as outcome):
                    if reap_externally:
                        _ = outcome.enter_context(self.assertRaises(ChildProcessError))
                    with queue.queue_place("rust-analyzer", fixture.root) as place:
                        leader = place.popen([sys.executable, "-c", DESCENDANT_CHILD,
                                              "exit" if leader_exits and not reap_externally else "term",
                                              "detach" if descendant_detaches else "group"], stdout=subprocess.PIPE)
                        assert leader.stdout is not None
                        self.assertTrue(select.select([leader.stdout], [], [], TEST_HANG_GUARD_SECS)[0], "descendant never became ready")
                        descendant = int(cast(bytes, leader.stdout.readline()))
                        descriptor = exit_watch.enter_context(process_exit_descriptor(descendant))
                        if descendant_detaches:
                            self.assertEqual(os.getsid(descendant), descendant)
                            self.assertEqual(os.getpgid(descendant), descendant)
                            self.assertNotEqual(os.getpgid(descendant), leader.pid)
                        else:
                            self.assertEqual(os.getpgid(descendant), leader.pid)
                        if descendant_detaches or (reap_externally and not MACOS):
                            fixture.supply_process(descendant, 2 * GIB, parent=leader.pid)
                            self.assertTrue(sampled.wait(TEST_HANG_GUARD_SECS), "sampler never recorded the descendant")
                        self.assertFalse(select.select([descriptor], [], [], 0)[0])
                        if reap_externally:
                            leader.kill()
                            self.assertEqual(os.waitpid(leader.pid, 0), (leader.pid, signal.SIGKILL))
                            self.assertIsNone(leader.returncode)
                        elif leader_exits:
                            self.assertEqual(leader.wait(timeout=3), 0)
                        else:
                            self.assertIsNone(leader.poll())
                        _, row = fixture.reservation()
                        reservation_id = str(row.get("reservation_id", ""))
                        place.observe(GIB, GIB)
                released.assert_called_once()
                fixture.assert_released(self, reservation_id, status=1 if reap_externally else None)
                if reap_externally:
                    self.assertIsInstance(place.program, queue.StartedProgram)
                    assert isinstance(place.program, queue.StartedProgram)
                    self.assertTrue(place.program.record.exists())
            finally:
                if descendant:
                    try:
                        os.kill(descendant, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


    def test_descendant_of_an_exited_leader_is_stopped_before_release(self) -> None:
        for reap_externally in (False, True):
            with self.subTest(reap_externally=reap_externally):
                self.assert_descendant_stopped_before_release(leader_exits=True, reap_externally=reap_externally)

    def test_descendant_of_a_term_stopped_leader_is_stopped_before_release(self) -> None:
        self.assert_descendant_stopped_before_release(leader_exits=False)

    def test_unscoped_setsid_descendant_is_stopped_before_release(self) -> None:
        with mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "0"}):
            self.assert_descendant_stopped_before_release(leader_exits=False, descendant_detaches=True)

    def test_one_place_cannot_launch_a_second_program(self) -> None:
        with QueuePlaceFixture() as fixture:
            with queue.queue_place("rust-analyzer", fixture.root) as place:
                child = place.popen([sys.executable, "-c", "pass"])
                _ = child.wait(timeout=3)
                with self.assertRaises(queue.QueuePlaceRefused):
                    _ = place.popen([sys.executable, "-c", "raise SystemExit(99)"])
                self.assertEqual(len(fixture.children), 1)

    def test_unscoped_program_is_charged_by_its_process_tree(self) -> None:
        with QueuePlaceFixture() as fixture:
            with queue.queue_place("rust-analyzer", fixture.root) as place:
                child = fixture.start_blocked(place)
                path, row = fixture.reservation()
                self.assertEqual(Path(row["sidecar"]).read_text(), "")
                self.assertIsInstance(gate.reservation_lifetime(row, True), gate.LiveOwnerProcess)
                memory = gate.reservation_memory(path, row, datetime.now(UTC), gate.process_table(fixture.proc),
                                                 fixture.proc, records.read_memory_config().policy)
                self.assertIsInstance(memory, records.MeasuredMemory)
                assert isinstance(memory, records.MeasuredMemory)
                self.assertEqual(memory.bytes, GIB)
                self.assertIsNone(child.poll())
                place.observe(GIB, GIB)
                reservation_id = str(row.get("reservation_id", ""))
            fixture.assert_released(self, reservation_id)

    def test_configured_first_peak_and_history_are_specific_to_program_and_host(self) -> None:
        with QueuePlaceFixture() as fixture:
            fixture.seed([50 * GIB] * 5, program="another-program")
            fixture.seed([40 * GIB] * 5, host="another-host")
            for values, expected, source, runs in (([], 18 * GIB, "fallback", 0),
                                                  ([n * GIB for n in (2, 4, 6, 8, 10)], 10 * GIB, "measured", 5)):
                with self.subTest(source=source):
                    fixture.seed(values)
                    with queue.queue_place("rust-analyzer", fixture.root):
                        _, row = fixture.reservation()
                        self.assertEqual((row["step"], row["need"], row.get("queue_waiter", {}).get("need_source"), row.get("queue_waiter", {}).get("need_runs")),
                                         ("rust-analyzer", expected, source, runs))

    def test_missing_first_peak_refuses_before_admission_or_launch(self) -> None:
        with QueuePlaceFixture() as fixture:
            fixture.seed([GIB] * 5, program="unconfigured")
            with mock.patch.object(client, "admit", wraps=client.admit) as checked:
                with self.assertRaisesRegex(queue.QueuePlaceRefused,
                    r"no first peak for unconfigured in build_admission.conf \[memory\]"):
                    with queue.queue_place("unconfigured", fixture.root):
                        self.fail("unconfigured program was admitted")
                checked.assert_not_called()
            self.assertEqual(fixture.children, [])
            self.assertEqual(list(fixture.directory.glob("*.reservation")), [])

    def test_invalid_first_peak_reports_unavailable_size_and_refuses_the_program(self) -> None:
        with QueuePlaceFixture() as fixture:
            write_memory_config(fixture.config, **{"program_first_peak_gib.rust-analyzer": "abc"})
            diagnostics = io.StringIO()
            with mock.patch.object(records, "_warned_configuration_diagnostics", set[records.ConfigurationDiagnostic]()), \
                 mock.patch.object(client, "admit", wraps=client.admit) as checked, redirect_stderr(diagnostics):
                for _ in range(2):
                    with self.assertRaises(queue.QueuePlaceRefused) as refused:
                        with queue.queue_place("rust-analyzer", fixture.root):
                            self.fail("program with an invalid first peak was admitted")
                    self.assertIn(str(fixture.config), str(refused.exception))
                    self.assertIn("program_first_peak_gib.rust-analyzer", str(refused.exception))
                    self.assertIn("no usable committed value", str(refused.exception))
                    self.assertIn("program_first_peak_gib.rust-analyzer='abc'", str(refused.exception))
                    self.assertNotIn("using 0", str(refused.exception))
                checked.assert_not_called()
            self.assertEqual(diagnostics.getvalue(), "")
            self.assertEqual(fixture.children, [])
            self.assertEqual(list(fixture.directory.glob("*.reservation")), [])

    def test_missing_or_invalid_program_peak_error_names_the_config_file_and_key(self) -> None:
        key = "program_first_peak_gib.cargo"
        cases: tuple[dict[str, str | None], ...] = ({key: None}, {key: "invalid"})
        for values in cases:
            with self.subTest(values=values), QueuePlaceFixture() as fixture:
                write_memory_config(fixture.config, **values)
                with mock.patch.object(client, "admit", side_effect=AssertionError("admission must not start")) as checked:
                    with self.assertRaises(queue.QueuePlaceRefused) as refused:
                        with queue.queue_place("cargo", fixture.root):
                            self.fail("an invalid program peak allowed a child")
                    checked.assert_not_called()
                self.assertIn(str(fixture.config), str(refused.exception))
                self.assertIn(key, str(refused.exception))
                self.assertEqual(fixture.children, [])
                self.assertEqual(list(fixture.directory.glob("*.reservation")), [])


    def test_invalid_config_warns_once_and_does_not_corrupt_child_protocol(self) -> None:
        with QueuePlaceFixture() as fixture:
            commit_config_fixture(fixture.config)
            write_memory_config(fixture.config, estimate_refresh_seconds="abc", **{"program_first_peak_gib.rust-analyzer": "18"})
            diagnostics, output = io.StringIO(), io.StringIO()
            with redirect_stderr(diagnostics), redirect_stdout(output):
                for _ in range(2):
                    with queue.queue_place("rust-analyzer", fixture.root) as place:
                        child = place.popen([sys.executable, "-c", CHILD, "0"],
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                        echoed, _ = child.communicate(b"Content-Length: 4\r\n\r\n{}\x00\xff", timeout=3)
                        self.assertEqual(echoed, b"Content-Length: 4\r\n\r\n{}\x00\xff")
            self.assertIn("estimate_refresh_seconds='abc'", diagnostics.getvalue())
            self.assertIn(str(fixture.config), diagnostics.getvalue())
            self.assertEqual(output.getvalue(), "")

    def test_waiting_checks_the_hold_before_each_attempt_and_never_starts_early(self) -> None:
        with QueuePlaceFixture() as fixture:
            fixture.admission.free(0)
            fixture.admission.hold_starts()
            events: list[str] = []
            admit = client.admit
            def observed(request: wire.AdmitRequest, on_wait: Callable[[wire.Wait], None],
                         refresh: Callable[[], wire.AdmitRequest], *,
                         _attempt: Callable[[], None]) -> wire.Admitted | wire.Refused | client.LeftQueue:
                def held(reply: wire.Wait) -> None:
                    self.assertEqual(fixture.children, [])
                    self.assertEqual(len(fixture.admission.server.waiters), 1)
                    events.append("wait")
                    on_wait(reply)
                    fixture.admission.free(60 * GIB)
                return admit(request, held, refresh, _attempt=_attempt)
            with mock.patch.object(client, "admit", side_effect=observed), \
                 redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()) as stdout:
                with queue.queue_place("rust-analyzer", fixture.root,
                                       before_check=lambda: events.append("hold")):
                    self.assertEqual(fixture.children, [])
            self.assertEqual(events, ["hold", "wait", "hold"])
            self.assertEqual(stdout.getvalue(), "")
            self.assertFalse(fixture.admission.server.waiters)

    def test_cleanup_mask_is_restored_when_blocking_is_interrupted(self) -> None:
        change_mask = signal.pthread_sigmask
        previous = change_mask(signal.SIG_BLOCK, {signal.SIGUSR1})
        expected = previous | {signal.SIGUSR1}

        def interrupted_block(how: int, numbers: Iterable[int]) -> set[int | signal.Signals]:
            mask = set(numbers)
            result = change_mask(how, mask)
            if how == signal.SIG_BLOCK and signal.SIGINT in mask:
                raise KeyboardInterrupt
            return result

        try:
            with mock.patch.object(signal, "pthread_sigmask", side_effect=interrupted_block):
                with self.assertRaises(KeyboardInterrupt):
                    with cancellation.defer_cleanup_signals():
                        self.fail("The block step must interrupt entry")
            self.assertEqual(change_mask(signal.SIG_BLOCK, set()), expected)
        finally:
            _ = change_mask(signal.SIG_SETMASK, previous)

    @unittest.skipUnless(hasattr(os, "fork"), "holder signal lifecycle needs fork")
    def test_holder_signals_release_and_restore_handlers(self) -> None:
        for number in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=number), QueuePlaceFixture() as fixture:
                read_fd, write_fd = os.pipe()
                holder = os.fork()
                if holder == 0:
                    os.close(fixture.lifeline_write)
                    _ = signal.alarm(TEST_HANG_GUARD_SECS)
                    os.close(read_fd)
                    status = 99
                    try:
                        fixture.supply_process(os.getpid(), 0, parent=1)
                        with queue.queue_place("rust-analyzer", fixture.root) as place:
                            _ = fixture.start_blocked(place)
                            place.observe(GIB, GIB)
                            _ = os.write(write_fd, b"ready")
                            _ = os.read(fixture.lifeline_read, 1)
                    except SystemExit as error:
                        status = cast(int, error.code)
                    except KeyboardInterrupt:
                        status = 128 + signal.SIGINT
                    finally:
                        os._exit(status)
                os.close(write_fd)
                try:
                    self.assertTrue(select.select([read_fd], [], [], TEST_HANG_GUARD_SECS)[0],
                                    "holder never admitted")
                    self.assertEqual(os.read(read_fd, 5), b"ready")
                    _, row = fixture.reservation()
                    with process_exit_descriptor(holder) as descriptor:
                        os.kill(holder, number)
                        self.assertTrue(select.select([descriptor], [], [], TEST_HANG_GUARD_SECS)[0],
                                        "the holder did not exit after the signal")
                    _, status = os.waitpid(holder, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status),
                                     -number if number == signal.SIGTERM else 128 + number)
                    if number == signal.SIGTERM:
                        shutil.rmtree(fixture.proc / str(holder))
                        with queue.queue_place("rust-analyzer", fixture.root):
                            pass
                        fixture.assert_released(self, str(row.get("reservation_id", "")), outcome="owner_gone")
                    else:
                        fixture.assert_released(self, str(row.get("reservation_id", "")), status=128 + number)
                finally:
                    os.close(read_fd)
                    try:
                        os.kill(holder, signal.SIGKILL)
                        _ = os.waitpid(holder, 0)
                    except ProcessLookupError:
                        pass
        with QueuePlaceFixture() as fixture:
            before = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
            with mock.patch.object(signal, "signal", side_effect=AssertionError("installed a signal handler")):
                with queue.queue_place("rust-analyzer", fixture.root):
                    pass
            self.assertEqual({number: signal.getsignal(number) for number in before}, before)

    @unittest.skipUnless(hasattr(os, "fork"), "start interruption needs fork")
    def test_start_window_interrupts_leave_atomic_records_for_the_next_start(self) -> None:
        for checkpoint in ("popen-return", "on-started"):
            endings: list[str | signal.Signals] = ["unreadable", signal.SIGTERM, signal.SIGINT, signal.SIGKILL]
            if MACOS and checkpoint == "popen-return":
                endings.extend(("cleanup-unreadable", "cutoff-spawn"))
            for ending in endings:
                number = signal.SIGKILL if isinstance(ending, str) else ending
                with self.subTest(checkpoint=checkpoint, ending=ending), QueuePlaceFixture() as fixture:
                    ready_read, ready_write = os.pipe()
                    resume_read, resume_write = os.pipe()
                    caught_read, caught_write = os.pipe()
                    exit_read, exit_write = os.pipe()
                    holder = os.fork()
                    if holder == 0:
                        os.close(fixture.lifeline_write)
                        os.close(ready_read)
                        os.close(resume_write)
                        os.close(caught_read)
                        os.close(exit_write)
                        _ = signal.alarm(TEST_HANG_GUARD_SECS)
                        status = 99
                        try:
                            fixture.supply_process(os.getpid(), 0, parent=1)
                            spawn = subprocess.Popen
                            def pause(process: subprocess.Popen[bytes]) -> None:
                                assert process.stdout is not None
                                if not select.select([process.stdout], [], [], TEST_HANG_GUARD_SECS)[0]:
                                    raise AssertionError("the program did not start")
                                if process.stdout.readline() != b"ready\n":
                                    raise AssertionError("the program did not announce readiness")
                                _ = os.write(ready_write, str(process.pid).encode())
                                _ = os.read(resume_read, 1)
                            def start(argv: list[str], **options: Unpack[queue.PopenArguments]) -> subprocess.Popen[bytes]:
                                process = spawn(argv, **options)
                                if "--program-start" in argv and checkpoint == "popen-return":
                                    pause(process)
                                return process
                            with queue.queue_place("rust-analyzer", fixture.root) as place:
                                if checkpoint == "on-started":
                                    def on_started() -> None:
                                        assert isinstance(place.program, queue.StartedProgram)
                                        pause(place.program.process)
                                    place.on_started = on_started
                                with mock.patch.object(subprocess, "Popen", side_effect=start), \
                                        mock.patch.object(signal, "signal", side_effect=AssertionError("installed a signal handler")):
                                    _ = place.popen([sys.executable, "-c", TERM_RESISTANT_CHILD], stdout=subprocess.PIPE)
                        except KeyboardInterrupt:
                            status = 128 + signal.SIGINT
                            if checkpoint == "popen-return":
                                _ = os.write(caught_write, b"C")
                                _ = os.read(exit_read, 1)
                        finally:
                            os._exit(status)
                    os.close(ready_write)
                    os.close(resume_read)
                    os.close(caught_write)
                    os.close(exit_read)
                    program_pid = 0
                    try:
                        self.assertTrue(select.select([ready_read], [], [], TEST_HANG_GUARD_SECS)[0], "the start window never opened")
                        program_pid = int(os.read(ready_read, 64))
                        saved = list(queue.program_starts().glob("*.json"))
                        self.assertEqual(len(saved), 1)
                        record = wire.parse_record(saved[0].read_text(), queue.ProgramStart)
                        self.assertEqual(record.holder.pid, holder)
                        self.assertEqual(record.program.pid, program_pid)
                        if ending == "unreadable":
                            configuration = records.read_memory_config()
                            darwin_start = process_start.darwin_process_start
                            read = Path.read_bytes

                            def deny_holder_start(pid: int) -> process_start.ProcessStart:
                                if pid == holder:
                                    return process_start.Unreadable("process read failed")
                                return darwin_start(pid)

                            def deny_stat(path: Path) -> bytes:
                                if path == Path("/proc") / str(holder) / "stat":
                                    raise PermissionError(path)
                                return read(path)

                            denied = (mock.patch.object(process_start, "darwin_process_start", new=deny_holder_start) if MACOS
                                      else mock.patch.object(Path, "read_bytes", new=deny_stat))
                            with denied:
                                queue.cleanup_program_starts(configuration)
                            self.assertEqual(wire.parse_record(saved[0].read_text(), queue.ProgramStart), record)
                            self.assertEqual(process_start.host_process_start(program_pid),
                                             process_start.Started(record.program.start_time))
                        with process_exit_descriptor(holder) as descriptor:
                            os.kill(holder, number)
                            if number != signal.SIGKILL:
                                _ = os.write(resume_write, b"G")
                            if number == signal.SIGINT and checkpoint == "popen-return":
                                self.assertTrue(select.select([caught_read], [], [], 8)[0], "the caller did not catch INT")
                                self.assertEqual(os.read(caught_read, 1), b"C")
                                self.assertIsNotNone(records.process_start_time(holder), "the caller did not remain alive")
                                self.assertIsNone(records.process_start_time(program_pid), "INT released a running program")
                                self.assertEqual(list(queue.program_starts().iterdir()), [])
                                _ = os.write(exit_write, b"E")
                            self.assertTrue(select.select([descriptor], [], [], 8)[0], "the holder did not end")
                        _, status = os.waitpid(holder, 0)
                        self.assertEqual(os.waitstatus_to_exitcode(status),
                                         128 + signal.SIGINT if number == signal.SIGINT else -number)
                        for path in queue.program_starts().iterdir():
                            self.assertEqual(path.suffix, ".json", "a partial record escaped publication")
                            remaining = wire.parse_record(path.read_text(), queue.ProgramStart)
                            self.assertEqual(remaining.program, record.program)
                        shutil.rmtree(fixture.proc / str(holder))
                        if ending in ("cleanup-unreadable", "cutoff-spawn"):
                            first = saved[0]
                            later = first.with_name("z-ended.json")
                            ended = queue.ProgramStart(record.holder, record.holder, "")
                            atomic_file.write_text_atomic(later, wire.encode_record(ended))
                            published = first.read_bytes()
                            spawn = subprocess.Popen
                            cutoff_failures = 0

                            def fail_cutoff_spawn(argv: list[str], **options: Unpack[queue.PopenArguments]) -> subprocess.Popen[bytes]:
                                nonlocal cutoff_failures
                                if argv == ["/bin/sh", "-c", "exit 0"]:
                                    cutoff_failures += 1
                                    raise OSError(errno.EAGAIN, "cutoff spawn failed")
                                return spawn(argv, **options)

                            if ending == "cutoff-spawn":
                                failure = mock.patch.object(subprocess, "Popen", new=fail_cutoff_spawn)
                                message = first.name
                            else:
                                failure = mock.patch.object(process_start, "stop_darwin_marked_processes",
                                    side_effect=process_start.DarwinCleanupUnreadable("unreadable descendant"))
                                message = first.name + ".*unreadable descendant"
                            with failure, self.assertRaisesRegex(queue.QueuePlaceRefused, message):
                                with queue.queue_place("rust-analyzer", fixture.root):
                                    self.fail("startup did not report the cleanup refusal")
                            if ending == "cutoff-spawn":
                                self.assertEqual(cutoff_failures, 1)
                            self.assertEqual(first.read_bytes(), published)
                            self.assertEqual(list(queue.program_starts().glob("*.json")), [first])
                            self.assertEqual(process_start.host_process_start(program_pid),
                                             process_start.Started(record.program.start_time))
                        with queue.queue_place("rust-analyzer", fixture.root):
                            pass
                        self.assertIsNone(records.process_start_time(program_pid), "the next start left an untracked program")
                        self.assertEqual(list(queue.program_starts().iterdir()), [])
                        fixture.assert_cleaned(self)
                    finally:
                        for fd in (ready_read, resume_write, caught_read, exit_write):
                            os.close(fd)
                        try:
                            os.kill(holder, signal.SIGKILL)
                            _ = os.waitpid(holder, 0)
                        except (ProcessLookupError, ChildProcessError):
                            pass
                        if program_pid:
                            try:
                                send_process_group(program_pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass

    @unittest.skipUnless(hasattr(os, "fork"), "owner death lifecycle needs fork")
    def test_owner_gone_keeps_a_populated_scope_then_finalizes_once_when_empty(self) -> None:
        with QueuePlaceFixture() as fixture:
            scope = fixture.root / "scope"
            scope.mkdir()
            for name, value in {"cgroup.procs": "123\n", "memory.current": str(GIB),
                                "memory.swap.current": "0", "memory.stat": f"anon {GIB}\nshmem 0\ninactive_file 0\n"}.items():
                _ = (scope / name).write_text(value)
            read_fd, write_fd = os.pipe()
            holder = os.fork()
            if holder == 0:
                os.close(fixture.lifeline_write)
                _ = signal.alarm(TEST_HANG_GUARD_SECS)
                os.close(read_fd)
                try:
                    fixture.supply_process(os.getpid(), 0, parent=1)
                    with queue.queue_place("rust-analyzer", fixture.root) as place:
                        child = fixture.start_blocked(place)
                        _ = (scope / "cgroup.procs").write_text(str(child.pid))
                        _ = place.sidecar.write_text(str(scope))
                        place.observe(GIB, GIB)
                        _ = os.write(write_fd, b"ready")
                        _ = os.read(fixture.lifeline_read, 1)
                finally:
                    os._exit(99)
            os.close(write_fd)
            try:
                self.assertTrue(select.select([read_fd], [], [], TEST_HANG_GUARD_SECS)[0],
                                "the holder did not report readiness")
                self.assertEqual(os.read(read_fd, 5), b"ready")
                _, row = fixture.reservation()
                program_pid = int((scope / "cgroup.procs").read_text())
                os.kill(holder, signal.SIGKILL)
                _ = os.waitpid(holder, 0)
                shutil.rmtree(fixture.proc / str(holder))
                def check() -> None:
                    _ = fixture.admission.run_pass()
                check()
                self.assertTrue(any(str(saved.get("reservation_id", "")) == str(row.get("reservation_id", ""))
                                    for saved in (service.reservation_row(record) for record in fixture.admission.server.reservations.values())))
                self.assertEqual(fixture.history(), [])
                os.kill(program_pid, 0)  # The program still lives after its holder died.
                send_process_group(program_pid, signal.SIGKILL)
                _ = (scope / "cgroup.procs").write_text("")
                check()
                check()
                fixture.assert_released(self, str(row.get("reservation_id", "")), outcome="owner_gone")
            finally:
                os.close(read_fd)
                try:
                    os.kill(holder, signal.SIGKILL)
                    _ = os.waitpid(holder, 0)
                except ProcessLookupError:
                    pass

    def assert_scope_survives_holder_death(self, *, leader_exits: bool) -> None:
        scoped = not MACOS
        if scoped:
            self.require_transient_scope()
        with QueuePlaceFixture() as fixture, ExitStack() as exit_watches:
            if scoped:
                fixture.use_private_scope()
                fixture.supply_scope_memory(GIB)
            fixture.complete_scoped_launch = leader_exits
            with mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "1" if scoped else "0"}), \
                 mock.patch.object(queue, "in_builds_slice", return_value=False), \
                 mock.patch.object(queue.QueuePlace, "_sample", return_value=None):
                read_fd, write_fd = os.pipe()
                program_ready_read, program_ready_write = os.pipe()
                holder = os.fork()
                if holder == 0:
                    os.close(fixture.lifeline_write)
                    _ = signal.alarm(TEST_HANG_GUARD_SECS)
                    os.close(read_fd)
                    os.close(program_ready_read)
                    try:
                        fixture.supply_process(os.getpid(), 0, parent=1)
                        with queue.queue_place("rust-analyzer", fixture.root) as place:
                            program_start = "import os; "
                            if leader_exits:
                                program_start += "pid=os.fork(); os._exit(0) if pid else None; "
                            ready = "os.write(1, b'R'); " if scoped else "print(os.getpid(), flush=True); "
                            program = program_start + ready + LIFELINE_WAIT
                            child = place.popen([sys.executable, "-c", program],
                                                stdout=program_ready_write, stderr=subprocess.DEVNULL)
                            scope_at_return = place.sidecar.read_text().strip()
                            os.close(program_ready_write)
                            place.observe(GIB, GIB)
                            _ = os.write(write_fd, json.dumps({"pid": child.pid, "scope": scope_at_return,
                                                               "status": child.poll()}).encode())
                            _ = os.read(fixture.lifeline_read, 1)
                    finally:
                        os._exit(99)
                os.close(write_fd)
                os.close(program_ready_write)
                program_pid = 0
                scope_name = ""
                try:
                    self.assertTrue(select.select([read_fd], [], [], TEST_HANG_GUARD_SECS)[0],
                                    "the holder did not return from popen")
                    message = cast(dict[str, object], json.loads(os.read(read_fd, 4096)))
                    program_pid = cast(int, message["pid"])
                    scope_name = cast(str, message["scope"])
                    directory = Path(scope_name)
                    if scoped:
                        self.assertTrue(scope_name, "popen returned before the scope reached the sidecar")
                        self.assertTrue(directory.is_relative_to("/sys/fs/cgroup"))
                        self.assertIn(fixture.private_slice, Path(scope_name).parts)
                    else:
                        record_path, = queue.program_starts().glob("*.json")
                        record = wire.parse_record(record_path.read_text(), queue.ProgramStart)
                        self.assertEqual(record.holder.pid, holder)
                        self.assertEqual(record.program.pid, program_pid)
                        assert isinstance(record.native_leader, queue.MacProgramLeader)
                        self.assertEqual(record.native_leader.identity.pid, program_pid)
                    self.assertEqual(message["status"], 0 if leader_exits else None)
                    _, row = fixture.reservation()
                    self.assertEqual(Path(row["sidecar"]).read_text().strip(), scope_name)
                    self.assertTrue(select.select([program_ready_read], [], [], TEST_HANG_GUARD_SECS)[0],
                                    "the scoped program did not report readiness")
                    member = 0
                    member_exit = -1
                    if scoped:
                        self.assertEqual(os.read(program_ready_read, 1), b"R", "the scoped program exited before readiness")
                    else:
                        member = int(os.read(program_ready_read, 64))
                        self.assertEqual(os.getpgid(member), program_pid)
                        member_exit = exit_watches.enter_context(process_exit_descriptor(member))
                    os.kill(holder, signal.SIGKILL)
                    _ = os.waitpid(holder, 0)
                    shutil.rmtree(fixture.proc / str(holder))
                    if scoped:
                        self.assertIsInstance(gate.reservation_lifetime(row, False), gate.PopulatedStepScope)
                    def check() -> None:
                        _ = fixture.admission.run_pass()

                    check()
                    reservation_id = str(row.get("reservation_id", ""))
                    if scoped:
                        self.assertTrue(any(saved.get("reservation_id") == reservation_id
                                            for saved in (service.reservation_row(record) for record in fixture.admission.server.reservations.values())))
                        self.assertEqual(fixture.history(), [])
                        self.assertTrue((directory / "cgroup.procs").read_text().split())
                        stopped = subprocess.run(["systemctl", "--user", "stop", directory.name],
                                                 capture_output=True, timeout=TEST_HANG_GUARD_SECS, check=False)
                        self.assertEqual(stopped.returncode, 0, stopped.stderr)
                        check()
                        check()
                        fixture.assert_released(self, reservation_id, outcome="owner_gone")
                    else:
                        fixture.assert_released(self, reservation_id, outcome="owner_gone")
                        self.assertIsInstance(process_start.host_process_start(member), process_start.Started)
                        self.assertFalse(select.select([member_exit], [], [], 0)[0])
                        queue.cleanup_program_starts(records.read_memory_config())
                        self.assertTrue(select.select([member_exit], [], [], 0)[0])
                        self.assertEqual(list(queue.program_starts().glob("*.json")), [])
                finally:
                    os.close(read_fd)
                    os.close(program_ready_read)
                    try:
                        os.kill(holder, signal.SIGKILL)
                        _ = os.waitpid(holder, 0)
                    except ProcessLookupError:
                        pass
                    if scope_name:
                        _ = subprocess.run(["systemctl", "--user", "stop", Path(scope_name).name],
                                           capture_output=True, timeout=TEST_HANG_GUARD_SECS, check=False)
                    if program_pid:
                        try:
                            send_process_group(program_pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass

    def test_scope_is_published_at_popen_return_and_survives_holder_death(self) -> None:
        self.assert_scope_survives_holder_death(leader_exits=False)

    def test_scope_survives_holder_death_after_its_leader_exits_before_popen_returns(self) -> None:
        self.assert_scope_survives_holder_death(leader_exits=True)

    def test_holder_death_after_program_publication_prevents_execution(self) -> None:
        published = threading.Event()
        resume = threading.Event()
        write_record = atomic_file.write_text_atomic

        def pause_after_publication(path: Path, value: str) -> None:
            write_record(path, value)
            published.set()
            LauncherHangGuard("Resume the wrapper after the holder exits").event(resume)

        with (tempfile.TemporaryDirectory() as directory,
              subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                               stdin=subprocess.PIPE) as holder,
              ThreadPoolExecutor(max_workers=1) as worker,
              mock.patch.object(atomic_file, "write_text_atomic", new=pause_after_publication),
              mock.patch.object(os, "execvp") as execute):
            holder_start = records.process_start_time(holder.pid)
            wrapper_start = records.process_start_time(os.getpid())
            assert holder_start is not None and wrapper_start is not None
            owner = wire.Owner(holder.pid, holder_start)
            record = Path(directory) / "program.json"
            scope = "/sys/fs/cgroup/fixture.scope"
            guard = LauncherHangGuard("Program startup while the holder exits")
            startup = worker.submit(queue.program_start, record, owner, ["fixture-program"], scope=scope)
            try:
                guard.event(published)
                expected = queue.ProgramStart(owner, wire.Owner(os.getpid(), wrapper_start), scope)
                self.assertEqual(record.read_text(), wire.encode_record(expected))
                holder.kill()
                self.assertEqual(holder.wait(timeout=guard.remaining()), -signal.SIGKILL)
            finally:
                resume.set()
            with self.assertRaisesRegex(queue.QueuePlaceRefused, "the queue place holder exited during program publication"):
                guard.result(startup)
            execute.assert_not_called()
            self.assertFalse(record.exists())

    def test_holder_death_before_scope_publication_prevents_program_execution(self) -> None:
        scoped = not MACOS
        launch_action = "--scope-start" if scoped else "--program-start"
        if scoped:
            self.require_transient_scope()
        with QueuePlaceFixture() as fixture, ExitStack() as exit_watches:
            if scoped:
                fixture.use_private_scope()
                fixture.supply_scope_memory(GIB)
            marker = fixture.root / "program-ran"
            ready_read, ready_write = os.pipe()
            resume_read, resume_write = os.pipe()
            spawned_read, spawned_write = os.pipe()
            spawn = subprocess.Popen

            def start_before_publication(argv: list[str], **kwargs: Unpack[queue.PopenArguments]) -> subprocess.Popen[bytes]:
                if launch_action not in argv:
                    return spawn(argv, **kwargs)
                start = argv.index(launch_action) - 2
                delayed = [*argv[:start], sys.executable, "-c", BEFORE_SCOPE_START,
                           str(ready_write), str(resume_read), *argv[start:]]
                kwargs["pass_fds"] = (*kwargs.get("pass_fds", ()), ready_write, resume_read)
                child = spawn(delayed, **kwargs)
                _ = os.write(spawned_write, str(child.pid).encode())
                _ = os.read(fixture.lifeline_read, 1)
                return child

            with mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "1" if scoped else "0"}), \
                 mock.patch.object(queue, "in_builds_slice", return_value=False), \
                 mock.patch.object(subprocess, "Popen", side_effect=start_before_publication):
                holder = os.fork()
                if holder == 0:
                    os.close(fixture.lifeline_write)
                    _ = signal.alarm(TEST_HANG_GUARD_SECS)
                    os.close(ready_read)
                    os.close(resume_write)
                    os.close(spawned_read)
                    try:
                        fixture.supply_process(os.getpid(), 0, parent=1)
                        with queue.queue_place("rust-analyzer", fixture.root) as place:
                            place.observe(GIB, GIB)
                            _ = place.popen([sys.executable, "-c",
                                "from pathlib import Path; import os,sys; Path(sys.argv[1]).touch(); " + LIFELINE_WAIT,
                                str(marker)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    finally:
                        os._exit(99)
                os.close(ready_write)
                os.close(resume_read)
                os.close(spawned_write)
                program_pid = 0
                scope_name = ""
                try:
                    self.assertTrue(select.select([spawned_read], [], [], TEST_HANG_GUARD_SECS)[0], "OS Popen never returned")
                    program_pid = int(os.read(spawned_read, 64))
                    self.assertTrue(select.select([ready_read], [], [], TEST_HANG_GUARD_SECS)[0], "scope startup never reached its barrier")
                    wrapper_pid = int(os.read(ready_read, 64))
                    descriptor = exit_watches.enter_context(process_exit_descriptor(wrapper_pid))
                    if scoped:
                        cgroup = Path(f"/proc/{wrapper_pid}/cgroup").read_text()
                        scope_name = next(line[3:] for line in cgroup.splitlines() if line.startswith("0::"))
                        self.assertIn(fixture.private_slice, Path(scope_name).parts)
                    else:
                        self.assertEqual(wrapper_pid, program_pid)
                    _, row = fixture.reservation()
                    sidecar = Path(row["sidecar"])
                    reservation_id = str(row.get("reservation_id", ""))
                    self.assertEqual(sidecar.read_text(), "")
                    self.assertFalse(marker.exists())
                    os.kill(holder, signal.SIGKILL)
                    _ = os.waitpid(holder, 0)
                    shutil.rmtree(fixture.proc / str(holder))
                    def check_and_release_observer() -> None:
                        _ = fixture.admission.run_pass()

                    check_and_release_observer()
                    fixture.assert_released(self, reservation_id, outcome="owner_gone")
                    self.assertFalse(select.select([descriptor], [], [], 0)[0], "wrapper exited before the barrier opened")
                    _ = os.write(resume_write, b"G")
                    exited = bool(select.select([descriptor], [], [], 10)[0])
                    self.assertFalse(marker.exists(), "program ran after its reservation was finalized")
                    self.assertTrue(exited, "startup left a process without a reservation")
                    self.assertFalse(sidecar.exists() and sidecar.read_text().strip(), "startup recreated a finalized sidecar")
                    check_and_release_observer()
                    fixture.assert_released(self, reservation_id, outcome="owner_gone")
                finally:
                    for fd in (ready_read, resume_write, spawned_read):
                        os.close(fd)
                    try:
                        os.kill(holder, signal.SIGKILL)
                        _ = os.waitpid(holder, 0)
                    except ProcessLookupError:
                        pass
                    if scope_name:
                        _ = subprocess.run(["systemctl", "--user", "stop", Path(scope_name).name],
                                           capture_output=True, timeout=3, check=False)
                    if program_pid:
                        try:
                            send_process_group(program_pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass

    def test_int_before_scope_publication_stops_the_published_scope_with_a_live_caller(self) -> None:
        scoped = not MACOS
        launch_action = "--scope-start" if scoped else "--program-start"
        if scoped:
            self.require_transient_scope()
        with QueuePlaceFixture() as fixture, ExitStack() as exit_watches:
            if scoped:
                fixture.use_private_scope()
                fixture.supply_scope_memory(GIB)
            ready_read, ready_write = os.pipe()
            resume_read, resume_write = os.pipe()
            caught_read, caught_write = os.pipe()
            exit_read, exit_write = os.pipe()
            spawn = subprocess.Popen

            def delay_scope(argv: list[str], **options: Unpack[queue.PopenArguments]) -> subprocess.Popen[bytes]:
                if launch_action in argv:
                    start = argv.index(launch_action) - 2
                    argv = [*argv[:start], sys.executable, "-c", BEFORE_SCOPE_START,
                            str(ready_write), str(resume_read), *argv[start:]]
                    options["pass_fds"] = (*options.get("pass_fds", ()), ready_write, resume_read)
                return spawn(argv, **options)

            with mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "1" if scoped else "0"}), \
                    mock.patch.object(subprocess, "Popen", side_effect=delay_scope):
                holder = os.fork()
                if holder == 0:
                    os.close(fixture.lifeline_write)
                    for fd in (ready_read, resume_write, caught_read, exit_write):
                        os.close(fd)
                    _ = signal.alarm(TEST_HANG_GUARD_SECS)
                    scope = ""
                    try:
                        fixture.supply_process(os.getpid(), 0, parent=1)
                        with queue.queue_place("rust-analyzer", fixture.root) as place:
                            def started() -> None:
                                nonlocal scope
                                scope = place.sidecar.read_text().strip()
                                assert isinstance(place.program, queue.StartedProgram)
                                stream = place.program.process.stdout
                                assert stream is not None
                                if not select.select([stream], [], [], TEST_HANG_GUARD_SECS)[0] or stream.readline() != b"ready\n":
                                    raise AssertionError("the scoped program never became active")
                            place.on_started = started
                            _ = place.popen([sys.executable, "-c", BLOCKING_CHILD], stdout=subprocess.PIPE)
                    except KeyboardInterrupt:
                        _ = os.write(caught_write, (scope + "\n").encode())
                        _ = os.read(exit_read, 1)
                        os._exit(0)
                    finally:
                        os._exit(99)
                for fd in (ready_write, resume_read, caught_write, exit_read):
                    os.close(fd)
                try:
                    self.assertTrue(select.select([ready_read], [], [], TEST_HANG_GUARD_SECS)[0], "the scope did not reach its barrier")
                    wrapper_pid = int(os.read(ready_read, 64))
                    descriptor = (exit_watches.enter_context(process_exit_descriptor(wrapper_pid)) if not scoped else -1)
                    _, reservation = fixture.reservation()
                    self.assertEqual(Path(reservation["sidecar"]).read_text(), "")
                    os.kill(holder, signal.SIGINT)
                    _ = os.write(resume_write, b"G")
                    self.assertTrue(select.select([caught_read], [], [], 8)[0], "INT cleanup waited for a live scope")
                    scope_name = os.read(caught_read, 4096).decode().rstrip("\n")
                    self.assertIsNotNone(records.process_start_time(holder), "the caller did not remain alive")
                    if scoped:
                        scope = Path(scope_name)
                        self.assertTrue(scope.is_absolute())
                        self.assertEqual(gate.scope_members(scope), set())
                    else:
                        self.assertEqual(scope_name, "")
                        self.assertTrue(select.select([descriptor], [], [], 0)[0])
                    self.assertEqual(list(queue.program_starts().iterdir()), [])
                    fixture.assert_released(self, str(reservation.get("reservation_id", "")), status=128 + signal.SIGINT)
                    _ = os.write(exit_write, b"E")
                    self.assertEqual(os.waitpid(holder, 0)[1], 0)
                finally:
                    for fd in (ready_read, resume_write, caught_read, exit_write):
                        os.close(fd)
                    try:
                        os.kill(holder, signal.SIGKILL)
                        _ = os.waitpid(holder, 0)
                    except (ProcessLookupError, ChildProcessError):
                        pass

    def test_the_program_does_not_inherit_the_start_window_signal_mask(self) -> None:
        with QueuePlaceFixture() as fixture:
            source = ("import signal; mask=signal.pthread_sigmask(signal.SIG_BLOCK,set()); "
                      "print(int(signal.SIGTERM in mask),int(signal.SIGINT in mask),flush=True)")
            with queue.queue_place("rust-analyzer", fixture.root) as place:
                process = place.popen([sys.executable, "-c", source], stdout=subprocess.PIPE)
                output, _ = process.communicate(timeout=3)
                self.assertEqual(process.returncode, 0)
                self.assertEqual(output, b"0 0\n")

    def test_transient_scope_sidecar_and_sampler_use_the_program_scope(self) -> None:
        scoped = not MACOS
        if scoped:
            self.require_transient_scope()
        with QueuePlaceFixture() as fixture:
            if scoped:
                fixture.use_private_scope()
                fixture.supply_scope_memory(3 * GIB, 9 * GIB)
            expected_peak = (3 if scoped else 8) * GIB
            sampled = threading.Event()
            observe = queue.QueuePlace.observe
            def observed(place: queue.QueuePlace, peak: int, current: int) -> None:
                observe(place, peak, current)
                if peak == expected_peak:
                    sampled.set()
            with mock.patch.dict(os.environ, {"BUILDLOG_SCOPE": "1" if scoped else "0"}), \
                 mock.patch.object(queue, "in_builds_slice", return_value=False), \
                 mock.patch.object(queue.QueuePlace, "observe", autospec=True, side_effect=observed):
                with queue.queue_place("rust-analyzer", fixture.root) as place:
                    if scoped:
                        child = fixture.start_blocked(place)
                    else:
                        child = place.popen([sys.executable, "-c", DESCENDANT_CHILD, "term", "group"], stdout=subprocess.PIPE)
                        assert child.stdout is not None
                        self.assertTrue(select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                        worker = int(cast(bytes, child.stdout.readline()))
                        fixture.supply_process(child.pid, 3 * GIB)
                        fixture.supply_process(worker, 5 * GIB, parent=child.pid)
                    self.assertTrue(sampled.wait(TEST_HANG_GUARD_SECS), "sampler never measured the running program")
                    _, row = fixture.reservation()
                    if scoped:
                        directory = Path(Path(row["sidecar"]).read_text().strip())
                        self.assertTrue(directory.is_relative_to("/sys/fs/cgroup"))
                        self.assertIn(fixture.private_slice, directory.parts)
                        self.assertIsInstance(gate.reservation_lifetime(row, True), gate.PopulatedStepScope)
                    else:
                        saved_path, = queue.program_starts().glob("*.json")
                        saved = wire.parse_record(saved_path.read_text(), queue.ProgramStart)
                        self.assertEqual(process_start.host_process_start(child.pid), process_start.Started(saved.program.start_time))
                        self.assertEqual(saved.program.pid, child.pid)
                    self.assertEqual(int(place.path.with_suffix(".max").read_text()), expected_peak)
                    self.assertIsNone(child.poll())
                    reservation_id = str(row.get("reservation_id", ""))
            fixture.assert_released(self, reservation_id)


class HeldReservationTests(unittest.TestCase):
    """held_reservation is the one admit and release path for every queue entry."""

    grant: wire.Admitted = wire.Admitted("reservation-1", GIB, "fallback", "/nonexistent/max", "/nonexistent/wave", {})

    def step_request(self) -> queue.RefreshedRequest:
        return queue.RefreshedRequest(lambda: cast(wire.AdmitRequest, object()))

    def test_release_carries_the_holder_status_after_success_and_failure(self) -> None:
        for failure in (False, True):
            with self.subTest(failure=failure), \
                 mock.patch.object(client, "admit", return_value=self.grant), \
                 mock.patch.object(client, "release", return_value=wire.Ok()) as release, \
                 redirect_stderr(io.StringIO()):
                try:
                    with queue.held_reservation(self.step_request()) as held:
                        self.assertIs(held.grant, self.grant)
                        held.status = 7
                        if failure:
                            raise RuntimeError("holder failed")
                except RuntimeError:
                    self.assertTrue(failure)
                release.assert_called_once_with("reservation-1", 7, self.grant.cleanup_timing)

    def test_refusal_and_queue_exit_raise_before_any_release(self) -> None:
        replies: tuple[tuple[wire.Refused | client.LeftQueue, str], ...] = (
            (wire.Refused("no room"), "no room"),
            (client.LeftQueue(), "left the admission queue"),
        )
        for reply, reason in replies:
            with self.subTest(reason=reason), \
                 mock.patch.object(client, "admit", return_value=reply), \
                 mock.patch.object(client, "release", side_effect=AssertionError("released a refusal")), \
                 redirect_stderr(io.StringIO()):
                with self.assertRaisesRegex(queue.QueuePlaceRefused, reason):
                    with queue.held_reservation(self.step_request()):
                        self.fail("a refused request entered its holder")

    def test_service_estimate_request_uses_the_service_estimate(self) -> None:
        request = cast(wire.ServiceEstimateRequest, object())
        with mock.patch.object(client, "admit", side_effect=AssertionError("service request used a step request")), \
             mock.patch.object(client, "service_admit", return_value=self.grant) as service_admit, \
             mock.patch.object(client, "release", return_value=wire.Ok()) as release, \
             redirect_stderr(io.StringIO()):
            with queue.held_reservation(request) as held:
                held.status = 0
        service_admit.assert_called_once()
        self.assertEqual(service_admit.call_args, mock.call(request, mock.ANY))
        release.assert_called_once_with("reservation-1", 0, self.grant.cleanup_timing)


QUEUE_ENTRY_CALLS = frozenset({"admit", "launch", "service_admit", "release", "wait_for_admission", "wait_for_launch"})


def queue_entry_uses(path: Path) -> list[str]:
    """Name each admission_client queue entry call in a module, with its enclosing function."""
    import ast
    tree = ast.parse(path.read_text(), str(path))
    aliases = {alias.asname or alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
               and node.module == "scripts.build_queue" for alias in node.names if alias.name == "admission_client"}
    uses = [f"{path.name}: imports {alias.name}" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
            and node.module == "scripts.build_queue.admission_client" for alias in node.names
            if alias.name in QUEUE_ENTRY_CALLS]
    functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and node.attr in QUEUE_ENTRY_CALLS
                and isinstance(node.value, ast.Name) and node.value.id in aliases):
            owner = min((function for function in functions
                         if function.lineno <= node.lineno <= (function.end_lineno or function.lineno)),
                        key=lambda function: (function.end_lineno or function.lineno) - function.lineno, default=None)
            uses.append(f"{path.name}:{owner.name if owner else '<module>'}: {node.attr}")
    return uses


class OneQueueEntryTests(unittest.TestCase):
    """The build queue has one way in: queue_place requests and releases every place."""

    def test_only_queue_place_requests_or_releases_a_place(self) -> None:
        scripts = Path(__file__).resolve().parents[1]
        outside = [use for path in sorted(scripts.rglob("*.py"))
                   if not path.name.startswith("test_") and not path.name.endswith(("_test_support.py", "_fixture.py"))
                   and path.name not in ("admission_client.py", "queue_place.py")
                   and "admission_client" in path.read_text(errors="replace")
                   for use in queue_entry_uses(path)]
        self.assertEqual(outside, [])
        self.assertEqual(sorted(queue_entry_uses(scripts / "build_queue/queue_place.py")), [
            "queue_place.py:release_place: release", "queue_place.py:request_place: service_admit",
            "queue_place.py:request_place: wait_for_admission", "queue_place.py:request_place: wait_for_launch"])

    def test_the_admission_client_command_has_no_admit_launch_or_release_action(self) -> None:
        for action in ("admit", "launch", "release"):
            with self.subTest(action=action), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as refused:
                _ = client.main([action, "reservation-1", "0"])
            self.assertEqual(refused.exception.code, 2)

    def test_memory_gate_sends_admit_launch_and_release_to_queue_place(self) -> None:
        gate_text = (Path(__file__).resolve().parents[1] / "lint/memory_gate.sh").read_text()
        self.assertIn('"$BUILDLOG_QUEUE_PLACE_SCRIPT" "$action" --pid', gate_text)
        self.assertIn('"$BUILDLOG_QUEUE_PLACE_SCRIPT" release "$reservation"', gate_text)
        self.assertNotRegex(gate_text, r'BUILDLOG_MEM_ADMIT_SCRIPT" ("\$action"|admit|launch|release)\b')
