"""Verify the Mac copy with private state and local stand-ins."""
from __future__ import annotations

import fcntl
import io
import os
import pwd
import shutil
import signal
import socket
import subprocess
import sys
import unittest
from collections.abc import Callable
from contextlib import AbstractContextManager, redirect_stderr
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.lib import peer_reach
from scripts.lib.process_group import signal_descendant
from scripts.agents import remote
from scripts.mac_test.mac_ssh_test_support import answer, printed
from scripts.production import courier_index, staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member

copy_to_mac = cast(Callable[..., None], getattr(staff, "_copy_to_mac"))
COPY_TEST_DEADLINE = 10
COPY_PROGRAM = """
import os
import sys
from unittest.mock import patch
from scripts.agents import remote
from scripts.production import staff

if "COPY_REAL_FLOCK" in os.environ:
    # Only the lock-order test needs this support module, and it costs about 130 ms to import.
    from scripts.production.staff_test_support import observe_operation_lock
    observe_operation_lock()
with (patch.object(remote, "local_machine", return_value="natedev"),
      patch.object(remote, "other_machine", return_value="mac"),
      patch.dict(remote.STANDARD_TIME_LIMIT, seconds=float(sys.argv[1]))):
    staff._copy_to_mac(detached=False)
"""

FAKE_SSH = f"""
import os
import signal
import socket
import sys
from pathlib import Path

# Close inherited descriptors as OpenSSH does.
os.closerange(3, os.sysconf("SC_OPEN_MAX"))
if os.environ.get("COPY_IGNORE_TERM"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
payload = sys.stdin.buffer.read()
if gate := os.environ.get("COPY_RELEASE"):
    with open(gate, "rb") as release:
        if notice := os.environ.get("COPY_SSH_NOTICE"):
            with socket.socket(socket.AF_UNIX) as sender:
                sender.connect(notice)
                sender.sendall(b"ssh")
        release.read(1)
destination = Path(os.environ["COPY_DESTINATION"])
temporary = destination.with_suffix(".tmp")
temporary.write_bytes(payload)
temporary.replace(destination)
print({printed(0)!r}, end="")
"""

FLOCK_OBSERVER = """
import os
import socket
import sys

with socket.socket(socket.AF_UNIX) as sender:
    sender.connect(os.environ["STAFF_TEST_LOCK_NOTICE"])
    sender.sendall(b"holder")
flock = os.environ["COPY_REAL_FLOCK"]
os.execv(flock, [flock, *sys.argv[1:]])
"""


def use_default() -> Path:
    _ = os.environ.pop("STAFF_FILE")
    return Path.home() / ".local/state/staff/staff.json"


# The staff owner starts through the real launcher, before a test replaces subprocess.Popen.
START_PROCESS = subprocess.Popen
# The remote command check runs a real shell after a test replaces subprocess.run and Popen.
START_RUN = subprocess.run


