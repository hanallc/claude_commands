"""Check the shell waiter's memory, module budgets, and result recovery."""

import json
import os
from pathlib import Path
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
from scripts.lib import conf, module_budget
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_supervisor import launch
from scripts.lint.memory_test_support import copy_config_file_fixture
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, isolated_staff_file


SCRIPT = Path(detached_runs.__file__).resolve()
CONFIG = SCRIPT.parents[2] / "config/detached_runs.conf"



def waiter_children(pid: int) -> list[str]:
    """Read the children of the fixture waiter."""
    return Path(f"/proc/{pid}/task/{pid}/children").read_text().split()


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
            with (isolated_staff_file(staff_path, environment), patch.dict(os.environ, environment),
                  patch.object(detached_runs, "caller_from_environment",
                               return_value=detached_runs.DirectorCaller("fixture", staff.StaffId("fixture"))),
                  socket.socket(socket.AF_UNIX) as ready):
                _ = copy_config_file_fixture(CONFIG, config_file)
                write_text_atomic(staff_path, json.dumps({"schema": 2, "rows": []}))
                address = root / "ready"
                ready.bind(str(address))
                ready.listen()
                ready.settimeout(20)
                processes: list[subprocess.Popen[bytes]] = []
                start = detached_runs._launch_supervisor  # pyright: ignore[reportPrivateUsage]

                def capture(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
                    process = cast(Callable[..., subprocess.Popen[bytes]], start)(*args, **kwargs)
                    processes.append(process)
                    return process

                command = [sys.executable, "-c", "import socket,sys\n"
                           + "with socket.socket(socket.AF_UNIX) as peer:\n"
                           + "    peer.connect(sys.argv[1])\n"
                           + "    peer.recv(1)\n"
                           + "print('private output')\nsys.exit(23)", str(address)]
                with patch.object(detached_runs, "_launch_supervisor", side_effect=capture):
                    self.assertEqual(detached_runs.main(["start", "--session-dir", directory, "--", *command]), 0)
                process, = processes
                with process:
                    connection = ready.accept()[0]
                    with connection:
                        runs = root / detached_runs.DETACHED_RUNS_DIR
                        path, = runs.glob("*.json")
                        record = detached_run_record.read_detached_record(path)
                        self.assertIs(detached_run_process.supervisor_match(process.pid, path), True)
                        memory = module_budget.process_memory(process.pid)
                        children = waiter_children(process.pid)
                        self.assertEqual(children, [str(record.get("command_pid"))])
                        limit = conf.read(config_file).number("wait_memory_limit_kb")
                        self.assertLessEqual(memory.pss_kb + memory.swap_kb, limit)
                        print(f"waiter memory: RSS {memory.rss_kb} KiB, Pss {memory.pss_kb} KiB, swap {memory.swap_kb} KiB")
                    self.assertEqual(process.wait(timeout=30), 0, path.with_suffix(".log").read_text())
                record = detached_run_record.read_detached_record(path)
                self.assertEqual((record["status"], record.get("exit_code")), ("finished", 23))
                self.assertEqual(record.get("delivery"), "nothing delivered: the run has no staff row")
                self.assertIn("private output", path.with_suffix(".log").read_text())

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

    def test_cli_module_budgets(self) -> None:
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
                    with connection:
                        path, = (root / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
                        live = detached_run_record.read_detached_record(path)
                        finish_record = root / detached_runs.DETACHED_RUNS_DIR / "module-fixture.json"
                        live.update(run_id=finish_record.stem, pid=0, log=str(finish_record.with_suffix(".log")))
                        write_text_atomic(finish_record, json.dumps(live))
                        write_text_atomic(finish_record.with_suffix(".exit"), "23\n")
                        finish_modules = module_budget.loaded_modules(SCRIPT, ["finish", str(finish_record)], environment)
                        for verb, loaded, stated in (("start", start_modules, detached_runs.START_MODULES),
                                                      ("finish", finish_modules, detached_runs.FINISH_MODULES)):
                            with self.subTest(verb=verb):
                                self.assertEqual(module_budget.extra_modules(loaded, stated), [])
                                count = sum(module.startswith("scripts.") for module in loaded)
                                print(f"{verb}: {count} repo modules")
