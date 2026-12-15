"""Check the shell waiter's memory, module budgets, and result recovery."""

from concurrent.futures import Future, ThreadPoolExecutor
import json
import os
from pathlib import Path
import select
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
from scripts.agents.detached_wait_test_support import private_waiter
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import conf, module_budget, process_start
from scripts.lib.atomic_file import write_text_atomic
from scripts.lint.memory_test_support import copy_config_file_fixture
from scripts.message.process_test_support import fixture_descendant_programs
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, isolated_staff_file


SCRIPT = Path(detached_runs.__file__).resolve()
CONFIG = SCRIPT.parents[2] / "config/detached_runs.conf"


class DetachedWaitTests(unittest.TestCase):
    def test_the_waiter_keeps_only_the_command_and_finishes_without_a_staff_row(self) -> None:
        if not Path("/proc/self/smaps_rollup").is_file():
            self.skipTest("The waiter memory check requires Linux.")
        with tempfile.TemporaryDirectory(prefix="waiter-", dir="/tmp") as directory:
            root = Path(directory)
            environment = {**os.environ, "BUILDLOG_SCOPE": "0", "XDG_STATE_HOME": str(root / "state"),
                           "SHUTDOWN_STATE_DIR": str(root / "shutdown")}
            config_dir = root / "conf"
            config_dir.mkdir()
            environment["CONF_DIR"] = str(config_dir)
            config_file = config_dir / CONFIG.name
            staff_path = root / "staff.json"
            ready = root / "ready"
            control = root / "control"
            os.mkfifo(ready)
            os.mkfifo(control)
            with (isolated_staff_file(staff_path, environment), patch.dict(os.environ, environment),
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
                    with (patch.object(subprocess, "Popen", side_effect=sample_after_spawn),
                          patch.object(detached_runs, "scope_prefix", return_value=["/bin/sh", "-c", "exit 125", "--"])):
                        self.assertEqual(detached_runs.main(["start", "--session-dir", directory, "--", *command]), 0)
                    process, = processes
                    path, = (root / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
                    with process:
                        try:
                            self.assertTrue(select.select([ready_pipe], [], [], 20)[0])
                            self.assertEqual(ready_pipe.read(5), b"ready")
                            self.assertIs(detached_run_process.supervisor_match(process.pid, path), True)
                        finally:
                            _ = control_pipe.write(b"done\n")
                            self.assertEqual(process.wait(timeout=30), 0, path.with_suffix(".log").read_text())
                    peak, programs, peak_sample = samples[0].result(timeout=20)
                    limit = conf.read(config_file).number("waiter.memory_limit_kb")
                    self.assertGreater(peak, 0)
                    self.assertLess(peak, min(limit, 2048), peak_sample)
                    self.assertFalse([name for name in programs if "python" in name.lower()], programs)
                    print(f"waiter peak Pss + swap: {peak} KiB")

                wait_until(lambda: detached_run_record.read_detached_record(path)["status"] == "finished", path.parent)
                record = detached_run_record.read_detached_record(path)
                self.assertEqual((record["status"], record.get("exit_code")), ("finished", 23))
                self.assertEqual(record.get("delivery"), "nothing delivered: the run has no staff row")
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

    def test_verify_waiter_removes_its_pin_after_stop(self) -> None:
        with tempfile.TemporaryDirectory(prefix="waiter-pin-", dir="/tmp") as directory:
            root = Path(directory)
            pin = root / "verify-scripts.fixture"
            source = root / "source"
            entry = Path("scripts/direct/verify.sh")
            ready = root / "ready"
            os.mkfifo(ready)
            _ = private_waiter(pin / "scripts", "raise AssertionError('the waiter launched Python')\n")
            _ = private_waiter(source / "scripts", "from scripts.agents import detached_runs\n"
                               + "raise SystemExit(detached_runs.main(sys.argv[1:]))\n")
            (pin / entry).parent.mkdir()
            write_text_atomic(pin / entry, 'trap "" TERM; printf ready > "$1"; exec sleep 120\n')
            _ = (pin / ".verify-source").write_bytes(os.fsencode(source) + b"\0" + b"a" * 40 + b"\0")
            write_text_atomic(pin / ".verify-owner", f"{os.getpid()}\n")
            environment = {**os.environ, "BUILDLOG_SCOPE": "0", "XDG_STATE_HOME": str(root / "state"),
                           "VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(source),
                           "VERIFY_SCRIPT_COMMIT": "a" * 40}
            with (isolated_staff_file(root / "staff.json", environment), patch.dict(os.environ, environment),
                  patch.object(detached_runs, "__file__", str(pin / "scripts/agents/detached_runs.py")),
                  patch.object(detached_runs, "caller_from_environment",
                               return_value=detached_runs.DirectorCaller("fixture", staff.StaffId("fixture"))),
                  ready.open("r+b", buffering=0) as ready_pipe):
                write_text_atomic(root / "staff.json", '{"schema": 2, "rows": []}')
                for name in ("detached_runs.conf", "shutdown.conf"):
                    _ = copy_config_file_fixture(CONFIG.with_name(name), Path(os.environ["CONF_DIR"]) / name)
                processes: list[subprocess.Popen[bytes]] = []
                spawn = cast(Callable[..., subprocess.Popen[bytes]], subprocess.Popen)

                def capture(arguments: list[str], **options: object) -> subprocess.Popen[bytes]:
                    process = spawn(arguments, **options)
                    if Path(arguments[0]).name == "detached_wait.sh":
                        processes.append(process)
                    return process

                with patch.object(subprocess, "Popen", side_effect=capture):
                    self.assertEqual(detached_runs.main(["start", "--session-dir", directory,
                                                        "--", "bash", str(source / entry), str(ready)]), 0)
                path, = (root / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
                process, = processes
                self.assertTrue(select.select([ready_pipe], [], [], 20)[0])
                self.assertEqual(ready_pipe.read(5), b"ready")
                self.assertTrue((pin / ".detached").exists())
                process.send_signal(signal.SIGTERM)
                self.assertEqual(process.wait(timeout=30), 0)
                self.wait_for_finishes([path], lambda: not pin.exists())
                saved = detached_run_record.read_detached_record(path)
                self.assertEqual((saved["status"], saved.get("exit_code")), ("finished", 137))

    def test_a_dead_finisher_is_started_again_and_delivers(self) -> None:
        self.check_machine_finisher(1)

    def test_two_waiters_start_one_finisher(self) -> None:
        self.check_machine_finisher(2)

    def check_machine_finisher(self, count: int) -> None:
        with tempfile.TemporaryDirectory(prefix="waiter-", dir="/tmp") as directory:
            root = Path(directory)
            state = root / "state"
            queue = state / "detached-runs"
            queue.mkdir(parents=True)
            finished = root / "finished"
            delivered = root / "delivered"
            interrupted = root / "interrupted"
            interrupt = f"""    if not Path({str(interrupted)!r}).exists():
        Path({str(interrupted)!r}).touch()
        import os, signal
        os.kill(os.getpid(), signal.SIGKILL)
""" if count == 1 else ""
            source = f"""from pathlib import Path
from scripts.agents import detached_runs
if sys.argv[1] == 'finish-pending':
{interrupt}    with Path({str(finished)!r}).open('a') as out:
        out.write('finisher\\n')
def deliver(path):
    with Path({str(delivered)!r}).open('a') as out:
        out.write(path.stem + '\\n')
    detached_runs._save_delivery(path, 'delivered to fixture', if_current='')
    return 0
detached_runs.deliver_in_fresh_process = deliver
raise SystemExit(detached_runs.main(sys.argv[1:]))
"""
            entry = private_waiter(root / "tools/scripts", source).with_name("detached_runs.py")
            environment = {**os.environ, "BUILDLOG_SCOPE": "0", "XDG_STATE_HOME": str(state)}
            with (isolated_staff_file(root / "staff.json", environment), patch.dict(os.environ, environment),
                  patch.object(detached_runs, "__file__", str(entry))):
                director = fixture_member("showrunner", name="waiter-fixture")
                _ = copy_config_file_fixture(CONFIG, Path(os.environ["CONF_DIR"]) / CONFIG.name)
                lock_script = ("import fcntl, sys; lock = open(sys.argv[1], 'a'); "
                               "fcntl.flock(lock, fcntl.LOCK_EX); print('ready', flush=True); sys.stdin.read()")
                with subprocess.Popen([sys.executable, "-c", lock_script, str(queue / ".finish.lock")],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE) as dead:
                    assert dead.stdout is not None
                    self.assertTrue(select.select([dead.stdout], [], [], 20)[0])
                    self.assertEqual(dead.stdout.readline(), b"ready\n")
                    for number in range(count):
                        with patch.object(detached_runs, "caller_from_environment",
                                          return_value=detached_runs.DirectorCaller(director.name, director.id)):
                            self.assertEqual(detached_runs.main(["start", "--session-dir", directory,
                                                                "--", "echo", str(number)]), 0)
                    runs = root / detached_runs.DETACHED_RUNS_DIR
                    paths = sorted(runs.glob("*.json"))
                    self.wait_for_finishes(paths, lambda: len(list(runs.glob("*.exit"))) == count)
                    self.assertFalse(finished.exists())
                    dead.kill()
                    self.assertEqual(dead.wait(timeout=20), -signal.SIGKILL)
                self.wait_for_finishes(paths, lambda: all(not path.with_suffix(".exit").exists() for path in paths))
                self.assertEqual(finished.read_text().splitlines(), ["finisher"])
                self.assertEqual(sorted(delivered.read_text().splitlines()), [path.stem for path in paths])
                self.assertTrue(all(detached_run_record.read_detached_record(path)["status"] == "finished"
                                    for path in paths))
                self.assertEqual(interrupted.exists(), count == 1)

    def wait_for_finishes(self, paths: list[Path], ready: Callable[[], bool]) -> None:
        try:
            wait_until(ready, paths[0].parent, timeout=30)
        except TimeoutError as error:
            logs = "\n".join(path.with_suffix(".log").read_text() for path in paths)
            self.fail(f"{error}\n{logs}")

    def test_director_start_module_budget(self) -> None:
        with tempfile.TemporaryDirectory(prefix="waiter-", dir="/tmp") as directory:
            root = Path(directory)
            environment = {**os.environ, "BUILDLOG_SCOPE": "0", "XDG_STATE_HOME": str(root / "state"),
                           "SHUTDOWN_STATE_DIR": str(root / "shutdown")}
            with isolated_staff_file(root / "staff.json", environment):
                parent = fixture_member("showrunner", name="waiter-fixture")
                environment.update(CODEX_THREAD_ID=parent.current_session, CLAUDE_CODE_SESSION_ID="")
                _ = copy_config_file_fixture(CONFIG, Path(environment["CONF_DIR"]) / CONFIG.name)
                done = root / "success-only"
                with socket.socket(socket.AF_UNIX) as ready:
                    address = root / "module-finish"
                    ready.bind(str(address))
                    ready.listen()
                    ready.settimeout(20)
                    command = ["start", "--session-dir", directory, "--done-message-file", str(done),
                               "--", sys.executable, "-c", "import socket,sys\n"
                               + "with socket.socket(socket.AF_UNIX) as peer:\n"
                               + "    peer.connect(sys.argv[1])\n"
                               + "    peer.recv(1)\n"
                               + "raise SystemExit(23)", str(address)]
                    start_modules = module_budget.loaded_modules(SCRIPT, command, environment)
                    connection = ready.accept()[0]
                    connection.close()
                    self.assertEqual(module_budget.extra_modules(start_modules, detached_runs.START_MODULES), [])
                    count = sum(module.startswith("scripts.") for module in start_modules)
                    print(f"start: {count} repo modules")
                path, = (root / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
                wait_until(lambda: detached_run_record.read_detached_record(path)["status"] == "finished", path.parent)
