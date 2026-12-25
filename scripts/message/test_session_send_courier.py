"""Test which program send_argv selects for a recipient, on a private staff record."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import cast
from unittest import mock

from scripts.lib import machines
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.build_queue import head_stall
from scripts.buildlog import mac_idle, machine_watch
from scripts.lint import sweep
from scripts.message import session_send
from scripts.message.session_send_test_support import forbid_real_sender
from scripts.production import duty_alert, land_queue, staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member
from scripts.whoami import quota_alert

# Run a script with its arguments. The first argument moves the clock by a number of seconds.
MOVED_CLOCK = """import runpy, sys, time
real, offset = time.time, float(sys.argv[1])
time.time = lambda: real() + offset
del sys.argv[:2]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def setUpModule() -> None:
    forbid_real_sender()


class CourierSelectionTests(StaffTestCase):
    def unit(self, name: str) -> staff.StaffRow:
        return fixture_member("unit", name=name, parent=fixture_member("showrunner", name="runner").id)

    def set_mailbox(self, row: staff.StaffRow, value: object) -> None:
        """Write the field as the staff authority will write it."""
        path = staff.record_path()
        record = cast(dict[str, list[dict[str, object]]], json.loads(path.read_text()))
        next(fields for fields in record["rows"] if fields["id"] == row.id)["mailbox"] = value
        _ = path.write_text(json.dumps(record))

    def use_private_programs(self) -> Path:
        """Give a PATH without the program folders of the home. A cargo-courier of this machine must not be found."""
        self.assertTrue(Path.home().is_relative_to(self.root), Path.home())
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"PATH": str(self.root / "bin")})))
        return Path.home() / ".local/bin/cargo-courier"

    def queued_notices(self, words: str) -> list[str]:
        return [text for path in (self.root / "state/message/queue").glob("*")
                for text in path.read_text().splitlines() if words in text]

    def assert_send_py(self, *arguments: str, urgent: bool = False) -> None:
        expected = [sys.executable, str(session_send.SEND_SCRIPT), *arguments, *(["--urgent"] if urgent else [])]
        self.assertEqual(session_send.send_argv(*arguments, urgent=urgent), expected)

    def test_a_row_without_the_field_keeps_send_py(self) -> None:
        row, moved = self.unit("ordinary"), self.unit("moved")
        self.set_mailbox(moved, "cargo-courier")
        for target in (f"staff:{row.id}", row.id, row.name, f"session:{moved.current_session}",
                       f"codex:{moved.current_session}", "uds:/fixture/socket", "worker:moved", "staff:absent", "user"):
            with self.subTest(target=target):
                self.assert_send_py("--to", target, "--from", "fixture", "--text", "One line.", urgent=True)

    def test_a_moved_row_uses_cargo_courier_by_its_staff_address(self) -> None:
        row = self.unit("moved")
        self.set_mailbox(row, "cargo-courier")
        program = self.use_private_programs()
        program.parent.mkdir(parents=True)
        program.touch(0o700)
        for target in (f"staff:{row.id}", row.id, row.name, "runner/moved"):
            with self.subTest(target=target):
                self.assertEqual(
                    session_send.send_argv("--from", "fixture", "--to", target, "--text", "--key", urgent=True),
                    [str(program), "send", "--to", f"staff:{row.id}", "--from", "fixture", "--text", "--key", "--urgent"])
        self.assertEqual(session_send.send_argv(f"--to=staff:{row.id}", "--timeout=5", "--here", urgent=False),
                         [str(program), "send", "--to", f"staff:{row.id}", "--timeout", "5", "--here"])

    def test_a_missing_program_stops_the_send_and_gives_one_notice_each_day_for_all_members(self) -> None:
        first, second, reader = self.unit("first"), self.unit("second"), self.unit("reader")
        _ = staff.move_duty(staff.Duty.MESSAGE_OWNER_NOTICES, reader.id)
        self.assertFalse(self.use_private_programs().exists())
        for row in (first, second):
            self.set_mailbox(row, "cargo-courier")
        machine = machines.this_machine()
        noon = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
        next_noon = noon + timedelta(days=1)
        for row, clock in ((first, noon), (second, noon), (first, next_noon)):
            with self.subTest(member=row.name, clock=clock):
                command = session_send.send_argv("--to", row.name, "--text", "x", urgent=False)
                self.assertNotIn(str(session_send.SEND_SCRIPT), command)
                moved = [command[0], "-c", MOVED_CLOCK, str(clock.timestamp() - time.time()), *command[1:]]
                result = subprocess.run(moved, cwd=Path(__file__).resolve().parents[2], env=os.environ,
                                        capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (
                    2, f"REFUSED: {row.name} ({row.id}): cargo-courier is not found in PATH, ~/.local/bin or ~/.cargo/bin\n",
                    ""))
        lines = self.queued_notices("cargo-courier is not found")
        self.assertTrue(all(f"staff:{reader.id}" in line for line in lines), lines)
        notices = [cast(dict[str, object], json.loads(line)) for line in lines]
        program = sha256(b"cargo-courier").hexdigest()
        self.assertEqual([notice["key"] for notice in notices], [
            f"missing-recipient:owner:courier-program:{machine}:{program}:{clock:%Y-%m-%d}" for clock in (noon, next_noon)])
        self.assertEqual({notice["text"] for notice in notices}, {
            f"Delivery to staff:{first.id} from session_send.py. REFUSED: first ({first.id}): "
            + "cargo-courier is not found in PATH, ~/.local/bin or ~/.cargo/bin.\n"
            + f"Sends from {machine} to members whose mailbox belongs to cargo-courier are refused. "
            + f"Install cargo-courier on {machine}, or correct courier.program in send.conf."})

    def test_send_py_keeps_each_command_that_cargo_courier_refuses(self) -> None:
        row = self.unit("moved")
        self.set_mailbox(row, "cargo-courier")
        address = f"staff:{row.id}"
        for arguments in (("--to", address, "--text", "x", "--key", "fixture"), ("--to", address, "--review-delivery"),
                          ("retire", "--to", address), ("--text", "x"), ("--to", address, "--to", address), ("--to",)):
            with self.subTest(arguments=arguments):
                self.assert_send_py(*arguments)
        override = Path("/fixture/send.py")
        self.assertEqual(session_send.send_argv("--to", address, urgent=False, send_script=override),
                         [sys.executable, str(override), "--to", address])

    def test_a_key_of_each_caller_selects_send_py(self) -> None:
        """A caller that adds the key after the selection gives it to cargo-courier, which refuses it."""
        row = self.unit("moved")
        self.set_mailbox(row, "cargo-courier")
        address = f"staff:{row.id}"
        recipient = duty_alert.Recipient(row.id)
        done = subprocess.CompletedProcess[str]([], 0, "SENT: fixture\n", "")
        commands: list[list[str]] = []

        def stall(command: list[str], _: str) -> bool:
            commands.append(command)
            return True

        for key in ("session key", "urgent session key"):
            commands.append(session_send.session_send_argv(address, urgent=key.startswith("urgent"), once_key=key))
        with (mock.patch.object(subprocess, "run", return_value=done) as run,
              mock.patch.object(duty_alert, "recipient", return_value=recipient)):
            _ = sweep.send_holder_message(address, "x", repeat=sweep.CrossingSendKey("sweep", 5))
            _ = machine_watch.send_session(address, "x", "machine")
            _ = machine_watch.send_session(address, "x", "machine once", once_per_key=True)
            _ = land_queue.send_merge_wake(row.id, "x", key="wake")
            _ = mac_idle.notify_build_queue("x", identity=mac_idle.OutageMessage(1, 2.0, "outage"))
            _ = quota_alert.relay(address, "x", "relay")
            _ = quota_alert.relay(address, "x", quota_alert.RelayOnceKey("relay once"))
            commands.extend(cast(list[str], call.args[0]) for call in run.call_args_list)
        with mock.patch.object(duty_alert, "recipient", return_value=recipient):
            _ = head_stall._send_alert("stall", "x", stall)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual([command[command.index("--key") + 1] for command in commands],
                         ["session key", "urgent session key", "sweep", "machine", "machine once", "wake", "outage",
                          "relay", "relay once", "stall"])
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(command[:2], [sys.executable, str(session_send.SEND_SCRIPT)])

    def test_an_unknown_owner_stops_the_send_and_names_the_row(self) -> None:
        row, reader = self.unit("odd"), self.unit("reader")
        _ = staff.move_duty(staff.Duty.MESSAGE_OWNER_NOTICES, reader.id)

        def assert_refused(value: object, *interpreter_options: str) -> None:
            self.set_mailbox(row, value)
            python, *program = session_send.send_argv("--to", row.name, "--text", "x", urgent=False)
            result = subprocess.run([python, *interpreter_options, *program], cwd=Path(__file__).resolve().parents[2],
                                    env=os.environ, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (
                2, f"REFUSED: odd ({row.id}): the staff row names an unknown mailbox owner: {value!r}\n", ""))

        for value in ("other", "", 1, None, "other"):
            with self.subTest(value=value):
                assert_refused(value)
        # Each wrong value gives the holder of the message notices one notice.
        notices = self.queued_notices("unknown mailbox owner")
        self.assertEqual(len(notices), 4)
        self.assertTrue(all(f"staff:{reader.id}" in text for text in notices), notices)
        # The test guard puts PYTHONPATH back in a child environment, so -E makes the child ignore it.
        # The guard still refuses a write to the live message state. The private queue proves the private folders.
        assert_refused("no python path", "-E")
        plain = self.queued_notices("no python path")
        self.assertEqual(len(plain), 1)
        self.assertIn(f"staff:{reader.id}", plain[0])

    def test_a_failed_notice_keeps_the_refusal(self) -> None:
        row = self.unit("odd")
        self.set_mailbox(row, "other")
        command = session_send.send_argv("--to", row.name, "--text", "x", urgent=False)
        result = subprocess.run(command, cwd=Path(__file__).resolve().parents[2], env=os.environ,
                                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 2)
        self.assertTrue(result.stdout.startswith(f"REFUSED: odd ({row.id})"), result.stdout)
        self.assertIn(f"session_send: no notice about {row.id}: ", result.stderr)

    def test_an_unreadable_record_leaves_the_fault_to_send_py(self) -> None:
        row = self.unit("moved")
        self.set_mailbox(row, "cargo-courier")
        for error in (staff.StaffUnreadable("fixture"), staff.StaffAbsent("fixture"), OSError("fixture")):
            with self.subTest(error=type(error).__name__), mock.patch.object(staff, "local_snapshot", side_effect=error):
                self.assert_send_py("--to", f"staff:{row.id}", "--text", "x")

    def test_a_staff_edit_keeps_the_field(self) -> None:
        row = self.unit("moved")
        self.set_mailbox(row, "cargo-courier")
        _ = staff.set_home(row.id, staff.SessionHome(self.root / ".claude3"))
        kept = staff.snapshot().by_id(row.id)
        assert kept is not None
        self.assertIs(kept.mailbox_owner, staff.MailboxOwner.CARGO_COURIER)
