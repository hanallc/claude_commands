#!/usr/bin/env python3
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from scripts.adhoc_review import migrate_legacy
from scripts.message import review_hold
from scripts.message.test_review_hold import write_legacy_hold
from scripts.production import staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id
from scripts.statusline import adhoc_items


class MigrateLegacyTests(StaffTestCase):
    def migrate(self, *flags: str) -> str:
        with mock.patch("sys.argv", ["migrate_legacy.py", *flags]), redirect_stdout(io.StringIO()) as output:
            migrate_legacy.main()
        return output.getvalue()

    def test_moves_current_count_and_hold_once(self) -> None:
        member = fixture_member("showrunner", name="review")
        session = staff.native_id(fixture_runtime_id("legacy-review-session"))
        _ = staff.update_current_session(member.id, session)
        count = adhoc_items.count_file(session)
        count.parent.mkdir(parents=True)
        _ = count.write_text("7", encoding="utf-8")
        key = review_hold.BatchRecipientKey(member.id)
        hold = count.parent / ".holds" / f"{session}.json"
        reports = write_legacy_hold(hold, 10.0)

        before = sorted(count.parent.rglob("*"))
        preview = self.migrate("--dry-run")
        self.assertEqual(preview.count("Would move "), 2, preview)
        self.assertEqual(sorted(count.parent.rglob("*")), before)

        result = self.migrate()
        self.assertEqual(result.count("Moved "), 2, result)
        self.assertFalse(count.exists())
        self.assertFalse(hold.exists())
        self.assertEqual(adhoc_items.row(session), "7 adhoc items")
        with review_hold.pause_lock(member.id):
            batch = review_hold.reserve_producer_batch(key, 15.0, force=True, schedule=False)
        assert isinstance(batch, review_hold.ReservedMessageBatch)
        self.assertEqual(tuple(message.text for message in batch.messages), reports)

        saved = key.state_path.read_bytes()
        self.assertEqual(self.migrate(), "")
        self.assertEqual(key.state_path.read_bytes(), saved)

    def test_keeps_newer_count_merges_batches_and_skips_unmatched_and_bad_holds(self) -> None:
        member = fixture_member("showrunner", name="review")
        session = staff.native_id(fixture_runtime_id("legacy-review-collision"))
        _ = staff.update_current_session(member.id, session)
        source = adhoc_items.count_file(session)
        target = adhoc_items.count_file(member.id)
        source.parent.mkdir(parents=True)
        _ = source.write_text("0", encoding="utf-8")
        _ = target.write_text("7", encoding="utf-8")
        os.utime(source, ns=(2, 2))
        os.utime(target, ns=(1, 1))
        saved = review_hold.BatchRecipientKey(member.id).state_path
        staff_reports = write_legacy_hold(saved, 20.0)
        old = review_hold.BatchRecipientKey(session).state_path
        legacy_reports = write_legacy_hold(old, 10.0)
        os.utime(saved, ns=(2, 2))
        os.utime(old, ns=(1, 1))
        bad = source.parent / ".holds" / f"{member.id}.json"
        bad.parent.mkdir()
        _ = bad.write_text("{invalid", encoding="utf-8")
        unmatched = source.with_name("unmatched")
        _ = unmatched.write_text("9", encoding="utf-8")

        contents = saved.read_bytes(), old.read_bytes()
        self.assertIn(f"Would merge {old} -> {saved}", self.migrate("--dry-run"))
        self.assertEqual((saved.read_bytes(), old.read_bytes()), contents)
        result = self.migrate()
        self.assertIn(f"Merged {old} -> {saved}", result)
        self.assertIn(f"Skipped {bad}:", result)
        self.assertIn(f"Skipped {unmatched}:", result)
        self.assertFalse(source.exists())
        self.assertFalse(old.exists())
        self.assertEqual(target.read_text(encoding="utf-8"), "0")
        self.assertEqual(target.stat().st_mtime_ns, 2)
        self.assertEqual(bad.read_text(encoding="utf-8"), "{invalid")
        self.assertEqual(unmatched.read_text(encoding="utf-8"), "9")
        self.assertNotIn("Merged ", self.migrate())
        with review_hold.pause_lock(member.id):
            batch = review_hold.reserve_producer_batch(
                review_hold.BatchRecipientKey(member.id), 30.0, force=True, schedule=False)
        assert isinstance(batch, review_hold.ReservedMessageBatch)
        self.assertCountEqual([message.text for message in batch.messages], (*staff_reports, *legacy_reports))

    def test_move_keeps_both_files_when_they_have_different_reservations(self) -> None:
        member = fixture_member("showrunner", name="reserved-review")
        session = staff.native_id(fixture_runtime_id("reserved-review"))
        _ = staff.update_current_session(member.id, session)
        target = review_hold.BatchRecipientKey(member.id)
        source = review_hold.BatchRecipientKey(session)
        for key in (target, source):
            _ = write_legacy_hold(key.state_path, 10.0)
            with review_hold.pause_lock(staff.StaffId(key.value)):
                batch = review_hold.reserve_producer_batch(key, 20.0, force=True, schedule=False)
            assert isinstance(batch, review_hold.ReservedMessageBatch)

        saved = target.state_path.read_bytes(), source.state_path.read_bytes()
        separate = review_hold.migrated_batch_key(member.id, session).state_path
        self.assertIn(f"Would move {source.state_path} -> {separate}", self.migrate("--dry-run"))
        self.assertEqual((target.state_path.read_bytes(), source.state_path.read_bytes()), saved)
        self.assertFalse(separate.exists())
        self.assertIn(f"Moved {source.state_path} -> {separate}", self.migrate())
        self.assertFalse(source.state_path.exists())
        self.assertEqual((target.state_path.read_bytes(), separate.read_bytes()), saved)
        self.assertEqual(self.migrate(), "")

    def test_merge_retry_keeps_identical_messages_from_both_batches(self) -> None:
        member = fixture_member("showrunner", name="retry-review")
        session = staff.native_id(fixture_runtime_id("retry-review"))
        _ = staff.update_current_session(member.id, session)
        target = review_hold.BatchRecipientKey(member.id)
        source = review_hold.BatchRecipientKey(session).state_path
        source.parent.mkdir(parents=True)
        body = "Two reports have the same text."
        state = json.dumps({"typed_at": None, "messages": [{"sender": "impl", "sent": 10, "text": body}]})
        _ = source.write_text(state, encoding="utf-8")
        _ = target.state_path.write_text(state, encoding="utf-8")
        unlink = Path.unlink

        def interrupt(path: Path, missing_ok: bool = False) -> None:
            if path == source:
                raise OSError("could not remove the source")
            unlink(path, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", new=interrupt):
            self.assertIn("could not remove the source", self.migrate())
        self.assertEqual(source.read_text(encoding="utf-8"), state)
        self.assertIn(f"Merged {source} -> {target.state_path}", self.migrate())
        self.assertFalse(source.exists())
        with review_hold.pause_lock(member.id):
            batch = review_hold.reserve_producer_batch(target, 20.0, force=True, schedule=False)
        assert isinstance(batch, review_hold.ReservedMessageBatch)
        self.assertEqual(tuple(message.text for message in batch.messages), (body, body))

    def test_moves_a_former_sessions_hold_to_the_staff_batch(self) -> None:
        member = fixture_member("showrunner", name="previous-review")
        previous = staff.native_id(fixture_runtime_id("previous-review"))
        _ = staff.update_current_session(member.id, previous)
        source = review_hold.LegacyReviewHoldKey(previous).state_path
        reports = write_legacy_hold(source, 10.0)
        _ = review_hold.remember_legacy_hold_owner(member.id, previous)
        self.assertTrue((source.parent / ".staff" / member.id / previous).is_file())
        session = staff.native_id(fixture_runtime_id("current-review"))
        _ = staff.update_current_session(previous, session)
        target = review_hold.BatchRecipientKey(member.id)

        self.assertIn(f"Would move {source} -> {target.state_path}", self.migrate("--dry-run"))
        self.assertTrue(source.exists())
        self.assertIn(f"Moved {source} -> {target.state_path}", self.migrate())
        self.assertFalse(source.exists())
        self.assertFalse(review_hold.BatchRecipientKey(previous).state_path.exists())
        with review_hold.pause_lock(member.id):
            batch = review_hold.reserve_producer_batch(target, 15.0, force=True, schedule=False)
        assert isinstance(batch, review_hold.ReservedMessageBatch)
        self.assertEqual(tuple(message.text for message in batch.messages), reports)

    def test_leaves_the_staff_hold_beside_the_batch(self) -> None:
        member = fixture_member("showrunner", name="cleared-review")
        session = staff.native_id(fixture_runtime_id("cleared-review"))
        _ = staff.update_current_session(member.id, session)
        batch, hold = review_hold.review_file_keys(member.id)
        _ = write_legacy_hold(hold.state_path, 10.0, report_for="staff hold")
        _ = write_legacy_hold(batch.state_path, 20.0, report_for="staff batch")
        saved = batch.state_path.read_bytes(), hold.state_path.read_bytes()
        skipped = f"Skipped {hold.state_path}: {batch.state_path} exists\n"

        self.assertEqual(self.migrate("--dry-run"), skipped)
        self.assertEqual(self.migrate(), skipped)
        self.assertEqual(self.migrate(), skipped)
        self.assertEqual((batch.state_path.read_bytes(), hold.state_path.read_bytes()), saved)

    def test_moves_the_unstaffed_hold_to_its_session_batch(self) -> None:
        session = fixture_runtime_id("unstaffed-review")
        key = review_hold.BatchRecipientKey(session)
        old = review_hold.LegacyReviewHoldKey(session).state_path
        reports = write_legacy_hold(old, 10.0)

        self.assertIn(f"Moved {old} -> {key.state_path}", self.migrate())
        self.assertFalse(old.exists())
        with review_hold.pause_lock(staff.StaffId(session)):
            batch = review_hold.reserve_producer_batch(key, 15.0, force=True, schedule=False)
        assert isinstance(batch, review_hold.ReservedMessageBatch)
        self.assertEqual(tuple(message.text for message in batch.messages), reports)

    def test_leaves_both_files_when_either_has_bad_review_state(self) -> None:
        for bad_file in ("batch", "hold"):
            with self.subTest(bad_file=bad_file):
                member = fixture_member("showrunner", name=f"bad-review-{bad_file}")
                batch, hold = review_hold.review_file_keys(member.id)
                _ = write_legacy_hold(batch.state_path, 10.0)
                _ = write_legacy_hold(hold.state_path, 20.0)
                bad_path = batch.state_path if bad_file == "batch" else hold.state_path
                _ = bad_path.write_text("{invalid", encoding="utf-8")
                saved = (batch.state_path.read_bytes(), hold.state_path.read_bytes())

                self.assertEqual(len(self.migrate().splitlines()), 1)
                self.assertEqual((batch.state_path.read_bytes(), hold.state_path.read_bytes()), saved)
                hold.state_path.unlink()
                batch.state_path.unlink()

    def test_leaves_both_files_of_a_bad_pair_with_an_old_session_id(self) -> None:
        for bad_file in ("batch", "hold"):
            with self.subTest(bad_file=bad_file):
                member = fixture_member("showrunner", name=f"old-review-{bad_file}")
                session = staff.native_id(fixture_runtime_id(f"old-review-{bad_file}"))
                _ = staff.update_current_session(member.id, session)
                batch, hold = review_hold.review_file_keys(session)
                _ = write_legacy_hold(batch.state_path, 10.0)
                _ = write_legacy_hold(hold.state_path, 20.0)
                bad_path = batch.state_path if bad_file == "batch" else hold.state_path
                _ = bad_path.write_text("{invalid", encoding="utf-8")
                saved = (batch.state_path.read_bytes(), hold.state_path.read_bytes())

                result = self.migrate()
                self.assertEqual(len(result.splitlines()), 1, result)
                self.assertIn("Skipped ", result)
                self.assertEqual((batch.state_path.read_bytes(), hold.state_path.read_bytes()), saved)
                self.assertFalse(review_hold.BatchRecipientKey(member.id).state_path.exists())
                hold.state_path.unlink()
                batch.state_path.unlink()

    def test_leaves_delivery_archives_at_their_original_paths(self) -> None:
        member = fixture_member("showrunner", name="archive-owner")
        session = staff.native_id(fixture_runtime_id("archived-review"))
        _ = staff.update_current_session(member.id, session)
        archive = review_hold.held_file(review_hold.BatchRecipientKey(session))
        fixed_archive = review_hold.held_file(review_hold.BatchRecipientKey(member.id))
        archive.parent.mkdir(parents=True)
        _ = archive.write_text("Earlier notice.\n", encoding="utf-8")
        _ = fixed_archive.write_text("Later notice.\n", encoding="utf-8")
        os.utime(archive, ns=(1, 1))
        os.utime(fixed_archive, ns=(2, 2))

        self.assertEqual(self.migrate("--dry-run"), "")
        self.assertEqual(self.migrate(), "")
        self.assertEqual(archive.read_text(encoding="utf-8"), "Earlier notice.\n")
        self.assertEqual(fixed_archive.read_text(encoding="utf-8"), "Later notice.\n")


if __name__ == "__main__":
    _ = unittest.main()
