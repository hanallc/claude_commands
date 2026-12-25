"""Check the shell waiter's memory, module budgets, and result recovery."""

from collections.abc import Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import ctypes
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
import time
import unittest
from typing import Callable, cast
from unittest.mock import patch

from scripts.agents import detached_run_process, detached_run_record, detached_runs
from scripts.agents.detached_wait_test_support import private_run_roots, private_waiter
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import conf, module_budget, process_group, process_start, process_stop, process_supervisor
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.socket_test_support import shared_socket_directory
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.waiter_memory_test_support import assert_waiter_memory, sampled
from scripts.lint.memory_test_support import copy_config_file_fixture
from scripts.message import darwin_test_processes, send
from scripts.message.process_test_support import OWNERS, direct_children, fixture_descendant_programs
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, isolated_staff_file

SCRIPT = Path(detached_runs.__file__).resolve()
CONFIG = SCRIPT.parents[2] / "config/detached_runs.conf"



FAKE_SEND = """from scripts.message import review_hold
review_hold.request_kept_delivery = lambda identity: None
"""


def locale_environment(environment: dict[str, str]) -> dict[str, str]:
    """The locale variables and the waiter's locale note."""
    return {key: value for key, value in environment.items()
            if key.startswith("LC_") or key in ("LANG", "LANGUAGE", detached_runs.WAIT_LOCALE)}



def wait_for_launchers(directory: str, before: dict[int, process_start.ProcessStart]) -> None:
    """Check again after each generation exits. A launcher can leave a standby or a retry."""
    deadline = time.monotonic() + 30
    while True:
        if sys.platform == "linux":
            children = direct_children()
        else:
            children = {pid for pid in darwin_test_processes.user_processes()
                        if pid != os.getpid() and darwin_test_processes.has_owner(pid, directory)}
        found = False
        for pid in children:
            identity = process_start.process_start(pid)
            if isinstance(identity, process_start.Unreadable):
                raise AssertionError(f"Cannot identify waiter or finisher {pid}: {identity.reason}")
            if isinstance(identity, process_start.Gone):
                continue
            original = before.get(pid)
            if isinstance(original, (process_start.Started, process_start.Zombie)) and original.start == identity.start:
                continue
            name = f"waiter or finisher PID {pid} started {identity.start} in {directory}"
            if isinstance(identity, process_start.Started):
                found = True
                try:
                    with process_group.watch_process_exit(pid, name) as exited:
                        if process_start.process_start(pid) != identity:
                            continue
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(name, 30)
                        exited(remaining)
                except ProcessLookupError:
                    continue
                except subprocess.TimeoutExpired as error:
                    command = detached_run_process.process_args(pid)
                    raise AssertionError(f"Still alive after 30 seconds: {name}, {str(command)[-250:]}") from error
            try:
                if sys.platform == "linux" and os.waitpid(pid, os.WNOHANG)[0]:
                    found = True
            except ChildProcessError:
                pass  # The cleanup thread owns the exit status.
        if not found:
            return


@contextmanager
def waiter_directory(*, prefix: str) -> Generator[str]:
    """Keep the directory until the waiter and all detached finishers exit."""
    with tempfile.TemporaryDirectory(prefix=prefix) as directory, ExitStack() as cleanup:
        before: dict[int, process_start.ProcessStart] = {}
        if sys.platform == "linux":
            # Adopt the shell's orphan launcher even before it calls exec.
            libc = ctypes.CDLL(None, use_errno=True)
            previous = ctypes.c_int()
            # PR_GET_CHILD_SUBREAPER and PR_SET_CHILD_SUBREAPER in the Linux ABI.
            if libc.prctl(37, ctypes.byref(previous), 0, 0, 0) != 0:
                raise OSError(ctypes.get_errno(), "cannot read child adoption state")
            if not previous.value:
                if libc.prctl(36, 1, 0, 0, 0) != 0:
                    raise OSError(ctypes.get_errno(), "cannot adopt the detached finisher")
                _ = cleanup.callback(libc.prctl, 36, 0, 0, 0, 0)
            before = {pid: process_start.process_start(pid) for pid in direct_children()}
        else:
            # macOS reparents the launcher to launchd. Keep a private marker across exec.
            marker = os.environ.get(OWNERS, "") + ":" + directory
            cleanup.enter_context(patch.dict(os.environ, {OWNERS: marker}))
        _ = cleanup.callback(wait_for_launchers, directory, before)
        yield directory


class DetachedWaitTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "requires Linux memory accounting")
    def test_the_stop_watch_keeps_to_the_wait_memory_limit(self) -> None:
        """The stop watch only waits for the signal file, so it uses 2 MB at most (List 2710)."""
        with tempfile.TemporaryDirectory() as folder:
            signaled = Path(folder) / "signaled"
            # The watch reads its standard input as a pause, so keep a pipe open with no data.
            with subprocess.Popen(["/bin/sh", "-c", detached_runs.STOP_WATCH, "stop-watch", str(signaled), "true"],
                                  stdin=subprocess.PIPE) as watch:
                with sampled(watch.pid) as peak:
                    time.sleep(0.5)
                    _ = signaled.write_text("")
                    self.assertEqual(watch.wait(timeout=10), 0)
            assert_waiter_memory(self, peak, "detached_runs stop watch")

    def test_launcher_leaves_the_loop_silently_when_the_stat_read_fails(self) -> None:
        script = SCRIPT.with_name("detached_wait.sh").read_text()
        loop = script[script.index("    while kill -0"):script.index("    case $locale in")]
        # A directory passes the readability test, but read fails.
        setup = """
waiter=$$
mkdir -p "$waiter/stat" || exit 1
sleep() { exit 2; }
"""
        with tempfile.TemporaryDirectory(prefix="waiter-stat-") as directory:
            result = process_supervisor.run(
                ["/bin/sh", "-c", setup + loop.replace("/proc/", "./") + "echo finished"],
                cwd=Path(directory), timeout=30,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout, "finished\n")

    def run_waiter(self, record: Path, command: str, finish: str, *, path: str | None = None) -> subprocess.CompletedProcess[str]:
        environment = dict(os.environ, DETACHED_WAIT_COMMAND=command, DETACHED_SCOPED_COMMAND="",
                           DETACHED_WAIT_LOCALE="unset", DETACHED_WAIT_SIGNAL=str(record.with_suffix(".signaled")),
                           DETACHED_FINISH_COMMAND=finish)
        if path is not None:
            environment["PATH"] = path
        with ExitStack() as files:
            descriptors: list[int] = []
            for name in ("REPORT", "RELEASE", "WATCH", "DONE"):
                stream = files.enter_context(open(os.devnull, "r+"))
                descriptors.append(stream.fileno())
                environment["DETACHED_WAIT_" + name] = str(stream.fileno())
            return subprocess.run([str(SCRIPT.with_name("detached_wait.sh")), str(record), "0.05"],
                                  env=environment, pass_fds=descriptors, text=True, capture_output=True,
                                  timeout=TEST_HANG_GUARD_SECS)

    def test_launcher_retries_only_one_temporary_finish_failure(self) -> None:
        for first, second, expected in ((75, 75, "75\n75\n"), (75, 0, "75\n0\n"), (0, 75, "0\n")):
            with self.subTest(first=first, second=second), tempfile.TemporaryDirectory() as folder:
                record = Path(folder) / "run with spaces.json"
                finish = 'if test -f "$1"; then status=$3; else touch "$1"; status=$2; fi; echo "$status"; exit "$status"'
                result = self.run_waiter(record, "true", shlex.join(
                    ["sh", "-c", finish, "finish", str(record), str(first), str(second)]))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected, result.stderr)

    def test_the_waiter_saves_the_exit_status_without_another_program(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            record = Path(folder) / "run.json"
            programs = Path(folder) / "programs"
            programs.mkdir()
            started = Path(folder) / "started"
            for name in ("mv", "cp", "ln"):
                program = programs / name
                _ = program.write_text(f'#!/bin/sh\necho "$0" >> {shlex.quote(str(started))}\nexit 1\n')
                program.chmod(0o755)
            result = self.run_waiter(record, "sh -c 'exit 23'", "true", path=f"{programs}:{os.environ['PATH']}")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(started.exists())
            self.assertEqual(record.with_suffix(".exit").read_text(), "23\n")

    def test_an_empty_exit_file_is_not_a_saved_status(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = self.saved_exit(Path(folder), "empty")
            write_text_atomic(path.with_suffix(".exit"), "")
            self.assertIn("remains live", detached_runs.resume_context_for_staff(path.parent, staff.StaffId("fixture"))[0])

    def test_a_gate_module_and_its_waiter_use_private_run_roots(self) -> None:
        from scripts.production import gate

        with tempfile.TemporaryDirectory(prefix="finisher-") as directory:
            root = Path(directory)
            caller = root / "caller"
            caller_queue = caller / "state/detached-runs"
            caller_queue.mkdir(parents=True)
            caller_record = caller / "saved.json"
            write_text_atomic(caller_record, "caller record\n")
            write_text_atomic(caller_record.with_suffix(".exit"), "42\n")
            (caller_queue / caller_record.name).symlink_to(caller_record)
            module = root / "module"
            module.mkdir()
            environment = gate.test_module_environment(module, {**os.environ, **private_run_roots(caller)})
            self.assertEqual(environment["XDG_STATE_HOME"], str(module / "state"))
            self.assertEqual(environment["SESSION_TEMP_ROOT"], str(module / "session"))
            self.assertEqual((caller_queue / caller_record.name).readlink(), caller_record)
            self.assertEqual(caller_record.read_text(), "caller record\n")
            self.assertEqual(caller_record.with_suffix(".exit").read_text(), "42\n")

    def test_the_waiter_keeps_only_the_command_and_finishes_without_a_staff_row(self) -> None:
        if not Path("/proc/self/smaps_rollup").is_file():
            self.skipTest("The waiter memory check requires Linux.")
        # The waiter runs with LC_ALL=C. The workload gets the caller's locale back in each of these cases.
        for locale in (None, "", "en_US.UTF-8"):
            with self.subTest(LC_ALL=locale):
                self.check_waiter(locale)

    def check_waiter(self, locale: str | None) -> None:
        with waiter_directory(prefix="waiter-") as directory:
            root = Path(directory)
            environment = {**os.environ, **private_run_roots(root), "BUILDLOG_SCOPE": "0"}
            _ = environment.pop("LC_ALL", None)
            if locale is not None:
                environment["LC_ALL"] = locale
            config_dir = root / "conf"
            config_dir.mkdir()
            environment["CONF_DIR"] = str(config_dir)
            config_file = config_dir / CONFIG.name
            _ = copy_config_file_fixture(CONFIG.with_name("send.conf"), config_dir / "send.conf")
            _ = private_waiter(root / "scripts", FAKE_SEND + "from scripts.agents import detached_runs\nraise SystemExit(detached_runs.main(sys.argv[1:]))")
            staff_path = root / "staff.json"
            ready = root / "ready"
            control = root / "control"
            os.mkfifo(ready)
            os.mkfifo(control)
            with (isolated_staff_file(staff_path, environment), patch.dict(os.environ, environment, clear=True),
                  patch.object(detached_runs, "caller_from_environment",
                               return_value=detached_runs.DirectorCaller("fixture", staff.StaffId("fixture"))),
                  ready.open("r+b", buffering=0) as ready_pipe, control.open("r+b", buffering=0) as control_pipe):
                _ = copy_config_file_fixture(CONFIG, config_file)
                _ = copy_config_file_fixture(CONFIG.with_name("shutdown.conf"), config_dir / "shutdown.conf")
                write_text_atomic(staff_path, json.dumps({"schema": 2, "rows": []}))
                processes: list[subprocess.Popen[bytes]] = []
                command = ["sh", "-c", 'printf ready > "$1"; read -r line < "$2"; printf "private output\\n"; exit 23',
                           "fixture-command", str(ready), str(control)]
                spawn = cast(Callable[..., subprocess.Popen[bytes]], subprocess.Popen)
                samples: list[Future[tuple[int, set[str], list[tuple[str, int]]]]] = []

                def sample_after_spawn(arguments: list[str], **options: object) -> subprocess.Popen[bytes]:
                    process = spawn(arguments, **options)
                    if Path(arguments[0]).name == "detached_wait.sh":
                        processes.append(process)
                        samples.append(observer.submit(self.measure_waiter, process, command))
                    return process

                with ThreadPoolExecutor(max_workers=1) as observer:
                    with (patch.object(detached_runs, "_main_checkout", return_value=root),
                          patch.object(subprocess, "Popen", side_effect=sample_after_spawn),
                          patch.object(detached_runs, "scope_prefix", return_value=["/bin/sh", "-c", "exit 125", "--"])):
                        self.assertEqual(detached_runs.main(["start", "--session-dir", directory, "--", *command]), 0)
                    process, = processes
                    path, = (root / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
                    with process:
                        try:
                            self.assertTrue(select.select([ready_pipe], [], [], 20)[0])
                            self.assertEqual(ready_pipe.read(5), b"ready")
                            self.assertIs(detached_run_process.supervisor_match(process.pid, path), True)
                            saved = detached_run_record.read_detached_record(path)
                            self.assertIn(saved.get("command_pid"), fixture_descendant_programs(process))
                            # The kernel keeps the environment that the workload received at its exec.
                            received = Path(f"/proc/{saved.get('command_pid')}/environ").read_bytes().decode()
                            workload = dict(entry.split("=", 1) for entry in received.split("\0") if entry)
                            self.assertEqual(locale_environment(workload), locale_environment(environment))
                        finally:
                            _ = control_pipe.write(b"done\n")
                            self.assertEqual(process.wait(timeout=30), 0, path.with_suffix(".log").read_text())
                    peak, programs, peak_sample = samples[0].result(timeout=20)
                    limit = conf.read(config_file).number("waiter.memory_limit_kb")
                    self.assertGreater(peak, 0)
                    self.assertLess(peak, min(limit, 2048), peak_sample)
                    self.assertFalse([name for name in programs if "python" in name.lower()], programs)
                    print(f"waiter peak Pss + swap: {peak} KiB")

                self.wait_for_finishes([path], lambda: detached_run_record.read_detached_record(path)["status"] == "finished")
                record = detached_run_record.read_detached_record(path)
                self.assertEqual((record["status"], record.get("exit_code")), ("finished", 23))
                with patch.object(send, "STATE", root / "state/message"):
                    queued, = send.read_queue(send.queue_path(send.staff_queue_key(staff.StaffId("fixture"))))
                self.assertTrue(send.active_kept(queued))
                self.assertEqual(queued["key"], "detached-run:" + record["run_id"])
                self.assertIn("FAIL (exit 23)", queued["text"])
                self.assertNotIn("delivered_at", record)
                self.assertIn("private output", path.with_suffix(".log").read_text())

    def measure_waiter(self, waiter: subprocess.Popen[bytes], workload: list[str]
                       ) -> tuple[int, set[str], list[tuple[str, int]]]:
        """Measure the waiter and every descendant except the fixture workload."""
        peak = 0
        peak_sample: list[tuple[str, int]] = []
        programs: set[str] = set()
        while isinstance(identity := process_start.process_start(waiter.pid), process_start.Started):
            try:
                children = fixture_descendant_programs(waiter)
            except (FileNotFoundError, ProcessLookupError):
                break
            sample: list[tuple[str, int]] = []
            for pid, program in {waiter.pid: "waiter", **children}.items():
                arguments = detached_run_process.process_args(pid)
                # Linux terminates the last argument with a NUL in /proc/<pid>/cmdline.
                if isinstance(arguments, list) and arguments[:-1] == workload and arguments[-1] == "":
                    continue
                try:
                    memory = Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines()
                except (FileNotFoundError, ProcessLookupError):
                    continue
                memory_kb = sum(int(line.split()[1]) for line in memory if line.startswith(("Pss:", "Swap:")))
                sample.append((program, memory_kb))
            # A process can enter the finisher session while this sample reads its memory.
            if process_start.process_start(waiter.pid) != identity:
                break
            programs.update(program for program, _ in sample)
            total = sum(memory_kb for _, memory_kb in sample)
            if total > peak:
                peak = total
                peak_sample = sample
            time.sleep(0.001)
        return peak, programs, peak_sample

    def test_private_temp_after_stop(self) -> None:
        self.check_private_temp_after_signal(signal.SIGTERM)

    def test_private_temp_after_child_kill(self) -> None:
        self.check_private_temp_after_signal(signal.SIGKILL)

    def check_private_temp_after_signal(self, number: signal.Signals) -> None:
        # The default SIGTERM action skips both the context exit and the finally block.
        script = """
import os, signal, sys, tempfile
from pathlib import Path
root = Path(sys.argv[1])
try:
    with tempfile.TemporaryDirectory() as folder:
        Path(folder, "data").touch()
        (root / "folder").write_text(folder)
        if sys.argv[2] == "kill":
            os.kill(os.getpid(), signal.SIGKILL)
        (root / "ready").write_bytes(b"1")
        with (root / "control").open("rb") as control:
            control.read(1)
finally:
    (root / "cleanup").touch()
"""
        with waiter_directory(prefix="waiter-temp-") as directory:
            root = Path(directory)
            shared = root / "shared"
            shared.mkdir()
            environment = {**private_run_roots(root), "BUILDLOG_SCOPE": "0", "TMPDIR": str(shared),
                           "TEMP": str(shared), "TMP": str(shared)}
            _ = private_waiter(root / "scripts", FAKE_SEND + "from scripts.agents import detached_runs\n"
                               + "raise SystemExit(detached_runs.main(sys.argv[1:]))")
            ready, control = root / "ready", root / "control"
            os.mkfifo(ready)
            os.mkfifo(control)
            with (isolated_staff_file(root / "staff.json", environment), patch.dict(os.environ, environment),
                  patch.object(detached_runs, "_main_checkout", return_value=root),
                  patch.object(detached_runs, "caller_from_environment",
                               return_value=detached_runs.DirectorCaller("fixture", staff.StaffId("fixture"))),
                  ready.open("r+b", buffering=0) as notice, control.open("r+b", buffering=0) as release):
                write_text_atomic(root / "staff.json", '{"schema": 2, "rows": []}')
                for name in ("detached_runs.conf", "shutdown.conf", "send.conf"):
                    _ = copy_config_file_fixture(CONFIG.with_name(name), root / "conf" / name)
                processes: list[subprocess.Popen[bytes]] = []
                start = detached_runs._launch_supervisor  # pyright: ignore[reportPrivateUsage]

                def capture(*args: object, **options: object) -> subprocess.Popen[bytes]:
                    process = cast(Callable[..., subprocess.Popen[bytes]], start)(*args, **options)
                    processes.append(process)
                    return process

                action = "kill" if number == signal.SIGKILL else "stop"
                with patch.object(detached_runs, "_launch_supervisor", side_effect=capture):
                    self.assertEqual(detached_runs.main(["start", "--session-dir", directory, "--label", action,
                                                        "--", sys.executable, "-c", script, directory, action]), 0)
                path, = (root / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
                process, = processes
                with process:
                    try:
                        if number == signal.SIGTERM:
                            self.assertTrue(select.select([notice], [], [], 20)[0])
                            self.assertEqual(notice.read(1), b"1")
                            self.assertTrue((Path((root / "folder").read_text()) / "data").exists())
                            with patch.object(process_stop, "supported", return_value=False):
                                self.assertEqual(detached_runs.main(["stop", str(path), "--reason", "fixture"]), 0)
                        self.assertEqual(process.wait(timeout=30), 0)
                    finally:
                        _ = release.write(b"1")
                self.wait_for_finishes([path], lambda: detached_run_record.read_detached_record(path)["status"] == "finished")
                self.assertEqual(detached_run_record.read_detached_record(path).get("exit_code"), 128 + number)
                self.assertFalse((root / "cleanup").exists())
                child = Path((root / "folder").read_text())
                self.assertFalse(child.exists(), child)
                expected = detached_runs.command_temp_folder(
                    path, cast(detached_runs.RunRecord, json.loads(path.read_text())))
                self.assertEqual(child.parent, expected)
                self.assertFalse(child.parent.exists())
                self.assertFalse(expected.parent.exists())
                self.assertFalse(path.with_suffix("").exists())
                self.assertEqual(list(shared.iterdir()), [])

    def test_verify_waiter_removes_its_pin_after_stop(self) -> None:
        cases = ((signal.SIGTERM, "leader"), (signal.SIGINT, "leader"), (signal.SIGHUP, "leader"),
                 (signal.SIGTERM, "resistant leader"), (signal.SIGTERM, "resistant descendant"),
                 (signal.SIGTERM, "waiter gone"), (signal.SIGTERM, "unreadable identity"))
        for number, command in cases:
            with self.subTest(number=number, command=command):
                self.check_verify_waiter_stop(number, command)

    def check_verify_waiter_stop(self, number: signal.Signals, command: str) -> None:
        with waiter_directory(prefix="waiter-pin-") as directory:
            root = Path(directory)
            pin = root / "verify-scripts.fixture"
            source = root / "source"
            entry = Path("scripts/direct/verify.sh")
            ready, control, descendant = (root / name for name in ("ready", "control", "descendant"))
            address = Path(self.enterContext(shared_socket_directory())) / "escalate"
            retry = root / "identity-miss"
            source_finished = root / "source-finished"
            os.mkfifo(ready)
            os.mkfifo(control)
            _ = private_waiter(pin / "scripts", "raise AssertionError('the waiter launched Python')\n")
            script = f"""from pathlib import Path
from scripts.agents import detached_runs
from scripts.lib import process_start
from unittest.mock import patch
detached_runs.__file__ = __file__
detached_runs._scope_stop_graces = lambda: (0.1, 0.1)
escalate = detached_runs.command_escalate_stop
def check_stop(args):
    if {command == "waiter gone"!r}:
        import socket
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(20)
            peer.connect({str(address)!r})
            peer.recv(1)
    if {command == "unreadable identity"!r} and not Path({str(retry)!r}).exists():
        with patch.object(detached_runs, '_saved_process', return_value=process_start.Unreadable('fixture identity')):
            assert escalate(args) == detached_runs.FINISH_RETRY
        Path({str(retry)!r}).touch()
        return detached_runs.FINISH_RETRY
    status = escalate(args)
    if {command == "waiter gone"!r}:
        from scripts.lib.atomic_file import write_text_atomic
        write_text_atomic(Path({str(root / "escalated")!r}), str(status))
    return status
detached_runs.command_escalate_stop = check_stop
if sys.argv[1] == 'finish':
    record = Path(sys.argv[2])
    Path({str(source_finished)!r}).write_text(record.with_suffix('.exit').read_text())
raise SystemExit(detached_runs.main(sys.argv[1:]))
"""
            _ = private_waiter(source / "scripts", FAKE_SEND + script)
            (pin / entry).parent.mkdir()
            workload = 'printf ready > "$1"; read -r line < "$2"\n'
            if command == "resistant descendant":
                workload = """trap 'exit 143' TERM
sh -c 'trap "" TERM; printf "%s\n" "$$" > "$3"; printf ready > "$1"; read -r line < "$2"' fixture "$@" &
wait
"""
            elif command != "leader":
                workload = "trap '' TERM\n" + workload
            write_text_atomic(pin / entry, workload)
            _ = (pin / ".verify-source").write_bytes(os.fsencode(source) + b"\0" + b"a" * 40 + b"\0")
            write_text_atomic(pin / ".verify-owner", f"{os.getpid()}\n")
            environment = {**os.environ, **private_run_roots(root), "BUILDLOG_SCOPE": "0",
                           "VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(source),
                           "VERIFY_SCRIPT_COMMIT": "a" * 40}
            with (isolated_staff_file(root / "staff.json", environment), patch.dict(os.environ, environment),
                  patch.object(detached_runs, "__file__", str(pin / "scripts/agents/detached_runs.py")),
                  patch.object(detached_runs, "caller_from_environment",
                               return_value=detached_runs.DirectorCaller("fixture", staff.StaffId("fixture"))),
                  ready.open("r+b", buffering=0) as ready_pipe, control.open("r+b", buffering=0) as control_pipe,
                  socket.socket(socket.AF_UNIX) as escalation):
                escalation.bind(str(address))
                escalation.listen()
                escalation.settimeout(20)
                write_text_atomic(root / "staff.json", '{"schema": 2, "rows": []}')
                for name in ("detached_runs.conf", "shutdown.conf", "send.conf"):
                    _ = copy_config_file_fixture(CONFIG.with_name(name), Path(os.environ["CONF_DIR"]) / name)
                start = detached_runs._launch_supervisor  # pyright: ignore[reportPrivateUsage]
                processes: list[subprocess.Popen[bytes]] = []

                def capture(*args: object, **options: object) -> subprocess.Popen[bytes]:
                    process = cast(Callable[..., subprocess.Popen[bytes]], start)(*args, **options)
                    processes.append(process)
                    return process

                with patch.object(detached_runs, "_launch_supervisor", side_effect=capture):
                    self.assertEqual(detached_runs.main(["start", "--session-dir", directory, "--",
                                                        "bash", str(source / entry), str(ready), str(control),
                                                        str(descendant)]), 0)
                path, = (root / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
                process, = processes
                with process:
                    try:
                        self.assertTrue(select.select([ready_pipe], [], [], 20)[0])
                        self.assertEqual(ready_pipe.read(5), b"ready")
                        self.assertTrue((pin / ".detached").exists())
                        saved = detached_run_record.read_detached_record(path)
                        if command == "resistant descendant":
                            child = int(descendant.read_text())
                            self.assertEqual(os.getpgid(child), saved.get("command_group"))
                        process.send_signal(number)
                        if command == "waiter gone":
                            child = saved.get("command_pid")
                            assert child is not None
                            with process_group.watch_process_exit(child, "fixture command") as command_exited:
                                with escalation.accept()[0]:
                                    process.kill()
                                    self.assertEqual(process.wait(timeout=20), -signal.SIGKILL)
                                command_exited(20)
                            escalated = root / "escalated"
                            wait_until(escalated.exists, root)
                            self.assertEqual(escalated.read_text(), "0")
                            self.assertFalse(source_finished.exists())
                            return
                        self.assertEqual(process.wait(timeout=30), 0)
                    finally:
                        _ = control_pipe.write(b"done\n")
                wait_until(lambda: not pin.exists(), pin.parent, timeout=30)
                self.assertFalse(path.with_suffix(".exit").exists(), path.with_suffix(".log").read_text())
                status = 137 if command in ("resistant leader", "unreadable identity") else 143
                saved = detached_run_record.read_detached_record(path)
                self.assertEqual((saved["status"], saved.get("exit_code")), ("finished", status))
                self.assertEqual(source_finished.read_text(), f"{status}\n")
                if command == "resistant descendant":
                    self.assertIsInstance(process_start.process_start(int(descendant.read_text())),
                                          (process_start.Gone, process_start.Zombie))
                self.assertEqual(retry.exists(), command == "unreadable identity")

    def test_direct_cleanup_cannot_reap_or_prune_outside_the_private_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            caller = root / "caller"
            gate = root / "gate"
            path = self.saved_exit(caller, "outside")
            before = path.read_bytes()
            environment = private_run_roots(gate)
            with (isolated_staff_file(gate / "staff.json", environment), patch.dict(os.environ, environment),
                  patch.object(subprocess, "Popen") as launch):
                detached_runs.reap_orphan(path)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(path.with_suffix(".exit").read_text(), "23\n")
                record = detached_run_record.read_detached_record(path)
                record.update(status="finished", exit_code=23, delivery="sent: fixture")
                write_text_atomic(path, json.dumps(record))
                self.assertEqual(detached_runs.prune_finished(path.parent), [])
                self.assertEqual(detached_run_record.read_detached_record(path), record)
                self.assertFalse((path.parent / ".start.lock").exists())
                launch.assert_not_called()

    def saved_exit(self, session: Path, name: str) -> Path:
        runs = session / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir(parents=True, exist_ok=True)
        path = runs / f"{name}.json"
        record: detached_runs.RunRecord = {
            "run_id": name, "status": "running", "session_dir": str(session), "worker": "fixture", "staff_id": "fixture",
            "label": name, "command": ["true"], "log": str(path.with_suffix(".log")), "started_at": 0.0,
            "pid": 0, "director_dir": str(session), "done_message_file": "",
        }
        write_text_atomic(path, json.dumps(record))
        write_text_atomic(path.with_suffix(".exit"), "23\n")
        return path

    def wait_for_finishes(self, paths: list[Path], ready: Callable[[], bool]) -> None:
        try:
            wait_until(ready, paths[0].parent, timeout=30)
        except TimeoutError as error:
            logs = "\n".join(path.with_suffix(".log").read_text() for path in paths)
            self.fail(f"{error}\n{logs}\n{getattr(self, 'seen_dbg', '')}")

    def test_director_start_module_budget(self) -> None:
        with waiter_directory(prefix="waiter-") as directory:
            root = Path(directory)
            environment = {**os.environ, **private_run_roots(root), "BUILDLOG_SCOPE": "0"}
            with isolated_staff_file(root / "staff.json", environment):
                parent = fixture_member("showrunner", name="waiter-fixture")
                environment.update(CODEX_THREAD_ID=parent.current_session, CLAUDE_CODE_SESSION_ID="")
                _ = copy_config_file_fixture(CONFIG, Path(environment["CONF_DIR"]) / CONFIG.name)
                _ = copy_config_file_fixture(CONFIG.with_name("send.conf"), Path(environment["CONF_DIR"]) / "send.conf")
                runs = root / detached_runs.DETACHED_RUNS_DIR
                runs.mkdir()
                old_path = runs / "old-result.json"
                old: detached_runs.RunRecord = {
                    "run_id": old_path.stem, "status": "finished", "session_dir": directory, "worker": "old-worker",
                    "staff_id": "old-owner", "label": "old result", "log": str(old_path.with_suffix(".log")),
                    "command": ["true"], "started_at": 0, "pid": 0, "director_dir": directory,
                    "done_message_file": "", "exit_code": 1,
                    "delivery": "failed: fixture failure", "finished_at": "2001-01-01T00:00:00Z",
                }
                write_text_atomic(old_path, json.dumps(old))
                old_path.with_suffix(".supervisor").touch()
                done = root / "success-only"
                with shared_socket_directory() as sockets, socket.socket(socket.AF_UNIX) as ready:
                    address = Path(sockets) / "module-finish"
                    ready.bind(str(address))
                    ready.listen()
                    ready.settimeout(20)
                    command = ["start", "--session-dir", directory, "--done-message-file", str(done),
                               "--", sys.executable, "-c", "import socket,sys\n"
                               + "with socket.socket(socket.AF_UNIX) as peer:\n"
                               + "    peer.connect(sys.argv[1])\n"
                               + "    peer.recv(1)\n"
                               + "print('command output', flush=True)\n"
                               + "print('command error', file=sys.stderr)\n"
                               + "raise SystemExit(23)", str(address)]
                    # Measure the real start. Only the finish process uses the sender fixture.
                    entry = private_waiter(root / "scripts", f"""
if sys.argv[1] in ("finish", "reap"):
    from scripts.herdr import herdr
    from scripts.production import staff
    from unittest.mock import patch
    client = herdr.Herdr("agents")
    print(sys.argv[1] + " diagnostic", flush=True)
    with patch.object(client, "result", side_effect=OSError("fixture read failed")):
        client.scan_row_panes(staff.initial_snapshot(), [{{"pane_id": "p1", "tab_id": "t1"}}], launches={{}})
if sys.argv[1] == 'finish':
    from scripts.message import review_hold
    review_hold.request_kept_delivery = lambda identity: None
with open({str(SCRIPT)!r}) as source:
    exec(compile(source.read(), __file__, "exec"))
""").with_name("detached_runs.py")
                    start_modules = module_budget.loaded_modules(entry, command, environment)
                    with ready.accept()[0]:
                        path = next(path for path in runs.glob("*.json") if path != old_path)
                        saved = detached_run_record.read_detached_record(path)
                        self.assertNotIn("exit_code", saved)
                    self.assertEqual(module_budget.extra_modules(start_modules, detached_runs.START_MODULES), [])
                    count = sum(module.startswith("scripts.") for module in start_modules)
                    print(f"start: {count} repo modules")
                wait_until(lambda: not old_path.exists(), runs)
                self.wait_for_finishes([path], lambda: detached_run_record.read_detached_record(path)["status"]
                                       == "finished" and not path.with_suffix(".exit").exists())
                self.assertEqual(detached_run_record.read_detached_record(path).get("exit_code"), 23)
                self.assertEqual(path.with_suffix(".log").read_text(), "command output\ncommand error\n")
                diagnostics = path.with_suffix(".supervisor").read_text()
                self.assertIn("finish diagnostic", diagnostics)
                self.assertIn("reap diagnostic", diagnostics)
                self.assertIn("pane evidence is unknown", diagnostics)
                self.assertFalse(old_path.with_suffix(".supervisor").exists())
