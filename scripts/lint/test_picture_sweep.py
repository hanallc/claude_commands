"""Check the picture sweep when saved data changes during a sweep."""
from __future__ import annotations

import sys
import unittest

from scripts.lib.removal_bwrap_test_support import inventory
from scripts.lint.test_picture_sweep_bwrap import FREE, PictureCase
from scripts.lint.test_sweep_finished import output

# Run the real sweep. Change the saved data only after it publishes the removal list.
AFTER_LIST = """
import sys
sys.path.insert(0, sys.argv[1])
from scripts.lib import removal_guard
from scripts.lint import sweep
from scripts.production import change_review
from scripts.review_links import image_store, review_link

root = review_link.review_root()
pictures = root / image_store.CHANGE_FOLDER
publish = removal_guard.RemovalList.publish

def publish_then_change(plan):
    path = publish(plan)
    removal_guard.RemovalList.publish = publish
    review, = change_review.lists_directory().glob("*.md")
    first, second = sorted(pictures.iterdir())
    EVENT
    return path

removal_guard.RemovalList.publish = publish_then_change
raise SystemExit(sweep.main(["--unused-folders"]))
"""

WITHDRAW = """
import sys
sys.path.insert(0, sys.argv[1])
from scripts.lib import file_lock, removal_approval, removal_guard
from scripts.lint import picture_sweep, sweep
from scripts.review_links import review_link

remove = removal_guard.remove_cleanup

def remove_then_stop(*args, **kwargs):
    remove(*args, **kwargs)
    lock = review_link.review_root() / ".change-image-references.lock"
    if file_lock.probe_existing_exclusive(lock) is not file_lock.LockAvailability.HELD:
        raise AssertionError("The sweep released the picture lock before removal ended.")
    removal_approval.record_path(picture_sweep.KIND).unlink(missing_ok=True)

removal_guard.remove_cleanup = remove_then_stop
raise SystemExit(sweep.main(["--unused-folders"]))
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class PictureChangeTests(PictureCase):
    def test_a_new_reference_and_a_changed_image_keep_the_listed_folders(self) -> None:
        change = """review.write_text(review.read_text() + f"| C2 | {first.name} |\\n")
    (second / "image.png").write_bytes(b"replacement")"""
        printed, rows = self.sweep(AFTER_LIST.replace("EVENT", change, 1))
        self.assertCountEqual([row.path.name for row in rows], FREE, printed)
        self.assertEqual((self.pictures / FREE[0] / "image.png").read_bytes(), b"saved picture")
        self.assertEqual((self.pictures / FREE[1] / "image.png").read_bytes(), b"replacement")
        self.assertIn("changed", printed)

    def test_a_bad_review_after_publication_keeps_every_picture(self) -> None:
        before = inventory(self.pictures)
        printed, rows = self.sweep(AFTER_LIST.replace("EVENT", 'review.write_bytes(bytes([255]))', 1))
        self.assertCountEqual([row.path.name for row in rows], FREE, printed)
        self.assertEqual(inventory(self.pictures), before, printed)
        self.assertEqual(printed.count("picture sweep:"), 1, printed)

    def test_an_unreadable_source_keeps_pictures_and_allows_build_cleanup(self) -> None:
        build = self.sandbox.host_path(self.sandbox.build)
        self.sandbox.host_path(self.sandbox.home / "worktrees/proof/unit").mkdir(parents=True)
        before = inventory(self.pictures)
        for source in (self.item, self.review):
            with self.subTest(source=source):
                saved = source.read_bytes()
                _ = source.write_bytes(b"\xff")
                folder = output(build, "gone")
                printed, rows = self.sweep()
                _ = source.write_bytes(saved)
                self.assertEqual([row.path.name for row in rows], ["gone"], printed)
                self.assertFalse(folder.exists(), printed)
                self.assertEqual(inventory(self.pictures), before, printed)
                self.assertEqual(printed.count("picture sweep:"), 1, printed)

    def test_withdrawal_after_one_removal_keeps_the_next_picture(self) -> None:
        printed, rows = self.sweep(WITHDRAW)
        self.assertCountEqual([row.path.name for row in rows], FREE, printed)
        remaining = [path for path in self.pictures.iterdir()]
        self.assertEqual(len(remaining), 1, printed)
        self.assertEqual((remaining[0] / "image.png").read_bytes(), b"saved picture")
        self.assertIn("waits for nate's approval", printed)
