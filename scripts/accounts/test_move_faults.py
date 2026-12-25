"""Tests for the message to the holder of the move-faults duty."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import AbstractContextManager, redirect_stderr
from dataclasses import replace
from pathlib import Path
from typing import cast, override
from unittest.mock import Mock, patch

from scripts.accounts import move_faults
from scripts.alerts import switch
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import send_budget, send_result
from scripts.production import staff, unrouted_alert
from scripts.production.staff_test_support import duty_holder_fixture
from scripts.whoami import quota_alert

FAULT = move_faults.MoveFault("the move did not start.", "no quota", "Move by hand.", "units", ("claude1",),
                              "claude2", ("alpha", "beta"))


class MoveFaultTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.message: Mock = Mock()

    @override
    def setUp(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="move-faults-")))
        _ = self.enterContext(cast(AbstractContextManager[object], patch.dict(os.environ, {"CONF_DIR": str(folder)})))
        _ = write_config_fixture(folder / "accounts.conf", "move.alert_repeat_minutes=60\n")
        _ = write_config_fixture(folder / "console.conf", "owner.default=fixture-owner\n")
        self.message.return_value = (send_result.send_outcome(0, "SENT: fixture\n"), "")
        _ = self.enterContext(patch.object(unrouted_alert, "message_outcome", self.message))
        _ = self.enterContext(patch.object(send_budget, "seconds", return_value=1.0))
        _ = self.enterContext(patch.object(switch, "allowed", return_value=True))

    def test_the_text_leaves_out_each_fact_that_is_not_known(self) -> None:
        self.assertEqual(FAULT.text, "Move fault: the move did not start.\nGroup: units\nAccount to leave: claude1\n"
                         + "Next account: claude2\nSessions: 2: alpha, beta\nCause: no quota\nAction: Move by hand.")
        self.assertEqual(move_faults.MoveFault("the move did not start.", "", "Move by hand.").text,
                         "Move fault: the move did not start.\nAction: Move by hand.")

    def test_the_message_goes_to_the_duty_holder_or_to_the_console_owner(self) -> None:
        holder = duty_holder_fixture(staff.Duty.MOVE_FAULTS)
        owner = staff.StaffRow(staff.StaffId("fixture-owner"), "producer", "owner", staff.StaffRoot(),
                               current_session=staff.StaffId("fixture-owner-session"))
        hint = "No staff row holds move-faults; run agents duty move move-faults --to STAFF.\n"
        for rows, address, text in (((holder, owner), f"staff:{holder.id}", FAULT.text),
                                    ((owner,), "staff:fixture-owner", hint + FAULT.text)):
            with self.subTest(address=address), patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(rows)):
                self.assertEqual(move_faults.receiver(), address)
                self.assertTrue(move_faults.send(FAULT, "fixture-key"))
            self.assertEqual(self.message.call_args.args, (
                address, "accounts", text, "--key", "fixture-key", "--repeat-minutes", "60", "--urgent"))

    def test_a_failed_send_or_route_asks_for_a_retry(self) -> None:
        errors = io.StringIO()
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())), redirect_stderr(errors)):
            self.assertEqual(move_faults.receiver(), "")
            self.assertFalse(move_faults.send(FAULT, "fixture-key"))
        self.message.assert_not_called()
        self.message.return_value = (send_result.UnconfirmedSendOutcome(), "fixture failure")
        holder = duty_holder_fixture(staff.Duty.MOVE_FAULTS)
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((holder,))), redirect_stderr(errors)):
            self.assertFalse(move_faults.send(FAULT, "fixture-key"))
        self.assertIn("could not send the move fault: fixture failure", errors.getvalue())

    def test_a_switched_off_alert_has_no_receiver_and_counts_as_sent(self) -> None:
        with patch.object(switch, "allowed", return_value=False):
            self.assertEqual(move_faults.receiver(), "")
            self.assertTrue(move_faults.send(FAULT, "fixture-key"))
        self.message.assert_not_called()


    def test_with_a_test_role_only_test_staff_get_the_message(self) -> None:
        holder = duty_holder_fixture(staff.Duty.MOVE_FAULTS)
        with patch.object(quota_alert, "quota_test_role", return_value="i1716-trial"):
            for kind, address in (("producer", ""), ("test_producer", f"staff:{holder.id}")):
                row = replace(holder, kind=cast(staff.Kind, kind))
                with self.subTest(kind=kind), patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((row,))):
                    self.message.reset_mock()
                    self.assertEqual(move_faults.receiver(), address)
                    self.assertTrue(move_faults.send(FAULT, "fixture-key"))
                    self.assertEqual(self.message.call_count, int(bool(address)))


if __name__ == "__main__":
    _ = unittest.main()
