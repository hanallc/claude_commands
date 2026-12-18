"""Check the shell waiter's memory, module budgets, and result recovery."""

from collections.abc import Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
import ctypes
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
from types import SimpleNamespace
from typing import Callable, cast
from unittest.mock import patch

from scripts.agents import detached_run_process, detached_run_record, detached_runs
from scripts.agents.detached_wait_test_support import private_run_roots, private_waiter
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import conf, module_budget, process_group, process_start
from scripts.lib.atomic_file import write_text_atomic
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lint.memory_test_support import copy_config_file_fixture
from scripts.message import darwin_test_processes
from scripts.message.process_test_support import OWNERS, direct_children, fixture_descendant_programs
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, isolated_staff_file

SCRIPT = Path(detached_runs.__file__).resolve()
CONFIG = SCRIPT.parents[2] / "config/detached_runs.conf"



def locale_environment(environment: dict[str, str]) -> dict[str, str]:
    """The locale variables and the waiter's locale note."""
    return {key: value for key, value in environment.items()
            if key.startswith("LC_") or key in ("LANG", "LANGUAGE", detached_runs.WAIT_LOCALE)}


@contextmanager
def fixture_launchers() -> Generator[None]:
    """Keep each launcher until it releases its private files."""
    spawn = cast(Callable[..., subprocess.Popen[bytes]], subprocess.Popen)
    with ExitStack() as children:
        def launch(command: list[str], **options: object) -> subprocess.Popen[bytes]:
            process = spawn(command, **options)
            _ = children.callback(process.wait, timeout=30)
            return process

        with patch.object(subprocess, "Popen", new=launch):
            yield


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
    with tempfile.TemporaryDirectory(prefix=prefix, dir="/tmp") as directory, ExitStack() as cleanup:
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
    def test_a_gate_module_and_its_waiter_use_private_run_roots(self) -> None:
        from scripts.production import gate

        with tempfile.TemporaryDirectory(prefix="finisher-", dir="/tmp") as directory:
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
            fixture = root / "fixture"
            environment.update(private_run_roots(fixture))
            queue = fixture / "state" / detached_runs.FINISH_QUEUE_NAME
            queue.mkdir(parents=True)
            entry = self.delivery_fixture(fixture, "pass")
            path = self.queue_exit(fixture / "run", queue, entry, "fixture")
            with (patch.dict(os.environ, environment, clear=True),
                  patch.object(detached_runs, "__file__", str(entry)),
                  patch.object(detached_runs, "command_start", return_value=0),
                  patch.object(subprocess, "Popen") as launch):
                self.assertEqual(detached_runs.main(["start", "--session-dir", str(path.parent.parent), "--", "true"]), 0)
                launch.assert_called_once()
                child = cast(dict[str, str], launch.call_args.kwargs["env"])
                self.assertEqual(child["HOME"], str(fixture))
                self.assertEqual(child["XDG_STATE_HOME"], str(fixture / "state"))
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
        with waiter_directory(prefix="waiter-pin-") as directory:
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

    def test_a_finish_usage_error_removes_the_automatic_queue_entry(self) -> None:
        with tempfile.TemporaryDirectory(prefix="finisher-", dir="/tmp") as directory:
            root = Path(directory)
            attempts = root / "attempts"
            source = f"""from pathlib import Path
from scripts.agents import detached_runs
detached_runs.__file__ = __file__
if sys.argv[1] == 'finish':
    with Path({str(attempts)!r}).open('a') as attempts:
        attempts.write('finish' + chr(10))
    detached_runs.main(['finish', sys.argv[2], '--obsolete'])
def deliver(path, record):
    with Path({str(root / 'delivered')!r}).open('a') as out:
        out.write(str(record['exit_code']) + chr(10))
    detached_runs._save_delivery(path, 'delivered to fixture', if_current='')
    return 0
detached_runs._attempt_finished_delivery = deliver
raise SystemExit(detached_runs.main(sys.argv[1:]))
"""
            entry = private_waiter(root / "tools/scripts", source).with_name("detached_runs.py")
            queue = root / "state" / detached_runs.FINISH_QUEUE_NAME
            queue.mkdir(parents=True)
            config = root / "conf"
            config.mkdir()
            _ = copy_config_file_fixture(CONFIG, config / CONFIG.name)
            with (patch.dict(os.environ, {**private_run_roots(root), "CONF_DIR": str(config)}),
                  patch.object(detached_runs, "__file__", str(entry)), fixture_launchers()):
                path = self.queue_exit(root, queue, entry, "bad-usage")
                self.assertEqual(detached_runs.main(["finish-pending"]), 0)
                self.wait_for_folder_cleanup([path], queue)
                self.assertEqual(detached_runs.main(["finish-pending"]), 0)
                self.assertEqual(detached_run_record.read_detached_record(path)["status"], "finished")
                self.assertFalse(path.with_suffix(".exit").exists())
                self.assertEqual((root / "delivered").read_text().splitlines(), ["23"])
                self.assertEqual(attempts.read_text().splitlines(), ["finish"])
                self.assertIn("unrecognized arguments: --obsolete", path.with_suffix(".log").read_text())

    def test_a_queued_finish_uses_the_active_code_with_an_old_saved_source(self) -> None:
        with tempfile.TemporaryDirectory(prefix="finisher-", dir="/tmp") as directory:
            root = Path(directory)
            old = private_waiter(root / "old/scripts", f"""from pathlib import Path
Path({str(root / "old-called")!r}).touch()
raise SystemExit(2)
""").with_name("detached_runs.py")
            entry = self.delivery_fixture(root, "pass")
            queue = root / "state" / detached_runs.FINISH_QUEUE_NAME
            queue.mkdir(parents=True)
            config = root / "conf"
            config.mkdir()
            _ = copy_config_file_fixture(CONFIG, config / CONFIG.name)
            with (patch.dict(os.environ, {**private_run_roots(root), "CONF_DIR": str(config)}),
                  patch.object(detached_runs, "__file__", str(entry)), fixture_launchers()):
                path = self.queue_exit(root, queue, old, "old-source")
                self.assertEqual(detached_runs.main(["finish-pending"]), 0)
                self.wait_for_folder_cleanup([path], queue)
                saved = detached_run_record.read_detached_record(path)
                self.assertEqual((saved["status"], saved.get("exit_code")), ("finished", 23))
                self.assertEqual((root / "finished").read_text().splitlines(), ["old-source"])
                self.assertFalse((root / "old-called").exists())

    def test_the_queue_moves_while_a_legacy_folder_lock_is_held(self) -> None:
        with tempfile.TemporaryDirectory(prefix="finisher-", dir="/tmp") as directory:
            root = Path(directory)
            queue = root / "state" / detached_runs.FINISH_QUEUE_NAME
            old = queue.with_name("detached-runs")
            old.mkdir(parents=True)
            index = old / "failed-slice-stops.json"
            write_text_atomic(index, "[]\n")
            entry = self.delivery_fixture(root, "pass")
            path = self.queue_exit(root, old, entry, "moved")
            note = old / f"{path.stem}.signaled"
            note.touch()
            entries = (old / path.name, note)
            inodes = [file.lstat().st_ino for file in entries]
            before = path.read_bytes()
            config = root / "conf"
            config.mkdir()
            _ = copy_config_file_fixture(CONFIG, config / CONFIG.name)
            environment = {**os.environ, **private_run_roots(root), "CONF_DIR": str(config)}
            stray = f"""import fcntl, os, subprocess, sys
from pathlib import Path
runs = Path({str(path.parent)!r})
with (runs / '.finish.lock').open('a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print('ready', flush=True)
    if sys.stdin.readline() == 'moved\\n':
        old = Path({str(old)!r})
        print(sorted(file.name for file in old.iterdir()), flush=True)
        if Path({str(note)!r}).is_file():
            print('would send SIGTERM', flush=True)
        raise SystemExit(subprocess.run([sys.executable, {str(entry)!r}, 'finish-folder', str(runs),
                                         str(lock.fileno())], pass_fds=(lock.fileno(),)).returncode)
"""
            with (patch.dict(os.environ, environment, clear=True),
                  patch.object(detached_runs, "__file__", str(entry)),
                  subprocess.Popen([sys.executable, "-c", stray], env=environment, text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child):
                assert child.stdout is not None
                self.assertTrue(select.select([child.stdout], [], [], 20)[0])
                self.assertEqual(child.stdout.readline(), "ready\n")
                detached_runs._move_finish_queue()  # pyright: ignore[reportPrivateUsage]
                detached_runs._move_finish_queue()  # pyright: ignore[reportPrivateUsage]
                self.assertEqual([file.lstat().st_ino for file in (queue / entry.name for entry in entries)], inodes)
                self.assertEqual((queue / path.name).readlink(), path)
                self.assertEqual(child.communicate("moved\n", timeout=20)[0], "['failed-slice-stops.json']\n")
                self.assertEqual(index.read_text(), "[]\n")
                self.assertEqual(child.returncode, 0)
                self.assertEqual(path.read_bytes(), before)
                with fixture_launchers():
                    self.assertEqual(detached_runs.main(["finish-pending"]), 0)
                    self.wait_for_folder_cleanup([path], queue)
                self.assertFalse((queue / note.name).exists())
                self.assertEqual((root / "finished").read_text().splitlines(), ["moved"])

    def test_first_drain_bounds_the_delivery_folders(self) -> None:
        with tempfile.TemporaryDirectory(prefix="finisher-", dir="/tmp") as directory:
            root = Path(directory)
            queue = root / "state" / detached_runs.FINISH_QUEUE_NAME
            queue.mkdir(parents=True)
            config = root / "conf"
            config.mkdir()
            _ = copy_config_file_fixture(CONFIG, config / CONFIG.name)
            paths: list[Path] = []
            for number in range(70):
                path = root / f"run-{number}" / "detached_runs" / f"result-{number}.json"
                path.parent.mkdir(parents=True)
                write_text_atomic(path, "{}")
                (queue / path.with_suffix(".delivery-job").name).symlink_to(path)
                paths.append(path)

            live: set[Path] = set()
            launched: list[Path] = []
            peak = 0

            def wake(*, record: Path) -> object:
                nonlocal peak
                launched.append(record)
                live.add(record)
                peak = max(peak, len(live))
                return SimpleNamespace(poll=lambda: None if record in live else 0)

            def finish_one(_delay: float) -> None:
                path = min(live)
                live.remove(path)
                (queue / path.with_suffix(".delivery-job").name).unlink()

            with (patch.dict(os.environ, {**private_run_roots(root), "CONF_DIR": str(config)}),
                  patch.object(detached_runs, "_wake_finisher", side_effect=wake),
                  patch("scripts.lib.release_waiter.local_release_waiter",
                        return_value=nullcontext(SimpleNamespace(arm=lambda: None, wait=finish_one)))):
                self.assertEqual(detached_runs.main(["drain-results"]), 0)
                limit = conf.read("detached_runs").whole("live_run_limit")
            self.assertEqual(peak, limit)
            self.assertCountEqual(launched, paths)

    def test_a_dead_finisher_is_started_again_and_delivers(self) -> None:
        self.check_folder_finisher(interrupt=True)

    def test_two_waiters_start_one_finisher(self) -> None:
        self.check_folder_finisher(interrupt=False)

    def test_a_saved_exit_finishes_while_delivery_in_its_folder_is_blocked(self) -> None:
        self.check_blocked_delivery(other_folder=False)

    def test_fresh_exit_notifies_within_one_minute_while_another_folder_is_blocked(self) -> None:
        self.check_blocked_delivery(other_folder=True)

    def test_another_worker_receives_a_result_while_the_first_worker_is_blocked(self) -> None:
        self.check_blocked_delivery(other_folder=False, other_worker=True)

    def check_blocked_delivery(self, *, other_folder: bool, other_worker: bool = False) -> None:
        with tempfile.TemporaryDirectory(prefix="finisher-", dir="/tmp") as directory:
            root = Path(directory)
            queue = root / "state" / detached_runs.FINISH_QUEUE_NAME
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
            with (patch.dict(os.environ, {**private_run_roots(root), "CONF_DIR": str(config)}),
                  patch.object(detached_runs, "__file__", str(entry)),
                  fixture_launchers(), socket.socket(socket.AF_UNIX) as blocked):
                blocked.bind(str(address))
                blocked.listen()
                blocked.settimeout(20)
                first = self.queue_exit(root / "one", queue, entry, "first")
                self.assertEqual(detached_runs.main(["finish-pending"]), 0)
                with blocked.accept()[0] as connection:
                    connection.settimeout(20)
                    self.assertEqual(connection.recv(1), b"x")
                    started = time.monotonic()
                    second = self.queue_exit(root / ("two" if other_folder else "one"), queue, entry, "second",
                                             owner="other" if other_worker else "")
                    _ = detached_runs._wake_finisher(record=second)  # pyright: ignore[reportPrivateUsage]
                    self.wait_for_finishes([second], lambda: not second.with_suffix(".exit").exists())
                    saved = detached_run_record.read_detached_record(second)
                    self.assertEqual((saved["status"], saved.get("exit_code")), ("finished", 23))
                    self.assertFalse(second.with_suffix(".command-active").exists())
                    if other_folder or other_worker:
                        self.wait_for_finishes([second], lambda: bool(
                            detached_run_record.read_detached_record(second).get("delivery")))
                        self.assertLess(time.monotonic() - started, 60)
                        self.assertEqual((root / "delivered").read_text().splitlines(), ["second"])
                    else:
                        self.assertFalse(saved.get("delivery"))
                    self.assertFalse(detached_run_record.read_detached_record(first).get("delivery"))
                    connection.sendall(b"x")
            self.wait_for_folder_cleanup([first, second], queue)
            notices = (root / "delivered").read_text().splitlines()
            self.assertEqual(notices, ["second", "first"] if other_folder or other_worker else ["first", "second"])
            self.assertCountEqual((root / "finished").read_text().splitlines(), ["first", "second"])

    @unittest.skipUnless(Path("/proc/self/status").is_file(), "RSS measurement requires Linux.")
    def test_peak_rss_for_seventy_saved_exits(self) -> None:
        from scripts.lint.memory_admit import process_memory

        with tempfile.TemporaryDirectory(prefix="finisher-", dir="/tmp") as directory:
            root = Path(directory)
            queue = root / "state" / detached_runs.FINISH_QUEUE_NAME
            queue.mkdir(parents=True)
            _ = write_config_fixture(root / "conf" / CONFIG.name, "live_run_limit=3\n")
            entry = self.delivery_fixture(root, """
import resource
with (path.parent.parent / 'peak').open('w') as output:
    output.write(str(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss))
""")
            paths = [self.queue_exit(root / str(index), queue, entry, str(index)) for index in range(70)]
            environment = {**os.environ, **private_run_roots(root)}
            peak = 0
            with subprocess.Popen([sys.executable, str(entry), "drain-results"], env=environment) as drain:
                descriptor = process_group.open_descendant_pidfd(drain.pid)
                try:
                    while not select.select([descriptor], [], [], 0.02)[0]:
                        try:
                            children = fixture_descendant_programs(drain)
                        except ProcessLookupError:
                            break
                        with ExitStack() as handles:
                            owned = {drain.pid}
                            for pid in children:
                                try:
                                    handle = process_group.open_descendant_pidfd(pid)
                                except (FileNotFoundError, ProcessLookupError):
                                    continue
                                _ = handles.callback(os.close, handle)
                                owned.add(pid)
                            peak = max(peak, process_memory(owned).bytes // 1024)
                finally:
                    os.close(descriptor)
            self.assertEqual(drain.returncode, 0)
            self.assertCountEqual((root / "delivered").read_text().splitlines(), [path.stem for path in paths])
            delivery = max(int((path.parent.parent / "peak").read_text()) for path in paths)
            self.assertGreater(peak, delivery)
            print(f"L2965 peak RSS in KiB, one delivery {delivery}, first drain {peak}", file=sys.__stdout__, flush=True)

    def test_drain_skips_an_already_delivered_result_after_a_failed_alert(self) -> None:
        with tempfile.TemporaryDirectory(prefix="finisher-", dir="/tmp") as directory:
            root = Path(directory)
            queue = root / "state" / detached_runs.FINISH_QUEUE_NAME
            queue.mkdir(parents=True)
            _ = write_config_fixture(root / "conf" / CONFIG.name, "live_run_limit=3\n")
            entry = private_waiter(root / "tools/scripts", """
from pathlib import Path
from scripts.agents import detached_runs
detached_runs.__file__ = __file__
def unexpected(*args, **kwargs):
    Path(__file__).with_name("unexpected").touch()
    raise AssertionError("The finisher repeated a delivery or alert.")
detached_runs.deliver_in_fresh_process = unexpected
detached_runs.deliver = unexpected
detached_runs._send_failed_push_alert = unexpected
raise SystemExit(detached_runs.main(sys.argv[1:]))
""").with_name("detached_runs.py")
            path = self.queue_exit(root, queue, entry, "5bed")
            record = cast(dict[str, object], json.loads(path.read_text()))
            record.update(status="finished", exit_code=23, delivery="already delivered: 5bed",
                          push_alert_failed_sends=1, completion_pending=False, shell_waiter=True)
            write_text_atomic(path, json.dumps(record))
            _ = subprocess.run([sys.executable, str(entry), "drain-results"], check=True, timeout=30,
                               env={**os.environ, **private_run_roots(root)})
            self.assertFalse(entry.with_name("unexpected").exists())
            self.assertFalse(path.with_suffix(".exit").exists(), path.with_suffix(".log").read_text())
            self.assertFalse((queue / path.name).is_symlink())
            self.assertFalse((queue / "5bed.delivery-job").is_symlink())
            self.assertEqual(json.loads(path.read_text()), record)

    def test_a_gate_ignores_inherited_state_and_links_outside_its_private_folder(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            caller = root / "caller"
            gate = root / "gate"
            entry = self.delivery_fixture(gate, "pass")
            queue = caller / "state" / detached_runs.FINISH_QUEUE_NAME
            queue.mkdir(parents=True)
            path = self.queue_exit(caller, queue, entry, "outside")
            private = gate / "state" / detached_runs.FINISH_QUEUE_NAME
            private.mkdir(parents=True)
            (private / path.name).symlink_to(path)
            with (patch.dict(os.environ, {**private_run_roots(caller), "DEVTOOLS_TEST_RUN_FOLDER": str(gate)}),
                  patch.object(detached_runs, "__file__", str(entry)), patch.object(subprocess, "Popen") as launch):
                self.assertEqual(detached_runs.main(["finish-pending"]), 0)
                self.assertEqual(detached_runs.main(["finish", str(path), "--save-only"]), 2)
                launch.assert_not_called()
            self.assertEqual(path.with_suffix(".exit").read_text(), "23\n")
            self.assertEqual((queue / path.name).readlink(), path)

    def test_direct_cleanup_cannot_reap_or_prune_outside_the_private_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            caller = root / "caller"
            gate = root / "gate"
            entry = self.delivery_fixture(gate, "pass")
            queue = caller / "state" / detached_runs.FINISH_QUEUE_NAME
            queue.mkdir(parents=True)
            path = self.queue_exit(caller, queue, entry, "outside")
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

    def test_a_worker_receives_the_waiting_result_before_its_next_result(self) -> None:
        with tempfile.TemporaryDirectory(prefix="finisher-", dir="/tmp") as directory:
            root = Path(directory)
            queue = root / "state" / detached_runs.FINISH_QUEUE_NAME
            queue.mkdir(parents=True)
            entry = self.delivery_fixture(root, f"""
with Path({str(root / "order")!r}).open("a") as out:
    out.write(path.stem + chr(10))
if path.stem == "first" and not record.get("delivery"):
    detached_runs._save_delivery(path, detached_runs.WORKER_READINESS_PENDING, if_current="")
    return detached_runs.FINISH_RETRY
""")
            config = root / "conf"
            config.mkdir()
            _ = copy_config_file_fixture(CONFIG, config / CONFIG.name)
            with (patch.dict(os.environ, private_run_roots(root)), patch.object(detached_runs, "__file__", str(entry)),
                  fixture_launchers()):
                owner = staff.StaffId("fixture")
                paths = [self.queue_exit(root, queue, entry, name, owner=owner) for name in ("first", "second")]
                _ = subprocess.run([sys.executable, str(entry), "drain-results"], check=True, timeout=30)
                self.assertEqual((root / "order").read_text().splitlines(), ["first"])
                self.assertFalse((root / "delivered").exists())
                self.assertEqual(detached_run_record.read_detached_record(paths[0]).get("delivery"),
                                 detached_runs.WORKER_READINESS_PENDING)
                detached_runs.resume_pending_worker_results(root, owner)
                self.wait_for_folder_cleanup(paths, queue)
                self.assertEqual((root / "order").read_text().splitlines(), ["first", "first", "second"])
                self.assertEqual((root / "delivered").read_text().splitlines(), ["first", "second"])

    def test_a_finish_configuration_error_stops_other_workers_in_the_folder(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            queue = root / "state" / detached_runs.FINISH_QUEUE_NAME
            queue.mkdir(parents=True)
            entry = self.delivery_fixture(root, "pass")
            first = self.queue_exit(root, queue, entry, "first", owner="one")
            second = self.queue_exit(root, queue, entry, "second", owner="two")
            runs = first.parent
            with (patch.dict(os.environ, {**private_run_roots(root), "CONF_DIR": str(CONFIG.parent)}),
                  (runs / detached_runs.FOLDER_FINISH_LOCK).open("a") as lock,
                  patch.object(detached_runs, "_finish_queued", return_value=os.EX_CONFIG) as finish,
                  patch.object(detached_runs, "_wake_finisher") as launch):
                self.assertEqual(detached_runs.main(["finish-folder", str(runs), str(lock.fileno())]), os.EX_CONFIG)
                finish.assert_called_once_with(first)
                fcntl.flock(lock, fcntl.LOCK_UN)
                finish.reset_mock()
                self.assertEqual(detached_runs.main(["drain-results"]), 0)
                finish.assert_called_once_with(first)
                launch.assert_not_called()
                self.assertEqual(second.with_suffix(".exit").read_text(), "23\n")

    def test_a_folder_wake_reads_only_the_changed_delivery_job(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            queue = root / "state" / detached_runs.FINISH_QUEUE_NAME
            queue.mkdir(parents=True)
            entry = self.delivery_fixture(root, "pass")
            paths = [self.queue_exit(root, queue, entry, name) for name in ("first", "second")]
            runs = paths[0].parent
            for path in paths:
                record = detached_run_record.read_detached_record(path)
                record.update(status="finished", exit_code=23)
                write_text_atomic(path, json.dumps(record))
                path.with_suffix(".exit").unlink()
                _ = (queue / path.name).rename(queue / path.with_suffix(".delivery-job").name)

            def launch(path: Path) -> SimpleNamespace:
                (queue / path.with_suffix(".delivery-job").name).unlink()
                return SimpleNamespace(poll=lambda: 0)

            with (patch.dict(os.environ, {**private_run_roots(root), "CONF_DIR": str(CONFIG.parent)}),
                  (runs / detached_runs.FOLDER_FINISH_LOCK).open("a") as lock,
                  patch.object(detached_runs, "_wait_for_results"),
                  patch.object(detached_runs, "_launch_finished_delivery", side_effect=launch) as deliver,
                  patch.object(detached_runs, "_read_record_if_present",
                               wraps=detached_run_record.read_detached_record) as read):
                self.assertEqual(detached_runs.main(["finish-folder", str(runs), str(lock.fileno())]), 0)
            self.assertEqual([item.args[0] for item in deliver.call_args_list], paths)
            self.assertEqual([item.args[0] for item in read.call_args_list], paths)

    def test_a_configuration_error_stops_new_deliveries_for_every_worker_in_the_folder(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            queue = root / "state" / detached_runs.FINISH_QUEUE_NAME
            queue.mkdir(parents=True)
            entry = self.delivery_fixture(root, "pass")
            runs = root / detached_runs.DETACHED_RUNS_DIR
            runs.mkdir()

            def ready(name: str, owner: str) -> Path:
                path = self.queue_exit(root, queue, entry, name, owner=owner)
                record = detached_run_record.read_detached_record(path)
                record.update(status="finished", exit_code=23)
                write_text_atomic(path, json.dumps(record))
                path.with_suffix(".exit").unlink()
                _ = (queue / path.name).rename(queue / path.with_suffix(".delivery-job").name)
                return path

            first = ready("first", "one")
            def launch(path: Path) -> SimpleNamespace:
                self.assertEqual(path, first)
                _ = ready("second", "two")
                return SimpleNamespace(poll=lambda: os.EX_CONFIG)

            with (patch.dict(os.environ, {**private_run_roots(root), "CONF_DIR": str(CONFIG.parent)}),
                  (runs / detached_runs.FOLDER_FINISH_LOCK).open("a") as lock,
                  patch.object(detached_runs, "_wait_for_results"),
                  patch.object(detached_runs, "_launch_finished_delivery", side_effect=launch) as spawn):
                self.assertEqual(detached_runs.main(["finish-folder", str(runs), str(lock.fileno())]), os.EX_CONFIG)
            spawn.assert_called_once_with(first)
            self.assertEqual(sorted(path.stem for path in queue.glob("*.delivery-job")), ["first", "second"])

    def test_the_folder_starts_a_new_process_for_each_retry(self) -> None:
        with tempfile.TemporaryDirectory(prefix="finisher-", dir="/tmp") as directory:
            root = Path(directory)
            queue = root / "state" / detached_runs.FINISH_QUEUE_NAME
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
            with (patch.dict(os.environ, {**private_run_roots(root), "CONF_DIR": str(config)}),
                  patch.object(detached_runs, "__file__", str(entry)), fixture_launchers()):
                path = self.queue_exit(root, queue, entry, "deferred")
                self.assertEqual(detached_runs.main(["finish-pending"]), 0)
                self.wait_for_folder_cleanup([path], queue)
                first, second = attempts.read_text().splitlines()
                self.assertNotEqual(first, second)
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
    detached_runs._save_delivery(path, 'delivered to fixture', if_current=record.get('delivery', ''))
    return 0
detached_runs._attempt_finished_delivery = deliver
raise SystemExit(detached_runs.main(sys.argv[1:]))
"""
        return private_waiter(root / "tools/scripts", source).with_name("detached_runs.py")

    def queue_exit(self, session: Path, queue: Path, entry: Path, name: str, *, owner: str = "") -> Path:
        runs = session / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir(parents=True, exist_ok=True)
        path = runs / f"{name}.json"
        record: detached_runs.RunRecord = {
            "run_id": name, "status": "running", "session_dir": str(session), "worker": "fixture", "staff_id": owner,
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
        with waiter_directory(prefix="waiter-") as directory:
            root = Path(directory)
            queue = root / "state" / detached_runs.FINISH_QUEUE_NAME
            queue.mkdir(parents=True)
            queue.with_name("detached-runs").mkdir()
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
            environment = {**os.environ, **private_run_roots(root), "BUILDLOG_SCOPE": "0"}
            with (isolated_staff_file(root / "staff.json", environment), patch.dict(os.environ, environment),
                  patch.object(detached_runs, "__file__", str(entry)),
                  (queue.with_name("detached-runs") / ".finish.lock").open("a") as legacy,
                  (runs / detached_runs.FOLDER_FINISH_LOCK).open("a") as folder):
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
                with (folder / detached_runs.FOLDER_FINISH_LOCK).open("a") as lock:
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
        with waiter_directory(prefix="waiter-") as directory:
            root = Path(directory)
            environment = {**os.environ, **private_run_roots(root), "BUILDLOG_SCOPE": "0"}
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
