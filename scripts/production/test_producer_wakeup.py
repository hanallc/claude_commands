"""Check who gets the producer wakeup message, and when. All state is in fixture folders."""

from __future__ import annotations

import io
import os
import subprocess
import unittest
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import override
from unittest import mock

from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import send, session_send
from scripts.message.send_test_support import SendFixture
from scripts.message.send_test_support import setUpModule as setUpModule
from scripts.message.test_review_hold import FakeProducerTimers
from scripts.message.test_send_budget import write_configs
from scripts.production import producer_wakeup, staff, unrouted_alert
from scripts.production.staff_test_support import duty_holder_fixture

START = datetime(2026, 12, 25, 7, tzinfo=UTC)
ARRIVAL_DELAY = timedelta(minutes=15)


def producer(identity: str) -> staff.StaffRow:
    return staff.StaffRow(staff.StaffId(identity), "producer", f"name-{identity}", staff.StaffRoot(),
                          current_session=staff.StaffId(f"session-{identity}"))


def option(command: Sequence[str], name: str) -> str:
    return command[command.index(name) + 1]


class ProducerWakeupTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.rows: list[staff.StaffRow] = []
        self.clock: datetime = START
        self.arrivals: dict[str, datetime] = {}
        self.results: dict[str, tuple[int, str]] = {}
        self.accepted: list[str] = []
        self.attempts: list[tuple[str, str]] = []
        self.times: Path = Path()
        self.holder: staff.StaffRow = replace(
            duty_holder_fixture(staff.Duty.MESSAGE_OWNER_NOTICES), kind="showrunner")
        self.notices: list[tuple[str, str]] = []
        self.notice_errors: list[Exception] = []

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        _ = write_config_fixture(root / "config/producer_wakeup.conf",
                                 "repeat_hours=4\ntolerance_minutes=30\nrun_share=0.25\n")
        _ = write_config_fixture(root / "config/lint.conf")
        write_configs(root / "config")
        self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(root / "config"), "XDG_STATE_HOME": str(root)}))
        _ = self.enterContext(mock.patch.object(
            staff, "snapshot", side_effect=lambda: staff.StaffSnapshot((*self.rows, self.holder))))
        _ = self.enterContext(mock.patch.object(producer_wakeup, "run_sender", side_effect=self.deliver))
        _ = self.enterContext(mock.patch.object(unrouted_alert, "send_message", side_effect=self.deliver_notice))
        self.times = root / "producer-wakeup/accepted-sends.json"

    def deliver(self, command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        """Keep a message for its group, as send.py does, and skip inside the window from its arrival."""
        identity = option(command, "--to").removeprefix("staff:")
        code, output = self.results.get(identity, (0, "KEPT: saved for the batch"))
        window = timedelta(minutes=float(option(command, "--repeat-minutes")))
        if identity in self.arrivals and self.clock - self.arrivals[identity] < window:
            code, output = 0, "SKIPPED: inside the repeat window"
        if output.startswith("KEPT"):
            self.arrivals[identity] = self.clock + ARRIVAL_DELAY
            self.accepted.append(identity)
        self.attempts.append((identity, output.partition(":")[0]))
        return subprocess.CompletedProcess(command, code, output + "\n", "")

    def deliver_notice(self, recipient: str, _sender: str, message: str, *, timeout: float, key: str) -> None:
        del timeout, key
        self.notices.append((recipient, message))
        if self.notice_errors:
            raise self.notice_errors.pop()

    def wake(self, at: datetime, *, code: int = 0, reasons: Sequence[str] = ()) -> list[str]:
        """Do one run and return the producers whose message send.py accepted. Only a failed run gives a notice."""
        self.clock = at
        self.accepted = []
        self.notices = []
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            self.assertEqual(producer_wakeup.run(at), code, output.getvalue())
        self.assertEqual([recipient for recipient, _ in self.notices], [f"staff:{self.holder.id}"] * code)
        for reason in reasons:
            self.assertIn(reason, self.notices[0][1])
        return self.accepted

    def test_each_producer_gets_one_message_in_four_hours(self) -> None:
        self.rows = [producer(identity) for identity in "gfedcba"]
        self.rows.append(replace(producer("test"), kind="test_producer"))
        runs = [self.wake(START + timedelta(hours=hour, seconds=(40, -40, 5)[hour % 3])) for hour in range(24)]
        self.assertEqual(runs, [["a", "b"], ["c", "d"], ["e", "f"], ["g"]] * 6)
        self.assertNotIn("SKIPPED", [outcome for _, outcome in self.attempts])

    def test_a_skipped_send_gives_its_place_to_the_next_producer(self) -> None:
        self.rows = [producer(identity) for identity in "abcde"]
        self.results["a"] = (0, "SKIPPED: one copy waits")
        self.assertEqual(self.wake(START), ["b", "c"])
        self.results.clear()
        self.assertEqual(self.wake(START + timedelta(hours=1)), ["a", "d"])

    def test_a_failed_send_does_not_stop_the_others_and_goes_first_in_the_next_run(self) -> None:
        for hour, identity in enumerate("edc"):
            self.rows.append(producer(identity))
            self.assertEqual(self.wake(START + timedelta(hours=hour)), [identity])
        self.results["e"] = (3, "FAILED: no transport")
        self.assertEqual(self.wake(START + timedelta(hours=6), code=1, reasons=["name-e: failed: no transport"]), ["d"])
        self.assertNotIn("name-d", self.notices[0][1])
        self.results.clear()
        self.assertEqual(self.wake(START + timedelta(hours=7)), ["e"])

    def test_a_failed_notice_changes_no_result_of_the_run(self) -> None:
        self.rows = [producer("a"), producer("b"), producer("c"), producer("d"), producer("e")]
        self.results["a"] = (3, "FAILED: no transport")
        for hour, (error, accepted) in enumerate((
                (RuntimeError("no transport"), ["b", "c"]),
                (subprocess.TimeoutExpired("send.py", 1), ["d", "e"]))):
            with self.subTest(error=error):
                self.notice_errors = [error]
                self.assertEqual(self.wake(START + timedelta(hours=hour), code=1), accepted)
                self.assertEqual(self.notice_errors, [])
        self.assertEqual(sorted(producer_wakeup.read_times(self.times, self.clock)), ["b", "c", "d", "e"])

    def test_an_unconfirmed_send_gets_no_second_message(self) -> None:
        self.rows = [producer("a")]
        self.results["a"] = (5, "PENDING: an earlier send is not confirmed")
        self.assertEqual(self.wake(START, code=1, reasons=["name-a: pending"]), [])
        self.results.clear()
        self.assertEqual(self.wake(START + timedelta(hours=1)), [])
        self.assertEqual(self.wake(START + timedelta(hours=4)), ["a"])

    def test_the_job_follows_the_current_producers(self) -> None:
        self.rows = [producer("b"), producer("c")]
        self.assertEqual(self.wake(START), ["b"])
        self.rows = [producer("c"), producer("d")]
        self.assertEqual(self.wake(START + timedelta(hours=1)), ["c"])
        self.assertEqual(list(producer_wakeup.read_times(self.times, self.clock)), ["c"])
        self.assertEqual(self.wake(START + timedelta(hours=5)), ["d"])

    def test_a_damaged_time_file_is_reported_and_replaced(self) -> None:
        self.rows = [producer("a")]
        self.times.parent.mkdir()
        for saved in ("not a time", (START + timedelta(days=400)).isoformat(), "0001-01-01T00:00:00+14:00"):
            with self.subTest(saved=saved):
                self.arrivals.clear()
                _ = self.times.write_text(f'{{"a": "{saved}"}}')
                self.assertEqual(self.wake(START, code=1, reasons=[str(self.times)]), ["a"])
                self.assertEqual(self.wake(START + timedelta(hours=1)), [])

    def test_a_producer_on_hold_gets_its_message_after_the_hold(self) -> None:
        self.rows = [producer(identity) for identity in "abcde"]
        runs = [self.wake(START + timedelta(hours=hour)) for hour in range(3)]
        self.assertEqual(runs, [["a", "b"], ["c", "d"], ["e"]])
        active = self.rows
        self.rows = [replace(active[0], paused=staff.Paused("", "", "")),
                     replace(active[1], exited=staff.Exited("", "", "")), *active[2:]]
        runs = [self.wake(START + timedelta(hours=hour)) for hour in range(3, 7)]
        self.assertEqual(runs, [[], [], ["c", "d"], ["e"]])
        self.rows = active
        runs = [self.wake(START + timedelta(hours=hour)) for hour in range(7, 11)]
        self.assertEqual(runs, [["a", "b"], [], ["c", "d"], ["e"]])

    def test_a_tolerance_as_long_as_the_interval_sends_nothing(self) -> None:
        self.rows = [producer("a")]
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "producer_wakeup.conf",
                                 "repeat_hours=4\ntolerance_minutes=240\nrun_share=0.25\n")
        self.assertEqual(self.wake(START, code=1, reasons=["tolerance_minutes must be shorter"]), [])


