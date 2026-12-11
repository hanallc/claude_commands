"""Test Builds Stop when the shared supervisor starts the gate."""
from pathlib import Path
import shutil
import subprocess
import sys
from typing import cast
import unittest

from scripts.build_queue import test_kill_action
from scripts.lib.process_supervisor import launch


class CopyGateStopTests(unittest.TestCase):
    def test_builds_stop_sends_term_to_the_supervised_gate(self) -> None:
        fixture = test_kill_action.KillActionTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        scripts = fixture.root / "scripts"
        direct = scripts / "direct"
        direct.mkdir(parents=True)
        supervisor = direct / "verify_wait_child.sh"
        _ = shutil.copyfile(Path(__file__).resolve().parents[1] / "direct" / supervisor.name, supervisor)
        gate = scripts / "gate.py"
        _ = gate.write_text("import os, signal\nprint(os.getpid(), flush=True)\nsignal.pause()\n")
        status = fixture.root / "status"
        copies = scripts / "copies" / "copies.py"
        copies.parent.mkdir()
        _ = copies.write_text("""\
import os, subprocess, sys
from pathlib import Path
output = os.dup(1)
with subprocess.Popen(['bash', sys.argv[1], sys.argv[2], '0', str(output), '2',
                       sys.executable, sys.argv[3]], stdout=subprocess.PIPE,
                      pass_fds=(output,)) as supervisor:
    os.close(output)
    assert supervisor.stdout is not None
    supervisor.stdout.readline()
    supervisor.wait()
sys.exit(int(Path(sys.argv[2]).read_text()))
""")
        run = self.enterContext(launch([sys.executable, str(copies), str(supervisor), str(status), str(gate)],
                                       stdout=subprocess.PIPE))
        assert run.stdout is not None
        gate_pid = int(cast(bytes, run.stdout.readline()))
        self.assertEqual(fixture.gate_target(run).route.pid, gate_pid)
        fixture.assert_gate_run_kill(run)
        self.assertEqual(status.read_text(), "143\n")
