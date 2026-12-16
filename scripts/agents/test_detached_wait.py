"""Check the shell waiter's memory, module budgets, and result recovery."""

from concurrent.futures import Future, ThreadPoolExecutor
import fcntl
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
from scripts.lib import conf, module_budget, process_group, process_start
from scripts.lib.atomic_file import write_text_atomic
from scripts.lint.memory_test_support import copy_config_file_fixture
from scripts.message.process_test_support import fixture_descendant_programs
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, isolated_staff_file

SCRIPT = Path(detached_runs.__file__).resolve()
CONFIG = SCRIPT.parents[2] / "config/detached_runs.conf"



def locale_environment(environment: dict[str, str]) -> dict[str, str]:
    """The locale variables and the waiter's locale note."""
    return {key: value for key, value in environment.items()
            if key.startswith("LC_") or key in ("LANG", "LANGUAGE", detached_runs.WAIT_LOCALE)}


class DetachedWaitTests(unittest.TestCase):
    def test_the_waiter_keeps_only_the_command_and_finishes_without_a_staff_row(self) -> None:
        if not Path("/proc/self/smaps_rollup").is_file():
            self.skipTest("The waiter memory check requires Linux.")
        # The waiter runs with LC_ALL=C. The workload gets the caller's locale back in each of these cases.
        for locale in (None, "", "en_US.UTF-8"):
            with self.subTest(LC_ALL=locale):
                self.check_waiter(locale)

    def check_waiter(self, locale: str | None) -> None:
        with tempfile.TemporaryDirectory(prefix="waiter-", dir="/tmp") as directory:
            root = Path(directory)
            environment = {**os.environ, "BUILDLOG_SCOPE": "0", "XDG_STATE_HOME": str(root / "state"),
                           "SHUTDOWN_STATE_DIR": str(root / "shutdown")}
            _ = environment.pop("LC_ALL", None)
            if locale is not None:
                environment["LC_ALL"] = locale
            config_dir = root / "conf"
            config_dir.mkdir()
            environment["CONF_DIR"] = str(config_dir)
            config_file = config_dir / CONFIG.name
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

                self.wait_for_finishes([path], lambda: bool(detached_run_record.read_detached_record(path).get("delivery")))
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
        cases = ((signal.SIGTERM, "leader"), (signal.SIGINT, "leader"), (signal.SIGHUP, "leader"),
                 (signal.SIGTERM, "resistant leader"), (signal.SIGTERM, "resistant descendant"),
                 (signal.SIGTERM, "waiter gone"), (signal.SIGTERM, "unreadable identity"))
        for number, command in cases:
            with self.subTest(number=number, command=command):
                self.check_verify_waiter_stop(number, command)

    def check_verify_waiter_stop(self, number: signal.Signals, command: str) -> None:
        with tempfile.TemporaryDirectory(prefix="waiter-pin-", dir="/tmp") as directory:
            root = Path(directory)
            pin = root / "verify-scripts.fixture"
            source = root / "source"
            entry = Path("scripts/direct/verify.sh")
            ready, control, descendant = (root / name for name in ("ready", "control", "descendant"))
            address = root / "escalate"
            retry = root / "identity-miss"
            source_finished = root / "source-finished"
            os.mkfifo(ready)
            os.mkfifo(control)
            _ = private_waiter(pin / "scripts", "raise AssertionError('the waiter launched Python')\n")
            script = f"""from pathlib import Path
from scripts.agents import detached_runs
from scripts.lib import process_start
from unittest.mock import patch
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
            _ = private_waiter(source / "scripts", script)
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
            environment = {**os.environ, "BUILDLOG_SCOPE": "0", "XDG_STATE_HOME": str(root / "state"),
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
                for name in ("detached_runs.conf", "shutdown.conf"):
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
                self.wait_for_finishes([path], lambda: not pin.exists() and not path.with_suffix(".exit").exists())
                status = 137 if command in ("resistant leader", "unreadable identity") else 143
                saved = detached_run_record.read_detached_record(path)
                self.assertEqual((saved["status"], saved.get("exit_code")), ("finished", status))
                self.assertEqual(source_finished.read_text(), f"{status}\n")
                if command == "resistant descendant":
                    self.assertIsInstance(process_start.process_start(int(descendant.read_text())),
                                          (process_start.Gone, process_start.Zombie))
                self.assertEqual(retry.exists(), command == "unreadable identity")

    def test_the_finisher_retries_when_the_first_finish_cannot_import(self) -> None:
        with tempfile.TemporaryDirectory(prefix="waiter-", dir="/tmp") as directory:
            root = Path(directory)
            address = root / "import-failed"
            repaired = root / "repaired"
            source = f"""from pathlib import Path