@dataclass
class CopyRunner:
    launches: list[dict[str, object]] = field(default_factory=list)
    sends: list[list[str]] = field(default_factory=list)
    on_launch: Callable[[], None] = lambda: None
    result: subprocess.CompletedProcess[str] = field(default_factory=lambda: answer(0))

    def launch(self, _command: list[str], **options: object) -> None:
        self.launches.append(options)
        self.on_launch()

    def send(self, command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        self.sends.append(command)
        return self.result


class MacCopyTests(StaffTestCase):
    runner: CopyRunner = CopyRunner()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.runner = CopyRunner()
        _ = self.enterContext(mock.patch.object(courier_index, "refresh"))
        _ = self.enterContext(mock.patch.object(subprocess, "Popen", self.runner.launch))
        _ = self.enterContext(mock.patch.object(subprocess, "run", self.runner.send))

    def test_default_write_launches_after_the_record_exists(self) -> None:
        path = use_default()
        written: list[str] = []

        def launch() -> None:
            written.append(path.read_text())
            stderr = cast(io.TextIOWrapper, self.runner.launches[-1]["stderr"])
            self.assertEqual(stderr.name, str(path.with_name("mac-copy.log")))

        self.runner.on_launch = launch
        row = staff.ensure("showrunner", name="copy", runtime_id="019b3a40-4250-7000-8000-000000000001")
        self.assertEqual(len(written), 1)
        self.assertIn(row.id, written[0])
        self.assertEqual(self.runner.sends, [])
        options, = self.runner.launches
        self.assertTrue(options["start_new_session"])
        self.assertEqual(options["stdin"], subprocess.DEVNULL)

    def test_private_record_never_launches_or_sends(self) -> None:
        _ = fixture_member("showrunner", name="private")
        copy_to_mac(detached=False)
        self.assertEqual(self.runner.launches, [])
        self.assertEqual(self.runner.sends, [])

    def test_mac_write_forwards_and_never_launches_a_copy(self) -> None:
        with mock.patch.object(subprocess, "Popen", START_PROCESS):
            _ = self.shared_owner.port
        with self.machine("mac"):
            with mock.patch.object(staff, "_remote_row") as forward:
                _ = staff.ensure("showrunner", name="forward", runtime_id="unused")
                copy_to_mac(detached=False)
        forward.assert_called_once()
        self.assertEqual(self.runner.launches, [])
        self.assertEqual(self.runner.sends, [])

    def test_launch_failure_prints_one_line_and_preserves_the_write(self) -> None:
        path = use_default()

        def fail() -> None:
            raise OSError("cannot start\ncopy")

        self.runner.on_launch = fail
        errors = io.StringIO()
        with redirect_stderr(errors):
            row = staff.ensure("showrunner", name="survives", runtime_id="019b3a40-4250-7000-8000-000000000002")
        self.assertIn(row.id, path.read_text())
        self.assertEqual(errors.getvalue(), "staff: Mac copy failed: cannot start copy\n")

    def test_send_failure_prints_one_line_and_preserves_the_write(self) -> None:
        path = use_default()
        self.runner.result = subprocess.CompletedProcess([], 255, "", "link failed\nmore detail\n")
        self.runner.on_launch = lambda: copy_to_mac(detached=False)
        errors = io.StringIO()
        with redirect_stderr(errors):
            row = staff.ensure("showrunner", name="survives", runtime_id="019b3a40-4250-7000-8000-000000000002")
        self.assertIn(row.id, path.read_text())
        self.assertEqual(errors.getvalue(), "staff: Mac copy failed: link failed more detail\n")

    def test_failure_on_the_mac_behind_an_ssh_exit_of_zero_is_reported(self) -> None:
        _ = use_default()
        cases = ((answer(1, stderr="the record reached the Mac incomplete\n"), "the record reached the Mac incomplete"),
                 (answer(7), "ssh exited 7"),
                 (subprocess.CompletedProcess([], 0, "", ""), peer_reach.NO_EXIT_CODE))
        for result, reason in cases:
            with self.subTest(reason=reason):
                self.runner.result = result
                errors = io.StringIO()
                with redirect_stderr(errors):
                    copy_to_mac(detached=False)
                self.assertEqual(errors.getvalue(), f"staff: Mac copy failed: {reason}\n")

    def test_remote_command_uses_a_same_folder_temporary_and_atomic_rename(self) -> None:
        path = use_default()
        _ = staff.ensure("showrunner", name="atomic", runtime_id="019b3a40-4250-7000-8000-000000000003")
        copy_to_mac(detached=False)
        arguments, = self.runner.sends
        self.assertEqual(arguments[:4], ["flock", str(path.with_name("mac-copy.lock")), "sh", "-c"])
        self.assertEqual(arguments[5:-1], ["sh", str(remote.STANDARD_TIME_LIMIT["seconds"]), str(path), "mac"])
        command = arguments[-1]
        self.assertIn('directory="$HOME/.local/state/staff"', command)
        self.assertIn('mktemp "$directory/staff.json.mac-copy.XXXXXXXX"', command)
        self.assertLess(command.index('cat > "$temporary"'), command.index('mv -f'))
        self.assertIn('mv -f "$temporary" "$directory/staff.json"', command)
        self.assertIn('trap \'rm -f "$temporary"\' EXIT', command)

    def test_remote_command_keeps_the_old_record_when_the_copy_arrives_incomplete(self) -> None:
        _ = use_default()
        _ = staff.ensure("showrunner", name="whole", runtime_id="019b3a40-4250-7000-8000-000000000004")
        copy_to_mac(detached=False)
        command = self.runner.sends[0][-1]
        home = self.root / "mac-home"
        record = home / ".local/state/staff/staff.json"
        record.parent.mkdir(parents=True)
        _ = record.write_text('{"rows": []}\n')
        # A cargo-courier of this machine must not run. The system folders have the tools of the command.
        login = pwd.getpwuid(os.getuid()).pw_dir
        path = os.pathsep.join(folder for folder in os.get_exec_path() if not Path(folder).is_relative_to(login))
        self.assertIsNone(shutil.which("cargo-courier", path=path))

        def receive(payload: str) -> subprocess.CompletedProcess[str]:
            with mock.patch.object(subprocess, "Popen", START_PROCESS):
                return START_RUN(["sh", "-c", command], input=payload, capture_output=True, text=True, check=False,
                                 env={**os.environ, "HOME": str(home), "PATH": path})

        cut = receive('{"rows": [{"kind": "showrunner", "na')
        self.assertEqual(cut.stdout, printed(1))
        self.assertEqual(cut.stderr, "the record reached the Mac incomplete; the Mac keeps its old record\n")
        self.assertEqual(record.read_text(), '{"rows": []}\n')
        self.assertEqual(sorted(path.name for path in record.parent.iterdir()), ["staff.json"])
        whole = receive('{"rows": [{"kind": "showrunner"}]}\n')
        self.assertEqual(whole.stdout, printed(0), whole.stderr)
        self.assertEqual(record.read_text(), '{"rows": [{"kind": "showrunner"}]}\n')
        courier = home / ".cargo/bin/cargo-courier"
        courier.parent.mkdir(parents=True)
        for code, errors in ((0, ""), (2, "the Mac has the new record, but no new cargo-courier index\n")):
            with self.subTest(code=code):
                _ = courier.write_text(f'#!/bin/sh\necho "$@" > "$HOME/arguments"\nexit {code}\n')
                courier.chmod(0o700)
                indexed = receive(f'{{"rows": [], "code": {code}}}\n')
                self.assertEqual((indexed.stdout, indexed.stderr), (printed(1 if code else 0), errors))
                self.assertEqual((home / "arguments").read_text(), f"staff-index build --staff {record}\n")
                self.assertEqual(record.read_text(), f'{{"rows": [], "code": {code}}}\n')


class MacCopyOrderTests(StaffTestCase):
    record: Path = Path()
    lock: Path = Path()
    destination: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.record = use_default()
        self.record.parent.mkdir(parents=True)
        _ = self.record.write_text("original staff record\n")
        self.lock = self.record.with_name("mac-copy.lock")
        self.destination = self.root / "copied"
        self.write_executable("ssh", FAKE_SSH)
        _ = self.enterContext(cast(AbstractContextManager[object],
            mock.patch.dict(os.environ, {"COPY_DESTINATION": str(self.destination)})))

    def write_executable(self, tool: str, program: str) -> None:
        path = self.root / "bin" / tool
        _ = path.write_text(f"#!{sys.executable}\n{program}")
        path.chmod(0o700)

    def start_copy(self, seconds: float) -> subprocess.Popen[str]:
        copier = subprocess.Popen([sys.executable, "-c", COPY_PROGRAM, str(seconds)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

        def clean_up() -> None:
            if copier.returncode is None:
                copier.kill()
                _ = copier.communicate(timeout=COPY_TEST_DEADLINE)

        self.addCleanup(clean_up)
        return copier

    def notice(self, listener: socket.socket) -> bytes:
        listener.settimeout(COPY_TEST_DEADLINE)
        with listener.accept()[0] as connection:
            connection.settimeout(COPY_TEST_DEADLINE)
            return connection.recv(16)

    def finish_copy(self, copier: subprocess.Popen[str]) -> str:
        try:
            _, errors = copier.communicate(timeout=COPY_TEST_DEADLINE)
        except subprocess.TimeoutExpired:
            self.fail("The copier did not exit before the test deadline.")
        return errors

    def test_holder_keeps_the_lock_when_the_copier_dies(self) -> None:
        release = self.root / "release"
        os.mkfifo(release)
        with self.lock_notice(self.lock) as listener, os.fdopen(os.open(release, os.O_RDWR), "wb", buffering=0) as gate:
            with mock.patch.dict(os.environ, {"COPY_RELEASE": str(release),
                                 "COPY_SSH_NOTICE": os.environ["STAFF_TEST_LOCK_NOTICE"]}):
                copier = self.start_copy(remote.STANDARD_TIME_LIMIT["seconds"])
            try:
                self.assertEqual(self.notice(listener), b"ssh")
                copier.terminate()
                _ = self.finish_copy(copier)
                with self.lock.open("a") as contender:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(copier.returncode, -signal.SIGTERM)
                self.assertFalse(self.destination.exists())
            finally:
                _ = gate.write(b"x")

        # A successful lock acquisition also proves that the SSH command ended.
        result = subprocess.run(["flock", "-w", str(COPY_TEST_DEADLINE), str(self.lock), "true"],
                                check=False, stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.destination.read_text(), "original staff record\n")

    def test_holder_reads_the_staff_record_after_it_acquires_the_lock(self) -> None:
        flock = shutil.which("flock")
        assert flock is not None
        self.write_executable("flock", FLOCK_OBSERVER)
        with self.lock_notice(self.lock) as listener, self.lock.open("a") as contender:
            fcntl.flock(contender, fcntl.LOCK_EX)
            with mock.patch.dict(os.environ, {"COPY_REAL_FLOCK": flock}):
                copier = self.start_copy(remote.STANDARD_TIME_LIMIT["seconds"])
            owner = self.notice(listener)
            _ = self.record.write_text("latest staff record\n")
        errors = self.finish_copy(copier)
        self.assertEqual(copier.returncode, 0)
        self.assertEqual(errors, "")
        self.assertEqual(self.destination.read_text(), "latest staff record\n")
        self.assertEqual(owner, b"holder")

    def test_timeout_kills_ssh_that_ignores_sigterm_and_releases_the_lock(self) -> None:
        timeout = shutil.which("timeout")
        assert timeout is not None
        timeout_pid = self.root / "timeout.pid"
        self.write_executable("timeout", f"""\
import os
import sys
from pathlib import Path

Path({str(timeout_pid)!r}).write_text(str(os.getpid()))
os.execv({timeout!r}, [{timeout!r}, *sys.argv[1:]])
""")
        seconds = 2 * COPY_TEST_DEADLINE
        release = self.root / "release"
        os.mkfifo(release)
        with (self.lock_notice(self.lock) as listener,
              os.fdopen(os.open(release, os.O_RDWR), "wb", buffering=0) as gate,
              mock.patch.dict(os.environ, {"COPY_RELEASE": str(release), "COPY_IGNORE_TERM": "1",
                                          "COPY_SSH_NOTICE": os.environ["STAFF_TEST_LOCK_NOTICE"]})):
            copier = self.start_copy(seconds)
            try:
                self.assertEqual(self.notice(listener), b"ssh")
                # Trigger the timeout after SSH starts to ignore SIGTERM.
                if sys.platform == "linux":
                    signal_descendant(int(timeout_pid.read_text()), signal.SIGALRM)
                else:
                    os.kill(int(timeout_pid.read_text()), signal.SIGALRM)
                contender = subprocess.run(["flock", "-w", "3", str(self.lock), "true"],
                                           check=False, stdin=subprocess.DEVNULL)
                self.assertEqual(contender.returncode, 0, "The contender could not take the lock before the deadline.")
                errors = self.finish_copy(copier)
            finally:
                _ = gate.write(b"x")
        self.assertEqual(copier.returncode, 0)
        self.assertEqual(errors, f"staff: Mac copy failed: ssh timed out after {seconds:g} s\n")
        self.assertFalse(self.destination.exists())


if __name__ == "__main__":
    _ = unittest.main()
