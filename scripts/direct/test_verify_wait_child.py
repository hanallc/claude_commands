"""Check the shared supervisor when it watches a copy owner."""

import os
from pathlib import Path
import select
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import cast
import unittest

from scripts.lib.process_group import signal_descendant
from scripts.lib.process_start import Started, process_start
from scripts.lib.process_supervisor import launch
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


SUPERVISOR = Path(__file__).resolve().with_name("verify_wait_child.sh")
STEP = "import os, signal; print(os.getpid(), flush=True); signal.pause()"


@unittest.skipUnless(sys.platform == "linux", "the copy owner watch uses Linux process identities")
class VerifyWaitChildTests(unittest.TestCase):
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
        read_end, write_end = os.pipe()
        try:
            runner = self.enterContext(launch(
                ["bash", str(SUPERVISOR), "--watch-owner", str(owner.pid), started.start,
                 str(status_file), "0", str(write_end), "2",
                 sys.executable, "-c", STEP],
                stdout=subprocess.PIPE, pass_fds=(write_end,),
            ))
        finally:
            os.close(write_end)
        with os.fdopen(read_end, "rb") as step_output:
            self.assertTrue(select.select([step_output], [], [], TEST_HANG_GUARD_SECS)[0])
            command = int(step_output.readline())
        assert runner.stdout is not None
        self.assertEqual(int(cast(bytes, runner.stdout.readline())), command)
        if stop == signal.SIGKILL:
            owner.send_group_signal(stop)
            expected = 128 + signal.SIGTERM
        else:
            signal_descendant(command, stop)
            expected = 128 + stop
        self.assertEqual(runner.wait(TEST_HANG_GUARD_SECS), expected)
        self.assertEqual(status_file.read_text(), f"{expected}\n")