if sys.argv[1] == 'finish' and not Path({str(repaired)!r}).exists():
    import socket
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(20)
        peer.connect({str(address)!r})
        peer.sendall(b'x')
        peer.recv(1)
    raise ImportError('fixture completion import failed')
from scripts.agents import detached_runs
raise SystemExit(detached_runs.main(sys.argv[1:]))
"""
            entry = private_waiter(root / "tools/scripts", source).with_name("detached_runs.py")
            environment = {**os.environ, "BUILDLOG_SCOPE": "0", "XDG_STATE_HOME": str(root / "state"),
                           "SHUTDOWN_STATE_DIR": str(root / "shutdown")}
            with (isolated_staff_file(root / "staff.json", environment), patch.dict(os.environ, environment),
                  patch.object(detached_runs, "__file__", str(entry)),
                  patch.object(detached_runs, "caller_from_environment",
                               return_value=detached_runs.DirectorCaller("fixture", staff.StaffId("fixture"))),
                  socket.socket(socket.AF_UNIX) as failed):
                failed.bind(str(address))
                failed.listen()
                failed.settimeout(20)
                write_text_atomic(root / "staff.json", '{"schema": 2, "rows": []}')
                _ = copy_config_file_fixture(CONFIG, Path(os.environ["CONF_DIR"]) / CONFIG.name)
                self.assertEqual(detached_runs.main(["start", "--session-dir", directory, "--",
                                                    "sh", "-c", "printf 'recorded output'; exit 23"]), 0)
                path, = (root / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
                log = path.with_suffix(".log")
                with failed.accept()[0] as connection:
                    connection.settimeout(20)
                    self.assertEqual(connection.recv(1), b"x")
                    self.assertEqual(path.with_suffix(".exit").read_text(), "23\n")
                    self.assertIn("recorded output", log.read_text())
                    repaired.touch()
                self.wait_for_finishes([path], lambda: not path.with_suffix(".exit").exists())
                saved = detached_run_record.read_detached_record(path)
                self.assertEqual((saved["status"], saved.get("exit_code")), ("finished", 23))
                self.assertIn("fixture completion import failed", log.read_text())

    def test_a_dead_finisher_is_started_again_and_delivers(self) -> None:
        self.check_folder_finisher(interrupt=True)

    def test_two_waiters_start_one_finisher(self) -> None:
        self.check_folder_finisher(interrupt=False)

    def test_a_saved_exit_finishes_while_delivery_in_its_folder_is_blocked(self) -> None:
        self.check_blocked_delivery(other_folder=False)

    def test_two_run_folders_finish_and_deliver_in_parallel(self) -> None:
        self.check_blocked_delivery(other_folder=True)

    def check_blocked_delivery(self, *, other_folder: bool) -> None:
        with tempfile.TemporaryDirectory(prefix="finisher-", dir="/tmp") as directory:
            root = Path(directory)
            queue = root / "state/detached-runs"
            queue.mkdir(parents=True)
            address = root / "delivery"
            entry = self.delivery_fixture(root, f"""