class WakeupDeliveryTests(SendFixture):
    def deliver(self, command: Sequence[str], words: str = producer_wakeup.MESSAGE) -> subprocess.CompletedProcess[str]:
        """Run the real send.py code in this process. The command starts with the interpreter and the script."""
        output, errors = io.StringIO(), io.StringIO()
        with (mock.patch("sys.stdin", io.StringIO(words)), redirect_stdout(output),
              redirect_stderr(errors)):
            code = send.main(list(command[2:]))
        return subprocess.CompletedProcess(command, code, output.getvalue(), errors.getvalue())

    def wake(self, at: datetime) -> str:
        output = io.StringIO()
        with (mock.patch.object(producer_wakeup, "run_sender", side_effect=self.deliver),
              mock.patch.object(session_send, "send_words", side_effect=AssertionError("a good run gives no notice")),
              mock.patch.object(send, "now", return_value=at), redirect_stdout(output)):
            self.assertEqual(producer_wakeup.run(at), 0, output.getvalue())
        return output.getvalue()

    def test_a_failed_run_gives_one_notice_each_day(self) -> None:
        at = self.producer_batch()
        self.session("holder", "Holder")
        self.staff_rows["holder"] = replace(self.staff_rows["holder"], duties=(staff.Duty.MESSAGE_OWNER_NOTICES,))
        _ = write_config_fixture(self.root / "config/producer_wakeup.conf",
                                 "repeat_hours=4\ntolerance_minutes=240\nrun_share=1\n")
        _ = write_config_fixture(self.root / "config/lint.conf")

        def send_words(words: str, *arguments: str, urgent: bool, timeout: float,
                       environment: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
            del timeout, environment
            return self.deliver(session_send.send_argv(*arguments, urgent=urgent), words)

        for hours, notices in ((0, 1), (1, 1), (24, 2)):
            now = at + timedelta(hours=hours)
            errors = io.StringIO()
            with (mock.patch.object(session_send, "send_words", side_effect=send_words),
                  mock.patch.object(send, "now", return_value=now), redirect_stderr(errors)):
                self.assertEqual(producer_wakeup.run(now), 1)
            self.assertNotIn("notice is not confirmed", errors.getvalue())
            texts = [message.text for message in self.relayed]
            self.assertEqual(len(texts), notices, texts)
            self.assertIn("tolerance_minutes must be shorter", texts[-1])

    def test_the_key_holds_for_each_producer_and_across_a_new_session(self) -> None:
        at = self.producer_batch()
        self.session("other", "Other")
        self.staff_rows["other"] = replace(self.staff_rows["other"], kind="producer", unit_type=staff.NotUnit())
        _ = write_config_fixture(self.root / "config/producer_wakeup.conf",
                                 "repeat_hours=4\ntolerance_minutes=30\nrun_share=1\n")
        _ = write_config_fixture(self.root / "config/lint.conf")
        times = producer_wakeup.state_folder() / "accepted-sends.json"

        first = self.wake(at)
        self.assertIn("Recipient: kept", first)
        self.assertIn("Other: kept", first)
        # Without the saved times, only the key of send.py can stop a second message.
        times.unlink()
        self.assertIn("Recipient: skipped", self.wake(at + timedelta(seconds=30)))
        timer = next(timer for timer in FakeProducerTimers(self.root).callbacks() if "recipient" in timer.callback)
        self.run_producer_callback(at + timedelta(minutes=2), timer)
        group, = self.relayed
        self.assertEqual(self.batch_text(group).count(producer_wakeup.MESSAGE.splitlines()[0]), 1)

        row = self.staff_rows["recipient"]
        (self.root / "sessions/recipient.json").unlink()
        self.session("after-restart", row.name)
        del self.staff_rows["after-restart"]
        self.staff_rows["recipient"] = replace(row, current_session=staff.StaffId("after-restart"))
        self.assertIn("Recipient: skipped", self.wake(at + timedelta(hours=3)))
        self.assertIn("Recipient: kept", self.wake(at + timedelta(hours=4)))


if __name__ == "__main__":
    _ = unittest.main()
