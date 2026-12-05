"""Verify the Mac copy with private state and local stand-ins."""
from __future__ import annotations

import fcntl
import io
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import AbstractContextManager, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.lib.process_group import signal_descendant
from scripts.lib.atomic_file import write_text_atomic
from scripts.agents import remote
from scripts.message import review_hold
from scripts.message.test_review_hold import write_legacy_hold
from scripts.production import staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id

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

FAKE_SSH = """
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


def copy_staff_to_fixture_mac(home: Path, *, reachable: bool = True) -> Path:
    with tempfile.TemporaryDirectory(dir=home) as directory:
        tools = Path(directory)
        packet, reply = tools / "packet", tools / "reply"
        ssh = '''#!/bin/sh
set -e
case "$4" in
    *staff.receive_mac_review_copy*)
        if [ -f "$FIXTURE_MAC_REPLY" ]; then
            cmp - "$FIXTURE_MAC_PACKET"
            cat "$FIXTURE_MAC_REPLY"
        else
            cat > "$FIXTURE_MAC_PACKET"
        fi ;;
    *) HOME="$FIXTURE_MAC_HOME" exec sh -c "$4" ;;
esac
'''
        write_text_atomic(tools / "ssh", ssh if reachable else '#!/bin/sh\nexit 255\n', new_file_mode=0o700)
        errors = io.StringIO()
        with (mock.patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}", "FIXTURE_MAC_HOME": str(home),
                                          "FIXTURE_MAC_PACKET": str(packet), "FIXTURE_MAC_REPLY": str(reply)}),
              mock.patch.object(staff, "_copies_staff_to_mac", return_value=True), redirect_stderr(errors)):
            copy_to_mac(detached=False)
            if packet.exists():
                # Run the receiver in the test's checkout. Return its reply through the SSH fixture.
                with (packet.open(encoding="utf-8") as payload, reply.open("w", encoding="utf-8") as confirmed,
                      mock.patch.dict(os.environ, {"HOME": str(home)}), redirect_stdout(confirmed),
                      mock.patch.object(review_hold, "_run_timer", return_value=False), redirect_stderr(io.StringIO())):
                    staff.receive_mac_review_copy(payload)
                copy_to_mac(detached=False)
        if reachable and errors.getvalue():
            raise AssertionError(errors.getvalue().strip())
    return home / ".local/state/staff/staff.json"


# The staff owner starts through the real launcher, before a test replaces subprocess.Popen.
START_PROCESS = subprocess.Popen


@dataclass
class CopyRunner:
    launches: list[dict[str, object]] = field(default_factory=list)
    sends: list[list[str]] = field(default_factory=list)
    on_launch: Callable[[], None] = lambda: None
    result: subprocess.CompletedProcess[str] = field(default_factory=lambda: subprocess.CompletedProcess([], 0, "", ""))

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

    def test_review_queue_write_failure_does_not_stop_the_staff_write(self) -> None:
        path = use_default()
        row = staff.ensure("showrunner", name="copy", runtime_id="019b3a40-4250-7000-8000-000000000003")
        saved = path.with_name("mac-review-copies")
        _ = saved.write_text("the queue path is unavailable")
        current = staff.native_id("019b3a40-4250-7000-8000-000000000004")
        errors = io.StringIO()
        with redirect_stderr(errors):
            written = staff.update_current_session(row.current_session, current)
        self.assertEqual(written.current_session, current)
        self.assertEqual(staff.local_snapshot().by_id(row.id), written)
        self.assertEqual(len(self.runner.launches), 2)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("staff: Mac copy failed:", errors.getvalue())
        self.assertIn("mac-review-copies", errors.getvalue())

    def test_remote_command_uses_a_same_folder_temporary_and_atomic_rename(self) -> None:
        path = use_default()
        _ = staff.ensure("showrunner", name="atomic", runtime_id="019b3a40-4250-7000-8000-000000000003")
        copy_to_mac(detached=False)
        arguments, = self.runner.sends
        self.assertEqual(arguments[:4], ["flock", str(path.with_name("mac-copy.lock")), "sh", "-c"])
        self.assertEqual(arguments[5:8], ["sh", str(remote.STANDARD_TIME_LIMIT["seconds"]), "mac"])
        self.assertEqual(arguments[-2], str(path))
        command = arguments[-3]
        self.assertIn('directory="$HOME/.local/state/staff"', command)
        self.assertIn('mktemp "$directory/staff.json.mac-copy.XXXXXXXX"', command)
        self.assertLess(command.index('cat > "$temporary"'), command.index('mv -f'))
        self.assertIn('mv -f "$temporary" "$directory/staff.json"', command)
        self.assertIn('trap \'rm -f "$temporary"', command)


class MacReviewCopyTests(StaffTestCase):
    def test_copy_keeps_an_unreadable_hold_until_it_can_confirm_the_move(self) -> None:
        row = fixture_member("showrunner", name="review-owner")
        old = staff.native_id(fixture_runtime_id("mac-unreadable-review"))
        _ = staff.update_current_session(row.current_session, old)
        current = staff.native_id(fixture_runtime_id("mac-recovered-review"))
        with (mock.patch.object(staff, "_copies_staff_to_mac", return_value=True), mock.patch.object(staff, "_copy_to_mac")):
            _ = staff.update_current_session(old, current)
        queue = staff.record_path().with_name("mac-review-copies") / old
        mac = self.root / "mac-home"
        _ = write_legacy_hold(mac, old, 10.0)
        root = mac / ".local/state/adhoc_review"
        hold_directory = root / ".holds"
        saved = root / "saved"
        _ = hold_directory.rename(saved)
        _ = hold_directory.write_text("this path cannot be read as a directory")
        receipt = root / ".legacy-clears" / old

        copy = copy_staff_to_fixture_mac(mac)
        self.assertEqual(staff.StaffSnapshot.decode(copy.read_text()).by_current_session(current),
                         staff.local_snapshot().by_current_session(current))
        self.assertEqual(receipt.read_text(), row.id)
        self.assertEqual(queue.read_text(), row.id)

        hold_directory.unlink()
        _ = saved.rename(hold_directory)
        _ = copy_staff_to_fixture_mac(mac)
        self.assertFalse((hold_directory / f"{old}.json").exists())
        self.assertFalse(receipt.exists())
        self.assertFalse(queue.exists())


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