if path.stem == 'first':
    import socket
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(20)
        peer.connect({str(address)!r})
        peer.sendall(b'x')
        peer.recv(1)
""")
            config = root / "conf"
            config.mkdir()
            _ = copy_config_file_fixture(CONFIG, config / CONFIG.name)
            with (patch.dict(os.environ, {"XDG_STATE_HOME": str(queue.parent), "CONF_DIR": str(config)}),
                  patch.object(detached_runs, "__file__", str(entry)),
                  socket.socket(socket.AF_UNIX) as blocked):
                blocked.bind(str(address))
                blocked.listen()
                blocked.settimeout(20)
                first = self.queue_exit(root / "one", queue, entry, "first")
                self.assertEqual(detached_runs.main(["finish-pending"]), 0)
                with blocked.accept()[0] as connection:
                    connection.settimeout(20)
                    self.assertEqual(connection.recv(1), b"x")
                    second = self.queue_exit(root / ("two" if other_folder else "one"), queue, entry, "second")
                    self.assertEqual(detached_runs.main(["finish-pending"]), 0)
                    self.wait_for_finishes([second], lambda: not second.with_suffix(".exit").exists())
                    saved = detached_run_record.read_detached_record(second)
                    self.assertEqual((saved["status"], saved.get("exit_code")), ("finished", 23))
                    self.assertFalse(second.with_suffix(".command-active").exists())
                    if other_folder:
                        self.wait_for_finishes([second], lambda: bool(
                            detached_run_record.read_detached_record(second).get("delivery")))
                    else:
                        self.assertFalse(saved.get("delivery"))
                    self.assertFalse(detached_run_record.read_detached_record(first).get("delivery"))
                    connection.sendall(b"x")
                self.wait_for_folder_cleanup([first, second], queue)
                notices = (root / "delivered").read_text().splitlines()
                self.assertEqual(notices, ["second", "first"] if other_folder else ["first", "second"])
                self.assertCountEqual((root / "finished").read_text().splitlines(), ["first", "second"])

    def test_a_deferred_delivery_retries_in_its_own_process(self) -> None:
        with tempfile.TemporaryDirectory(prefix="finisher-", dir="/tmp") as directory:
            root = Path(directory)
            queue = root / "state/detached-runs"
            queue.mkdir(parents=True)
            attempts = root / "attempts"
            entry = self.delivery_fixture(root, f"""
attempts = Path({str(attempts)!r})
with attempts.open('a') as output:
    output.write(str(os.getpid()) + chr(10))
if len(attempts.read_text().splitlines()) == 1:
    return detached_runs.FINISH_RETRY
""")
            config = root / "conf"
            config.mkdir()
            _ = copy_config_file_fixture(CONFIG, config / CONFIG.name)
            with (patch.dict(os.environ, {"XDG_STATE_HOME": str(queue.parent), "CONF_DIR": str(config)}),
                  patch.object(detached_runs, "__file__", str(entry))):
                path = self.queue_exit(root, queue, entry, "deferred")
                self.assertEqual(detached_runs.main(["finish-pending"]), 0)
                self.wait_for_folder_cleanup([path], queue)
                first, second = attempts.read_text().splitlines()
                self.assertEqual(first, second)
                self.assertEqual((root / "finished").read_text().splitlines(), ["deferred"])
                self.assertEqual((root / "delivered").read_text().splitlines(), ["deferred"])

    def delivery_fixture(self, root: Path, attempt: str) -> Path:
        from textwrap import indent

        source = f"""import os
from pathlib import Path
from scripts.agents import detached_runs
detached_runs.__file__ = __file__
if sys.argv[1] == 'finish':
    with Path({str(root / "finished")!r}).open('a') as out:
        out.write(Path(sys.argv[2]).stem + chr(10))
