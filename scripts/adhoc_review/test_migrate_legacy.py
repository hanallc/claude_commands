#!/usr/bin/env python3
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import io
import os
import unittest
from contextlib import redirect_stdout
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

    def test_keeps_newer_files_and_skips_unmatched_and_bad_holds(self) -> None:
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
        _ = write_legacy_hold(saved, 20.0)
        old = review_hold.BatchRecipientKey(session).state_path
        _ = write_legacy_hold(old, 10.0)
        os.utime(saved, ns=(2, 2))
        os.utime(old, ns=(1, 1))
        bad = source.parent / ".holds" / f"{session}.json"
        bad.parent.mkdir()
        _ = bad.write_text("{invalid", encoding="utf-8")
        unmatched = source.with_name("unmatched")
        _ = unmatched.write_text("9", encoding="utf-8")

        contents = saved.read_bytes()
        result = self.migrate()
        self.assertIn(f"Skipped {old}: kept {saved}", result)
        self.assertIn(f"Skipped {bad}:", result)
        self.assertIn(f"Skipped {unmatched}:", result)
        self.assertFalse(source.exists())
        self.assertFalse(old.exists())
        self.assertEqual(target.read_text(encoding="utf-8"), "0")
        self.assertEqual(target.stat().st_mtime_ns, 2)
        self.assertEqual(saved.read_bytes(), contents)
        self.assertEqual(bad.read_text(encoding="utf-8"), "{invalid")
        self.assertEqual(unmatched.read_text(encoding="utf-8"), "9")


if __name__ == "__main__":
    _ = unittest.main()
