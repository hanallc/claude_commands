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
        source = Path(__file__).resolve().parents[1]
        _ = shutil.copyfile(source / "direct" / supervisor.name, supervisor)
        gate = scripts / "gate.py"
        _ = gate.write_text("""\
import os, signal, sys
with os.fdopen(int(sys.argv[1]), 'rb') as ready:
    assert ready.read(1) == b'x'
print(os.getpid(), flush=True)
signal.pause()
""")
        status = fixture.root / "status"
        copies = scripts / "copies" / "copies.py"
        copies.parent.mkdir()
        _ = copies.write_text("""\
import os, shlex, subprocess, sys, tempfile
from pathlib import Path
supervisor_script, status, gate, waiter = sys.argv[1:]
output = os.dup(1)
reader, writer = os.pipe()
started = Path('/proc/self/stat').read_text().rsplit(') ', 1)[1].split()[19]
supervisor = subprocess.Popen(['bash', supervisor_script, '--watch-owner', str(os.getpid()), started,
                               status, '0', str(output), '2', sys.executable, gate, str(reader)],
                              stdout=subprocess.PIPE, pass_fds=(output, reader))
os.close(output)
os.close(reader)
assert supervisor.stdout is not None
assert int(supervisor.stdout.readline()) > 0
supervisor.stdout.close()
step = f'if [[ -z ${{ready:-}} ]]; then printf x >&{writer}; exec {writer}>&-; ready=1; fi'
finish = shlex.join((sys.executable, '-c',
    'from pathlib import Path; import sys; sys.exit(int(Path(sys.argv[1]).read_text()))', status))
options = (waiter, '--interval', '0.05', '--pid', str(supervisor.pid), '--step', step, '--finish', finish)
with tempfile.TemporaryFile() as bootstrap:
    fd = bootstrap.fileno()
    bootstrap.write(f'exec {fd}<&-; unset BASH_ENV; source {shlex.join(options)}; exit $?\\n'.encode())
    bootstrap.seek(0)
    os.set_inheritable(fd, True)
    os.set_inheritable(writer, True)
    os.execvpe('bash', ['bash', '-s', '--', sys.argv[0], 'run', '--repo', str(Path.cwd()), '--',
                       sys.executable, gate, '--tests-only'], dict(os.environ, BASH_ENV=f'/proc/self/fd/{fd}'))
""")
        run = self.enterContext(launch([sys.executable, str(copies), str(supervisor), str(status), str(gate),
                                        str(source / "lib" / "wait.sh")], stdout=subprocess.PIPE))
        assert run.stdout is not None
        gate_pid = int(cast(bytes, run.stdout.readline()))
        self.assertEqual(fixture.gate_target(run).route.pid, gate_pid)
        fixture.assert_gate_run_kill(run)
        self.assertEqual(status.read_text(), "143\n")
