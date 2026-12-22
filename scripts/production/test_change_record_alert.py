"""Tests for the change record alert (List 2607 plan A)."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from dataclasses import dataclass
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.alerts import registry, switch
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import change_record_alert, change_review, duty_alert, merge_records, staff, unrouted_alert


def _count(*, missing: int) -> merge_records.Count:
    deliveries = tuple(merge_records.Delivery(f"{place}" * 40, f"{place}" * 40, merge_records.DeliveryKind.DIRECT,
                                              f"List {2608 + 2 * place}: fix a typo")
                       for place in range(missing))
    return merge_records.Count(2, 2 - missing, 0, 0, 0, deliveries, (), ())


def _unchecked(_repo: Path, delivery: merge_records.Delivery, _published: object) -> tuple[str, ...]:
    """A test delivery names its item in its subject; a subject with "none" needs no entry."""
    if "none" in delivery.subject:
        return ()
    return tuple(merge_records.resolve_items("", [], [delivery.subject]))


def _record(item: str, merge: str, reviewer: str = "") -> merge_records.DeliveryRecord:
    return merge_records.DeliveryRecord(merge, item, merge_records.DeliveryKind.MERGE, merge, "main", ((merge, "fix"),), (),
                                        merge_records.NoVisibleChange("none", reviewer), "2026-12-15T00:00:00+00:00", "")


@dataclass(frozen=True)
class _Member:
    name: str


class _Snapshot:
    def by_id(self, _staff_id: staff.StaffId) -> _Member:
        return _Member("morty")


class ChangeRecordAlertTests(unittest.TestCase):
    addresses: list[str] = []
    send_fails: bool = False
    config: Path = Path()

    @override
    def setUp(self) -> None:
        self.addresses = []
        self.send_fails = False
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"UNIT_HISTORY_DIR": folder.name,
                                                                        "CONF_DIR": folder.name})))
        self.config = Path(folder.name) / "change_review.conf"
        _ = write_config_fixture(self.config, "change_record_count_since=2026-12-04\n")
        _ = cast(object, self.enterContext(mock.patch.object(switch, "switched_off", return_value=frozenset[int]())))
        holder = duty_alert.Recipient(staff.StaffId("morty-id"))
        _ = cast(object, self.enterContext(mock.patch.object(duty_alert, "configured", return_value=holder)))
        _ = cast(object, self.enterContext(mock.patch.object(staff, "snapshot", return_value=_Snapshot())))
        _ = cast(object, self.enterContext(mock.patch.object(change_review, "entry_keys", return_value=set[str]())))
        _ = cast(object, self.enterContext(mock.patch.object(unrouted_alert, "send_message", new=self.send)))

    def send(self, address: str, _sender: str, _message: str) -> None:
        if self.send_fails:
            raise RuntimeError("no route")
        self.addresses.append(address)

    def check(self, result: merge_records.Count) -> None:
        with (mock.patch.object(merge_records, "count", return_value=result),
              mock.patch.object(merge_records, "unchecked", new=_unchecked)):
            change_record_alert.check(Path("."))

    def test_one_alert_for_one_problem_set_and_the_studio_line_names_the_holder(self) -> None:
        self.check(_count(missing=1))
        self.check(_count(missing=1))
        self.assertEqual(len(self.addresses), 1)
        self.assertTrue(self.addresses[0].endswith("morty-id"), self.addresses[0])
        self.assertEqual(change_record_alert.studio_line(), "A finished change is missing from its List item (2608), so you cannot check it there. morty is fixing this.")
        self.check(_count(missing=2))
        self.assertEqual(change_record_alert.studio_line(),
                         "2 finished changes are missing from their List items (2608, 2610), so you cannot check them there. morty is fixing this.")

    def test_a_new_alert_goes_only_for_a_new_missing_change(self) -> None:
        self.check(_count(missing=2))
        self.check(_count(missing=1))
        self.assertEqual(len(self.addresses), 1)
        self.assertTrue(change_record_alert.studio_line().startswith("A finished change is missing"))
        self.check(_count(missing=3))
        self.assertEqual(len(self.addresses), 2)

    def test_a_clean_count_clears_the_line_and_a_change_that_comes_back_sends_no_second_alert(self) -> None:
        self.check(_count(missing=1))
        self.check(_count(missing=0))
        self.assertEqual(change_record_alert.studio_line(), "")
        self.check(_count(missing=1))
        self.assertEqual(len(self.addresses), 1)
        self.assertTrue(change_record_alert.studio_line().startswith("A finished change is missing"))

    def test_with_no_duty_holder_nothing_is_sent_and_the_line_names_nobody(self) -> None:
        nobody = duty_alert.Recipient(staff.StaffId("owner-id"), staff.Duty.CHANGE_RECORD_ALERTS)
        with mock.patch.object(duty_alert, "configured", return_value=nobody), redirect_stderr(io.StringIO()) as err:
            self.check(_count(missing=1))
        self.assertEqual(self.addresses, [])
        self.assertIn("no staff row holds change-record-alerts", err.getvalue())
        self.assertEqual(change_record_alert.studio_line(),
                         "A finished change is missing from its List item (2608), so you cannot check it there.")

    def test_a_value_fault_does_not_stop_the_merge_tool(self) -> None:
        with mock.patch.object(merge_records, "count", side_effect=ValueError("bad date")), \
                redirect_stderr(io.StringIO()) as err:
            change_record_alert.check(Path("."))
        self.assertIn("change record alert: bad date", err.getvalue())

    def test_a_switched_off_alert_sends_nothing_and_shows_no_line(self) -> None:
        with mock.patch.object(switch, "switched_off", return_value=frozenset({change_record_alert.CHANGE_RECORD_ALERT})):
            self.check(_count(missing=1))
            self.assertEqual(change_record_alert.studio_line(), "")
        self.assertEqual(self.addresses, [])

    def test_a_send_fault_does_not_stop_the_merge_tool_and_the_next_check_sends(self) -> None:
        self.send_fails = True
        self.check(_count(missing=1))
        self.send_fails = False
        self.check(_count(missing=1))
        self.assertEqual(len(self.addresses), 1)

    def test_a_blank_start_date_turns_the_count_off(self) -> None:
        _ = write_config_fixture(self.config, "change_record_count_since=\n")
        self.check(_count(missing=1))
        self.assertEqual(self.addresses, [])
        self.assertFalse(change_record_alert.state_path().exists())

    def test_only_changes_nate_cannot_check_count(self) -> None:
        """Records that wait for their reviewer, duplicates, changes off main and deliveries with no entry need no box."""
        quiet = merge_records.Delivery("9" * 40, "9" * 40, merge_records.DeliveryKind.MERGE, "Merge docs: none")
        waiting = _record("L2700", "8" * 40)
        self.check(merge_records.Count(3, 0, 0, 0, 0, (quiet,), (waiting,), ("7" * 40,), (), (waiting,)))
        self.assertEqual(self.addresses, [])
        self.assertEqual(change_record_alert.studio_line(), "")

    def test_one_change_for_two_items_counts_once(self) -> None:
        merge = "6" * 40
        self.check(merge_records.Count(2, 0, 0, 0, 0, (), (), (), (_record("L2701", merge), _record("L2702", merge))))
        self.assertEqual(change_record_alert.studio_line(),
                         "A finished change is missing from its List item (2701, 2702), so you cannot check it there. morty is fixing this.")

    def test_the_alerts_page_has_one_row_with_this_number(self) -> None:
        rows = [alert for alert in registry.alerts() if alert.number == change_record_alert.CHANGE_RECORD_ALERT]
        self.assertEqual([row.program for row in rows], ["scripts/production/change_record_alert.py"])
        self.assertEqual(rows[0].goes_to, registry.DutyRoute("change_review", "change_record_alert_recipient"))


if __name__ == "__main__":
    _ = unittest.main()
