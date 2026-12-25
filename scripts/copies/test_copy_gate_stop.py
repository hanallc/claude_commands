"""Test Builds Stop when the shared supervisor starts the gate."""
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
from typing import cast
import unittest

from scripts.build_queue import test_kill_action
from scripts.copies import copies
from scripts.copies.copies_test_support import CALLER_RUN_VARIABLES, copies_environment
from scripts.lib.build_steps import command_program, live_process_arguments
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.sigint_test_support import with_default_sigint
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint import memory_admit


CHECKOUT = Path(__file__).resolve().parents[2]
SUPERVISED_COMMAND = dedent(r"""
    import os
    import signal
    import sys

    if "--tests-only" in sys.argv:
        with os.fdopen(int(os.environ.pop("BUILDLOG_PREPARED_GATE_FD")), "rb") as token:
            assert token.read() == f"{os.getpid()}\n".encode("ascii")
    leader = os.getpid()
    reader, writer = os.pipe()
    if os.fork():
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, lambda *_: None)
        os.close(writer)
        os.read(reader, 1)
        print("leader ready", flush=True)
        sys.stdin.read(1)
        print("leader released", flush=True)
    else:
        os.close(reader)
        def stop(number, frame):
            print(f"grandchild {number}", flush=True)
            if number != signal.SIGTERM:
                sys.exit(0)

        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, stop)
        print(leader, os.getpid(), os.getpgrp(), flush=True)
        os.close(writer)
        while True:
            signal.pause()
    """)

COPY_LAUNCH = dedent("""\
    import os
    from pathlib import Path
    import sys
    from scripts.copies import copies

    try:
        with copies.term_ends_run():
            status = copies.launch_command(
                [sys.executable, "-c", sys.argv[1]], cwd=Path.cwd(), pass_fds=(),
                env=dict(os.environ), text=True).returncode
    except KeyboardInterrupt:
        status = 130
    except copies.RunTerminated:
        status = copies.TERMINATED_EXIT
    raise SystemExit(status)
    """)

GATE_STEP_LAUNCH = dedent("""\
    import sys
    from unittest.mock import patch
    from scripts.build_queue import admission_protocol, placement
    from scripts.build_targets import gate_targets
    from scripts.copies import copies

    with (patch("scripts.build_queue.first_step.gate_targets", return_value=placement.GateTargets((), ())),
          patch.object(gate_targets, "parent_reservation", return_value=admission_protocol.ParentReservation("test"))):
        raise SystemExit(copies.main(sys.argv[1:]))
    """)


@dataclass(frozen=True)
class CommandGroup:
    leader: int
    grandchild: int