def deliver(path, record):
{indent(attempt, "    ")}
    with Path({str(root / "delivered")!r}).open('a') as out:
        out.write(path.stem + chr(10))
    detached_runs._save_delivery(path, 'delivered to fixture', if_current='')
    return 0
detached_runs._attempt_finished_delivery = deliver
raise SystemExit(detached_runs.main(sys.argv[1:]))
"""
        return private_waiter(root / "tools/scripts", source).with_name("detached_runs.py")

    def queue_exit(self, session: Path, queue: Path, entry: Path, name: str) -> Path:
        runs = session / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir(parents=True, exist_ok=True)
        path = runs / f"{name}.json"
        record: detached_runs.RunRecord = {
            "run_id": name, "status": "running", "session_dir": str(session), "worker": "fixture", "staff_id": "",
            "label": name, "command": ["true"], "log": str(path.with_suffix(".log")), "started_at": 0.0,
            "pid": 0, "director_dir": str(session), "done_message_file": "", "machine_finisher": True,
            "finish_source_root": str(entry.parents[2]),
        }
        write_text_atomic(path, json.dumps(record))
        path.with_suffix(".command-active").touch()
        (queue / path.name).symlink_to(path)
        write_text_atomic(path.with_suffix(".exit"), "23\n")
        return path

    def check_folder_finisher(self, *, interrupt: bool) -> None:
        with tempfile.TemporaryDirectory(prefix="waiter-", dir="/tmp") as directory:
            root = Path(directory)
            queue = root / "state/detached-runs"
            queue.mkdir(parents=True)
            runs = root / detached_runs.DETACHED_RUNS_DIR
            runs.mkdir()
            finished = root / "finished"
            delivered = root / "delivered"
            interrupted = root / "interrupted"
            source = f"""import os, signal
from pathlib import Path
from scripts.agents import detached_runs
detached_runs.__file__ = __file__
if sys.argv[1] == 'finish-folder':
    if {interrupt!r} and not Path({str(interrupted)!r}).exists():
        Path({str(interrupted)!r}).touch()
        os.kill(os.getpid(), signal.SIGKILL)
if sys.argv[1] == 'finish':
    with Path({str(finished)!r}).open('a') as out:
        out.write(Path(sys.argv[2]).stem + chr(10))
def deliver(path, record):
    with Path({str(delivered)!r}).open('a') as out:
        out.write(path.stem + chr(10))
    detached_runs._save_delivery(path, 'delivered to fixture', if_current='')
    return 0
