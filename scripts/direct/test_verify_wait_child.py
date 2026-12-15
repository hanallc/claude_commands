"""Check the shared supervisor when it watches a copy owner."""

from collections.abc import Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import cast
import unittest

from scripts.lib.process_group import send_process_group, signal_descendant
from scripts.lib.process_start import Started, process_start
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


SUPERVISOR = Path(__file__).resolve().with_name("verify_wait_child.sh")
STEP = "import os, signal; print(os.getpid(), flush=True); signal.pause()"


@dataclass(frozen=True)
class SupervisedCommand:
    runner: ManagedProcess[bytes]
    pid: int


@unittest.skipUnless(sys.platform == "linux", "the copy owner watch uses Linux process identities")
class VerifyWaitChildTests(unittest.TestCase):
    def test_background_command_accepts_group_sigint(self) -> None:
        with TemporaryDirectory() as temp:
            status_file = Path(temp) / "status"
            command = self.start_command(
                status_file, "import os; os.setpgid(0, 0); " + STEP)
            ignored = next(line.split()[1] for line in Path(f"/proc/{command.pid}/status").read_text().splitlines()
                           if line.startswith("SigIgn:"))
            self.assertEqual(int(ignored, 16) & (1 << (signal.SIGINT - 1)), 0)
            send_process_group(command.pid, signal.SIGINT)
            self.assertEqual(command.runner.wait(TEST_HANG_GUARD_SECS), 128 + signal.SIGINT)
            self.assertEqual(status_file.read_text(), f"{128 + signal.SIGINT}\n")

    def test_owner_death_and_command_signals_save_the_status(self) -> None:
        for stop in (signal.SIGKILL, signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            with self.subTest(stop=stop), TemporaryDirectory() as temp:
                self.check_status(Path(temp), stop)

    def check_status(self, temp: Path, stop: signal.Signals) -> None:
        owner = self.enterContext(launch([sys.executable, "-c", STEP], stdout=subprocess.PIPE))
        assert owner.stdout is not None
        self.assertTrue(select.select([owner.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
        self.assertEqual(int(cast(bytes, owner.stdout.readline())), owner.pid)
        started = process_start(owner.pid)
        assert isinstance(started, Started)
        status_file = temp / "status"
        command = self.start_command(status_file, STEP, ("--watch-owner", str(owner.pid), started.start))
        if stop == signal.SIGKILL:
            owner.send_group_signal(stop)
            expected = 128 + signal.SIGTERM
        else:
            signal_descendant(command.pid, stop)
            expected = 128 + stop
        self.assertEqual(command.runner.wait(TEST_HANG_GUARD_SECS), expected)
        self.assertEqual(status_file.read_text(), f"{expected}\n")

    def start_command(self, status_file: Path, program: str, watch: Sequence[str] = ()) -> SupervisedCommand:
        read_end, write_end = os.pipe()
        try:
            runner = self.enterContext(launch(
                ["bash", str(SUPERVISOR), *watch, str(status_file), "0", str(write_end), "2",
                 sys.executable, "-c", program],
                stdout=subprocess.PIPE, pass_fds=(write_end,),
            ))
        finally:
            os.close(write_end)
        with os.fdopen(read_end, "rb") as step_output:
            self.assertTrue(select.select([step_output], [], [], TEST_HANG_GUARD_SECS)[0])
            command = int(step_output.readline())
        assert runner.stdout is not None
        self.assertEqual(int(cast(bytes, runner.stdout.readline())), command)
        return SupervisedCommand(runner, command)
