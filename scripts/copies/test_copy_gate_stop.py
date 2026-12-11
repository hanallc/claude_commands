"""Test Builds Stop when the shared supervisor starts the gate."""
from pathlib import Path
import select
import shutil
import subprocess
import sys
from typing import cast
import unittest

from scripts.build_queue import test_kill_action
from scripts.lib.process_supervisor import launch
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class CopyGateStopTests(unittest.TestCase):
    def test_builds_stop_sends_term_to_the_supervised_gate(self) -> None:
        fixture = test_kill_action.KillActionTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        scripts = fixture.root / "scripts"
        direct = scripts / "direct"
        direct.mkdir(parents=True)
        supervisor = direct / "verify_wait_child.sh"
        source = Path(__file__).resolve().parents[1]
        _ = shutil.copyfile(source / "direct" / supervisor.name, supervisor)
        library = scripts / "lib"
        library.mkdir()
        _ = shutil.copyfile(source / "lib/wait.sh", library / "wait.sh")
        gate = scripts / "gate.py"
        _ = gate.write_text("""\
import os, signal
with os.fdopen(int(os.environ.pop('BUILDLOG_PREPARED_GATE_FD')), 'rb') as ready:
    assert ready.read(32) == f'{os.getpid()}\\n'.encode('ascii')
print(os.getpid(), flush=True)
signal.pause()
""")
        status = fixture.root / "status"
        copies = scripts / "copies" / "copies.py"
        copies.parent.mkdir()
        _ = shutil.copyfile(source / "copies/copy_wait.py", copies.with_name("copy_wait.py"))
        _ = copies.write_text("""\
import os, sys
from pathlib import Path
root = Path(__file__).resolve().parents[2]
source, status = sys.argv[-2:]
sys.path.insert(0, source)
from scripts.copies import copy_wait

if descriptor := os.environ.get(copy_wait.RESUME_FD):
    with os.fdopen(int(descriptor)) as state:
        assert state.read() == 'fixture'
    raise SystemExit(copy_wait.read_status(Path(status)))
copy_wait.run(sys.argv[5:-2], cwd=root, environment=dict(os.environ), child_fds=(), retained_fds=(),
              state='fixture', pin=root / 'scripts', original=Path(__file__), original_args=sys.argv[1:],
              status=Path(status), prepared_gate=True)
""")
        # Place the fixture paths after -- so the live reader still sees a copies run.
        run = self.enterContext(launch([sys.executable, str(copies), "run", "--repo", str(fixture.root), "--",
                                        sys.executable, str(gate), "--tests-only", str(source.parent), str(status)],
                                       stdout=subprocess.PIPE))
        assert run.stdout is not None
        self.assertTrue(select.select([run.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
        gate_pid = int(cast(bytes, run.stdout.readline()))
        self.assertEqual(fixture.gate_target(run).route.pid, gate_pid)
        fixture.assert_gate_run_kill(run)
        self.assertEqual(status.read_text(), "143\n")