detached_runs._attempt_finished_delivery = deliver
raise SystemExit(detached_runs.main(sys.argv[1:]))
"""
            entry = private_waiter(root / "tools/scripts", source).with_name("detached_runs.py")
            environment = {**os.environ, "BUILDLOG_SCOPE": "0", "XDG_STATE_HOME": str(queue.parent)}
            with (isolated_staff_file(root / "staff.json", environment), patch.dict(os.environ, environment),
                  patch.object(detached_runs, "__file__", str(entry)),
                  (queue / ".finish.lock").open("a") as legacy, (runs / ".finish.lock").open("a") as folder):
                fcntl.flock(legacy, fcntl.LOCK_EX)
                fcntl.flock(folder, fcntl.LOCK_EX)
                director = fixture_member("showrunner", name="waiter-fixture")
                _ = copy_config_file_fixture(CONFIG, Path(os.environ["CONF_DIR"]) / CONFIG.name)
                for number in range(1 if interrupt else 2):
                    with patch.object(detached_runs, "caller_from_environment",
                                      return_value=detached_runs.DirectorCaller(director.name, director.id)):
                        self.assertEqual(detached_runs.main(["start", "--session-dir", directory,
                                                            "--", "echo", str(number)]), 0)
                paths = sorted(runs.glob("*.json"))
                self.wait_for_finishes(paths, lambda: all(path.with_suffix(".exit").exists() for path in paths))
                self.assertFalse(finished.exists())
                fcntl.flock(folder, fcntl.LOCK_UN)
                self.wait_for_finishes(paths, lambda: all(
                    detached_run_record.read_detached_record(path).get("delivery") for path in paths))
                self.assertEqual(finished.read_text().splitlines(), [path.stem for path in paths])
                self.assertEqual(delivered.read_text().splitlines(), [path.stem for path in paths])
                self.assertEqual(interrupted.exists(), interrupt)
                self.wait_for_folder_cleanup(paths, queue)

    def wait_for_folder_cleanup(self, paths: list[Path], queue: Path) -> None:
        """Wait for all jobs and launchers to release the fixture files."""
        def drained() -> bool:
            if any((queue / path.name).is_symlink() or (queue / path.with_suffix(".delivery-job").name).is_symlink()
                   for path in paths):
                return False
            for folder in {path.parent for path in paths}:
                with (folder / ".finish.lock").open("a") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return False
            return True

        self.wait_for_finishes(paths, drained)

    def wait_for_finishes(self, paths: list[Path], ready: Callable[[], bool]) -> None:
        try:
            wait_until(ready, paths[0].parent, timeout=30)
        except TimeoutError as error:
            logs = "\n".join(path.with_suffix(".log").read_text() for path in paths)
            self.fail(f"{error}\n{logs}\n{getattr(self, 'seen_dbg', '')}")

    def test_director_start_module_budget(self) -> None:
        with tempfile.TemporaryDirectory(prefix="waiter-", dir="/tmp") as directory:
            root = Path(directory)
            environment = {**os.environ, "BUILDLOG_SCOPE": "0", "XDG_STATE_HOME": str(root / "state"),
                           "SHUTDOWN_STATE_DIR": str(root / "shutdown")}
            with isolated_staff_file(root / "staff.json", environment):
                parent = fixture_member("showrunner", name="waiter-fixture")
                environment.update(CODEX_THREAD_ID=parent.current_session, CLAUDE_CODE_SESSION_ID="")
                _ = copy_config_file_fixture(CONFIG, Path(environment["CONF_DIR"]) / CONFIG.name)
                runs = root / detached_runs.DETACHED_RUNS_DIR
                runs.mkdir()
                old_path = runs / "old-result.json"
                old: detached_runs.RunRecord = {
                    "run_id": old_path.stem, "status": "finished", "session_dir": directory, "worker": "old-worker",
                    "staff_id": "old-owner", "label": "old result", "log": str(old_path.with_suffix(".log")),
                    "command": ["true"], "started_at": 0, "pid": 0, "director_dir": directory,
                    "done_message_file": "", "exit_code": 1,
                    "delivery": detached_runs.FAILED_RESULT_PUSH + "fixture failure",
                }
                write_text_atomic(old_path, json.dumps(old))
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
                    with (runs / f".{old_path.stem}.delivery.lock").open("a") as delivery_lock:
                        fcntl.flock(delivery_lock, fcntl.LOCK_EX)
                        try:
                            start_modules = module_budget.loaded_modules(SCRIPT, command, environment)
                            with ready.accept()[0]:
                                path = next(path for path in runs.glob("*.json") if path != old_path)
                                saved = detached_run_record.read_detached_record(path)
                                self.assertNotIn("exit_code", saved)
                        finally:
                            old["delivery"] = "sent: fixture receipt"
                            write_text_atomic(old_path, json.dumps(old))
                    self.assertEqual(module_budget.extra_modules(start_modules, detached_runs.START_MODULES), [])
                    count = sum(module.startswith("scripts.") for module in start_modules)
                    print(f"start: {count} repo modules")
                wait_until(lambda: not old_path.exists(), runs)
                self.wait_for_finishes([path], lambda: detached_run_record.read_detached_record(path)["status"]
                                       == "finished" and not path.with_suffix(".exit").exists())
                self.assertEqual(detached_run_record.read_detached_record(path).get("exit_code"), 23)
