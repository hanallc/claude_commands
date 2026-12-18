"""The List producer holder is the native conversation on the producer row with the page.list.owner id."""
from __future__ import annotations

from unittest import mock

from scripts.message import list_keeper_identity
from scripts.production import staff
from scripts.production.staff_test_support import fixture_list_producer, StaffTestCase, fixture_member, fixture_runtime_id


class ListKeeperIdentityTests(StaffTestCase):
    def test_the_holder_is_the_row_and_follows_a_new_conversation(self) -> None:
        first, second = fixture_runtime_id("keeper-first"), fixture_runtime_id("keeper-second")
        row = fixture_member("producer", name="keeper", runtime_id=first)
        with mock.patch.object(staff, "list_keeper_id", side_effect=staff.ListKeeperUnset("the value is empty")):
            self.assertEqual(list_keeper_identity.holder(), list_keeper_identity.NoKeeperHolder())
        with mock.patch.object(staff, "list_keeper_id", return_value=row.id):
            self.assertEqual(list_keeper_identity.holder(), list_keeper_identity.KeeperHolder(staff.StaffId(first)))
            _ = staff.update_current_session(row.current_session, staff.native_id(second))
            self.assertEqual(list_keeper_identity.holder(), list_keeper_identity.KeeperHolder(staff.StaffId(second)))

    def test_a_renamed_keeper_stays_the_holder_and_another_row_is_not(self) -> None:
        _ = fixture_list_producer()
        keeper = fixture_member("producer", name="first-name", runtime_id=fixture_runtime_id("keeper"))
        other = fixture_member("showrunner", name="other", runtime_id=fixture_runtime_id("other"))
        _ = staff.rename(keeper.id, "second-name")
        with mock.patch.object(staff, "list_keeper_id", return_value=keeper.id):
            self.assertEqual(list_keeper_identity.holder(), list_keeper_identity.KeeperHolder(keeper.current_session))
        with mock.patch.object(staff, "list_keeper_id", return_value=other.id):
            self.assertEqual(list_keeper_identity.holder(), list_keeper_identity.NoKeeperHolder())

    def test_a_producer_rename_is_refused_while_the_key_names_no_producer_row(self) -> None:
        producer = fixture_member("producer", name="first-name", runtime_id=fixture_runtime_id("renamed"))
        other = fixture_member("showrunner", name="other", runtime_id=fixture_runtime_id("other"))
        unset = staff.ListKeeperUnset("the value is empty")
        with (mock.patch.object(staff, "list_keeper_id", side_effect=unset),
              self.assertRaisesRegex(staff.StaffRefused, "^No producer can be renamed: page.list.owner in config/console.conf")):
            _ = staff.rename(producer.id, "second-name")
        with (mock.patch.object(staff, "list_keeper_id", return_value=other.id),
              self.assertRaises(staff.StaffRefused) as raised):
            _ = staff.rename(producer.id, "second-name")
        self.assertEqual(str(raised.exception), f"No producer can be renamed: page.list.owner is {other.id}, "
                         + f"and no producer row has this ID. Check the row with: {staff.row_check(other.id)}")
        self.assertEqual(staff.snapshot().by_id(producer.id), producer)

    def test_an_unreadable_or_absent_record_gives_no_holder_and_the_retained_copy_is_never_read(self) -> None:
        row = fixture_member("producer", name="keeper", runtime_id=fixture_runtime_id("keeper"))
        for error in (staff.StaffUnreadable("natedev not reached"), staff.StaffAbsent("no staff record")):
            with (self.subTest(error=type(error).__name__), mock.patch.object(staff, "snapshot", side_effect=error),
                  mock.patch.object(staff, "list_keeper_id", return_value=row.id),
                  mock.patch.object(staff, "local_snapshot", wraps=staff.local_snapshot) as retained):
                self.assertEqual(list_keeper_identity.holder(), list_keeper_identity.NoKeeperHolder())
            retained.assert_not_called()
