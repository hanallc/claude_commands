"""Check the shell waiter's memory, module budgets, and result recovery."""

from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import select
import shutil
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
from scripts.lib.process_supervisor import launch
from scripts.lint.memory_test_support import copy_config_file_fixture
from scripts.message.process_test_support import fixture_descendant_programs
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, isolated_staff_file


SCRIPT = Path(detached_runs.__file__).resolve()
CONFIG = SCRIPT.parents[2] / "config/detached_runs.conf"


@dataclass(frozen=True)
class _Waiter:
    """The detached waiter process that a start command left behind."""

    pid: int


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
                write_text_atomic(staff_path, json.dumps({"schema": 2, "rows": []}))
                processes: list[subprocess.Popen[bytes]] = []
                start = detached_runs._launch_supervisor  # pyright: ignore[reportPrivateUsage]

                def capture(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
                    process = cast(Callable[..., subprocess.Popen[bytes]], start)(*args, **kwargs)
                    processes.append(process)
                    return process

                command = ["sh", "-c", 'printf ready > "$1"; read -r line < "$2"; printf "private output\\n"; exit 23',
                           "fixture-command", str(ready), str(control)]
                with patch.object(detached_runs, "_launch_supervisor", side_effect=capture):
                    self.assertEqual(detached_runs.main(["start", "--session-dir", directory, "--", *command]), 0)
                process, = processes
                with process:
                    path, = (root / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
                    try:
                        self.assertTrue(select.select([ready_pipe], [], [], 20)[0])
                        self.assertEqual(ready_pipe.read(5), b"ready")
                        record = detached_run_record.read_detached_record(path)
                        self.assertIs(detached_run_process.supervisor_match(process.pid, path), True)
                        memory = module_budget.process_memory(process.pid)
                        descendants = fixture_descendant_programs(process)
                        self.assertIn(record.get("command_pid"), descendants)
                        self.assertFalse([name for name in descendants.values() if "python" in name.lower()], descendants)
                        limit = conf.read(config_file).number("waiter.memory_limit_kb")
                        self.assertLessEqual(memory.pss_kb + memory.swap_kb, limit)
                        print(f"waiter memory: RSS {memory.rss_kb} KiB, Pss {memory.pss_kb} KiB, swap {memory.swap_kb} KiB")
                    finally:
                        _ = control_pipe.write(b"done\n")
                        log = path.with_suffix(".log")
                        self.assertEqual(process.wait(timeout=30), 0, log.read_text())
                record = detached_run_record.read_detached_record(path)
                self.assertEqual((record["status"], record.get("exit_code")), ("finished", 23))
                self.assertEqual(record.get("delivery"), "nothing delivered: the run has no staff row")
                self.assertIn("private output", path.with_suffix(".log").read_text())

    def test_verify_waiter_removes_its_pin_after_stop_or_interrupted_handover(self) -> None:
        cases = ((signal.SIGTERM, "leader"), (signal.SIGINT, "leader"), (signal.SIGHUP, "leader"),
                 (signal.SIGTERM, "resistant leader"), (signal.SIGTERM, "resistant descendant"),
                 (signal.SIGTERM, "handover"), (signal.SIGTERM, "waiter gone"),
                 (signal.SIGTERM, "unreadable identity"))
        for number, command in cases:
            with (self.subTest(number=number, command=command),
                  tempfile.TemporaryDirectory(prefix="waiter-pin-", dir="/tmp") as directory):
                root = Path(directory)
                config = root / "conf"
                config.mkdir()
                environment = {**os.environ, "BUILDLOG_SCOPE": "0", "XDG_STATE_HOME": str(root / "state"),
                               "CONF_DIR": str(config), "PYTHONPATH": str(SCRIPT.parents[2])}
                with isolated_staff_file(root / "staff.json", environment):
                    write_text_atomic(root / "staff.json", '{"schema": 2, "rows": []}')
                    for name in ("detached_runs.conf", "shutdown.conf"):
                        _ = copy_config_file_fixture(CONFIG.with_name(name), config / name)
                    self.check_verify_waiter_stop(root, environment, number, command)

    def check_verify_waiter_stop(self, root: Path, environment: dict[str, str],
                                 number: signal.Signals, command: str) -> None:
        pin = root / "verify-scripts.fixture"
        source = root / "source"
        entry = Path("scripts/direct/verify.sh")
        grace_ready, grace_control, escalation = (root / name for name in ("grace-ready", "grace-control", "escalated"))
        for fifo in (grace_ready, grace_control, escalation):
            os.mkfifo(fifo)
        binaries = root / "bin"
        binaries.mkdir()
        pause = binaries / "sleep"
        write_text_atomic(pause, f"""#!/bin/sh
if mkdir '{root / "grace-began"}' 2>/dev/null; then
    printf ready > '{grace_ready}'
    read -r resume < '{grace_control}'
else
    exec {shutil.which("sleep")} "$@"
fi
""")
        pause.chmod(0o755)
        production_import = f"sys.argv[0] = {str(SCRIPT)!r}\nfrom scripts.agents import detached_runs\n"
        waiter = private_waiter(pin / "scripts", production_import
            + "import os, signal\n"
            + "from pathlib import Path\n"
            + "detached_runs.__file__ = __file__\n"
            + 'assert sys.argv[1] != "finish"\n'
            + ("if sys.argv[1] == 'accept-pin':\n"
               + "    detached_runs.main(sys.argv[1:])\n"
               + "    signal.raise_signal(signal.SIGTERM)\n" if command == "handover" else "")
            + ("if sys.argv[1] == 'escalate-stop':\n"
               + f"    retry = Path({str(root / 'identity-miss')!r})\n"
               + "    if not retry.exists():\n"
               + "        retry.touch()\n"
               + "        from scripts.lib import process_start\n"
               + "        process_start.process_start = lambda pid, **kw: process_start.Unreadable('fixture identity')\n"
               if command == "unreadable identity" else "")
            + ("if sys.argv[1] == 'escalate-stop':\n"
               + "    status = detached_runs.main(sys.argv[1:])\n"
               + f"    Path({str(escalation)!r}).write_text(str(status))\n"
               + "    raise SystemExit(status)\n" if command == "waiter gone" else "")
            + "raise SystemExit(detached_runs.main(sys.argv[1:]))\n")
        _ = private_waiter(source / "scripts", production_import
            + "from pathlib import Path\n"
            + 'record = Path(sys.argv[2])\n'
            + 'record.with_suffix(".source-finish").write_text(record.with_suffix(".exit").read_text())\n'
            + "raise SystemExit(detached_runs.main(sys.argv[1:]))\n")
        for name in ("conf.py", "process_group.py"):
            _ = shutil.copy2(SCRIPT.parents[1] / "lib" / name, pin / "scripts/lib" / name)
        (pin / entry).parent.mkdir()
        ready, control = root / "ready", root / "control"
        os.mkfifo(ready)
        os.mkfifo(control)
        if command == "resistant descendant":
            write_text_atomic(pin / entry, """trap 'exit 143' TERM
sh -c 'trap "" TERM; printf "%s\n" "$$" > "$3"; printf ready > "$1"; read -r line < "$2"' fixture "$1" "$2" "$3" &
wait
""")
        else:
            write_text_atomic(pin / entry, ("trap '' TERM\n" if command in
                              ("resistant leader", "waiter gone", "unreadable identity") else "") +
                              'printf ready > "$1"\nread -r line < "$2"\n')
        commit = "a" * 40
        _ = (pin / ".verify-source").write_bytes(os.fsencode(source) + b"\0" + commit.encode() + b"\0")
        write_text_atomic(pin / ".verify-owner", f"{os.getpid()}\n")
        runs = root / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir()
        path = runs / "private.json"
        log = path.with_suffix(".log")
        record: detached_runs.RunRecord = {
            "run_id": path.stem, "status": "running", "session_dir": str(root), "worker": "fixture",
            "staff_id": "fixture", "label": "private Verify", "log": str(log),
            "command": ["bash", str(source / entry), str(ready), str(control), str(root / "descendant")],
            "started_at": time.time(),
            "pid": 0, "director_dir": str(root), "done_message_file": "", "shell_waiter": True,
        }
        write_text_atomic(path, json.dumps(record))
        reader, writer = os.pipe()
        with (os.fdopen(reader, "rb") as acknowledgement, os.fdopen(writer, "wb") as transfer,
              ready.open("r+b", buffering=0) as ready_pipe, control.open("r+b", buffering=0) as control_pipe,
              grace_ready.open("r+b", buffering=0) as grace_started,
              grace_control.open("r+b", buffering=0) as release_grace,
              escalation.open("r+b", buffering=0) as escalation_done,
              log.open("wb") as output, launch(
                  [str(waiter), str(path), "0.1"], cwd=root, env={**environment,
                      "PATH": f"{binaries}{os.pathsep}{environment.get('PATH', os.defpath)}",
                      "VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(source), "VERIFY_SCRIPT_COMMIT": commit,
                      detached_runs.PIN_READY_FD: str(writer), "DETACHED_FINISH_SOURCE_ROOT": str(source)},
                  pass_fds=(writer,), stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT) as process):
            transfer.close()
            try:
                self.assertTrue(select.select([acknowledgement], [], [], 20)[0])
                self.assertEqual(acknowledgement.read(1), b"1", log.read_text())
                if command != "handover":
                    self.assertTrue(select.select([ready_pipe], [], [], 20)[0], log.read_text())
                    self.assertEqual(ready_pipe.read(5), b"ready")
                    self.assertTrue((pin / ".detached").is_file())
                    if command == "resistant descendant":
                        descendant = int((root / "descendant").read_text())
                        group = detached_run_record.read_detached_record(path).get("command_group")
                        self.assertEqual(os.getpgid(descendant), group)
                    process.send_signal(number)
                    self.assertTrue(select.select([grace_started], [], [], 20)[0], log.read_text())
                    self.assertEqual(grace_started.read(5), b"ready")
                    if sys.platform == "linux":
                        guardian = process._guardian  # pyright: ignore[reportPrivateUsage]
                        descendants = fixture_descendant_programs(guardian)
                        self.assertIn(process.pid, descendants)
                        self.assertFalse([name for name in descendants.values() if "python" in name.lower()], descendants)
                    if command == "waiter gone":
                        child = detached_run_record.read_detached_record(path).get("command_pid")
                        assert isinstance(child, int)
                        with process_group.watch_process_exit(child, "fixture command") as command_exited:
                            process.kill()
                            self.assertEqual(process.wait(timeout=20), -signal.SIGKILL)
                            _ = release_grace.write(b"continue\n")
                            self.assertTrue(select.select([escalation_done], [], [], 20)[0], log.read_text())
                            self.assertEqual(escalation_done.read(1), b"0")
                            command_exited(20)
                        self.assertFalse(path.with_suffix(".source-finish").exists())
                        return
                    _ = release_grace.write(b"continue\n")
                self.assertEqual(process.wait(timeout=20), 0, log.read_text())
                if command == "resistant descendant":
                    self.assertIsInstance(process_start.process_start(int((root / "descendant").read_text())),
                                          (process_start.Gone, process_start.Zombie))
            finally:
                _ = control_pipe.write(b"done\n")
                _ = release_grace.write(b"continue\n")
        self.assertFalse(pin.exists())
        status = 137 if command in ("resistant leader", "unreadable identity") else 143
        self.assertEqual(path.with_suffix(".source-finish").read_text(), f"{status}\n")
        self.assertFalse(path.with_suffix(".exit").exists())
        saved = detached_run_record.read_detached_record(path)
        self.assertEqual((saved["status"], saved.get("exit_code")), ("finished", status))
        if command == "unreadable identity":
            self.assertIn("stop escalation needs another attempt: fixture identity", log.read_text())

    def test_the_waiter_retries_when_the_first_finish_cannot_import(self) -> None:
        with tempfile.TemporaryDirectory(prefix="waiter-", dir="/tmp") as directory:
            root = Path(directory)
            environment = {**os.environ, "BUILDLOG_SCOPE": "0", "XDG_STATE_HOME": str(root / "state"),
                           "SHUTDOWN_STATE_DIR": str(root / "shutdown")}
            with isolated_staff_file(root / "staff.json", environment):
                write_text_atomic(root / "staff.json", json.dumps({"schema": 2, "rows": []}))
                with socket.socket(socket.AF_UNIX) as ready:
                    address = root / "finish"
                    ready.bind(str(address))
                    ready.listen()
                    ready.settimeout(20)
                    source = ("from scripts.agents import detached_runs\n"
                              "raise SystemExit(detached_runs.main(sys.argv[1:]))\n")
                    waiter = private_waiter(root / "tools", source)
                    entry = waiter.with_name("detached_runs.py")
                    original = entry.read_text()
                    failure = ("import socket\nwith socket.socket(socket.AF_UNIX) as peer:\n"
                               f"    peer.connect({str(address)!r})\n"
                               "    peer.sendall(b'x')\n    peer.recv(1)\n"
                               "raise ImportError('fixture completion import failed')\n")
                    command = [sys.executable, "-c", "from pathlib import Path\nimport sys\n"
                               + "Path(sys.argv[1]).write_text(sys.argv[2])\n"
                               + "print('recorded output')\nraise SystemExit(23)", str(entry), failure]
                    runs = root / detached_runs.DETACHED_RUNS_DIR
                    runs.mkdir()
                    path = runs / "fixture.json"
                    log = path.with_suffix(".log")
                    record: detached_runs.RunRecord = {
                        "run_id": path.stem, "status": "running", "session_dir": directory, "worker": "fixture",
                        "staff_id": "fixture", "label": "private command", "log": str(log), "command": command,
                        "started_at": time.time(), "pid": 0, "director_dir": directory, "done_message_file": "",
                        "shell_waiter": True,
                    }
                    write_text_atomic(path, json.dumps(record))
                    with log.open("wb") as output, launch(
                            [str(waiter), str(path), "0.1"], cwd=root, env=environment, stdin=subprocess.DEVNULL,
                            stdout=output, stderr=subprocess.STDOUT) as process:
                        connection = ready.accept()[0]
                        with connection:
                            connection.settimeout(10)
                            self.assertEqual(connection.recv(1), b"x")
                            self.assertEqual(path.with_suffix(".exit").read_text(), "23\n")
                            self.assertIn("recorded output", log.read_text())
                            write_text_atomic(entry, original)
                        self.assertEqual(process.wait(timeout=20), 0, log.read_text())
                saved = detached_run_record.read_detached_record(path)
                self.assertEqual((saved["status"], saved.get("exit_code")), ("finished", 23))
                self.assertIn("fixture completion import failed", log.read_text())
                self.assertFalse(path.with_suffix(".exit").exists())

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
                # Keep the fixture until the waiter saves the result.
                wait_until(lambda: not old_path.exists(), runs)
                path, = runs.glob("*.json")
                waiter = _Waiter(detached_run_record.read_detached_record(path)["pid"])
                wait_until(lambda: not detached_run_process.supervises(waiter.pid, path), path.parent,
                           processes=(waiter,))
                self.assertEqual(detached_run_record.read_detached_record(path).get("exit_code"), 23)