@unittest.skipUnless(sys.platform == "linux", "requires Linux pidfds")
class CopyCommandStopTests(unittest.TestCase):
    def line(self, owner: ManagedProcess[bytes]) -> bytes:
        assert owner.stdout is not None
        self.assertTrue(select.select([owner.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
        return cast(bytes, owner.stdout.readline())

    @contextmanager
    def start_copy(self, *, gate_step: bool = False) -> Generator[ManagedProcess[bytes]]:
        with TemporaryDirectory() as path:
            root = Path(path)
            env = {key: value for key, value in os.environ.items() if key not in CALLER_RUN_VARIABLES}
            env.update(copies_environment(root), PYTHONPATH=str(CHECKOUT))
            directory = root / "checkout"
            directory.mkdir()
            _ = env.pop(copies.PREPARED_GATE_FD, None)
            if gate_step:
                gate = directory / copies.GATE_SCRIPT
                gate.parent.mkdir(parents=True)
                _ = gate.write_text(SUPERVISED_COMMAND)
                command = ["-c", GATE_STEP_LAUNCH, "gate-step", "--item", "L2628",
                           "--repo", str(directory), "--", sys.executable, copies.GATE_SCRIPT, "--tests-only"]
            else:
                command = ["-c", COPY_LAUNCH, SUPERVISED_COMMAND]
            with launch(with_default_sigint([sys.executable, *command]), cwd=directory, env=env,
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as owner:
                yield owner

    def group(self, owner: ManagedProcess[bytes]) -> CommandGroup:
        leader, grandchild, group = map(int, self.line(owner).split())
        self.assertEqual(group, leader)
        self.assertNotEqual(owner.pid, group)
        self.assertEqual(self.line(owner), b"leader ready\n")
        return CommandGroup(leader, grandchild)

    def check_stop(self, signum: signal.Signals, *, group_stop: bool = False, gate_step: bool = False) -> None:
        with self.start_copy(gate_step=gate_step) as owner, ExitStack() as descriptors:
            members = self.group(owner)
            grandchild = os.pidfd_open(members.grandchild)
            _ = descriptors.callback(os.close, grandchild)
            if group_stop:
                owner.send_group_signal(signum)
            else:
                owner.send_signal(signum)
            self.assertEqual(self.line(owner), f"grandchild {int(signum)}\n".encode())
            if signum is signal.SIGTERM:
                owner.send_signal(signal.SIGTERM)
            assert owner.stdin is not None
            owner.stdin.close()
            self.assertEqual(self.line(owner), b"leader released\n")
            status = owner.wait(TEST_HANG_GUARD_SECS)
            expected = 128 + signum
            self.assertEqual(128 - status if status < 0 else status, expected)
            self.assertEqual(self.line(owner), b"")
            self.assertTrue(select.select([grandchild], [], [], TEST_HANG_GUARD_SECS)[0])

    def test_copies_forwards_each_stop_to_the_command_grandchild(self) -> None:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signum=signum):
                self.check_stop(signum)

    def test_foreground_group_interrupt_reaches_the_command_grandchild(self) -> None:
        self.check_stop(signal.SIGINT, group_stop=True)

    def test_checkpoint_interrupt_stops_the_gate_and_its_verify_worker(self) -> None:
        self.check_stop(signal.SIGINT, gate_step=True)

    def test_guardian_clears_the_command_group_after_copies_sigkill(self) -> None:
        with self.start_copy() as owner, ExitStack() as descriptors:
            members = self.group(owner)
            leader = os.pidfd_open(members.leader)
            _ = descriptors.callback(os.close, leader)
            grandchild = os.pidfd_open(members.grandchild)
            _ = descriptors.callback(os.close, grandchild)
            owner.kill()
            self.assertEqual(owner.wait(TEST_HANG_GUARD_SECS), -signal.SIGKILL)
            for descriptor in (leader, grandchild):
                self.assertTrue(select.select([descriptor], [], [], TEST_HANG_GUARD_SECS)[0])


# A gate that waits as an AWS gate does: it replaces itself with the real wait.sh. wait.sh installs its stop
# traps before it prints the followed file, so the process number arrives when the wait can take a stop.
WAITING_GATE = """\
import subprocess
from pathlib import Path
from scripts.lib import waits
if os.environ.get(waits.WAIT_RESUME_ENV) == 'fixture':
    raise SystemExit(waits.stop_status(os.environ[waits.WAIT_END_ENV]))
controller = subprocess.Popen(['sleep', '300'])
ready = Path(__file__).with_name('ready')
_ = ready.write_text(f'{os.getpid()}\\n')
waits.exec_wait(['--interval', '0.05', '--pid', str(controller.pid), '--follow', str(ready),
                 '--on-stop', f'kill -TERM {controller.pid}'],
                [sys.executable, *sys.argv], {**os.environ, waits.WAIT_RESUME_ENV: 'fixture'})
"""
# A gate that replaces itself with a program of another name and keeps its process number.
RENAMED_GATE = """\
from pathlib import Path
watcher = Path(__file__).with_name('gate_watcher.py')
_ = watcher.write_text('import os, signal\\nprint(os.getpid(), flush=True)\\nsignal.pause()\\n')
os.execv(sys.executable, [sys.executable, str(watcher)])
"""


class CopyGateStopTests(unittest.TestCase):
    def test_builds_stop_sends_term_to_the_supervised_gate(self) -> None:
        self.check_builds_stop("print(os.getpid(), flush=True)\nsignal.pause()\n", "gate.py")

    def test_builds_stop_ends_a_gate_that_waits_in_wait_sh(self) -> None:
        self.check_builds_stop(WAITING_GATE, "wait.sh")

    def test_builds_stop_ends_a_gate_that_became_another_program(self) -> None:
        self.check_builds_stop(RENAMED_GATE, "gate_watcher.py")

    def check_builds_stop(self, body: str, shown: str) -> None:
        """Start a real copies wait and supervisor with a gate that runs body, then stop it from the page."""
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
        _ = gate.write_text(f"""\
import os, signal, sys
sys.path.insert(0, {str(source.parent)!r})
if descriptor := os.environ.pop('BUILDLOG_PREPARED_GATE_FD', ''):
    with os.fdopen(int(descriptor), 'rb') as ready:
        assert ready.read(32) == f'{{os.getpid()}}\\n'.encode('ascii')
{body}""")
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
        proc = Path("/proc")
        arguments = live_process_arguments(proc / str(gate_pid), memory_admit.process_table(proc)[gate_pid].start)
        assert isinstance(arguments, list)
        self.assertEqual(command_program(arguments), shown)
        self.assertEqual(fixture.gate_target(run).route.pid, gate_pid)
        fixture.assert_gate_run_kill(run)
        self.assertEqual(status.read_text(), "143\n")
