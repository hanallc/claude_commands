"""Check the picture sweep when saved data changes during a sweep."""
from __future__ import annotations

import sys
import unittest

from scripts.lib.removal_bwrap_test_support import inventory
from scripts.lint import picture_sweep
from scripts.lint.test_picture_sweep_bwrap import FREE, ITEM, PictureCase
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
    first, second = sorted(pictures.iterdir())[:2]
    EVENT
    return path

removal_guard.RemovalList.publish = publish_then_change
raise SystemExit(sweep.main(["--unused-folders"]))
"""

DURING_REMOVAL = """
import os
from pathlib import Path
import signal
import sys
import time
sys.path.insert(0, sys.argv[1])
from scripts.buildlog import store
from scripts.lib import file_lock, removal_approval, removal_guard
from scripts.lint import picture_sweep, sweep
from scripts.production import list_records
from scripts.review_links import image_store, review_link

root = review_link.review_root()
first, second = sorted((root / image_store.CHANGE_FOLDER).iterdir())[:2]
remove = removal_guard.remove_cleanup

EVENT
raise SystemExit(sweep.main(["--unused-folders"]))
"""

CHECK_LOCK = """
lock = root / ".change-image-references.lock"

def check_removal(*args, **kwargs):
    remove(*args, **kwargs)
    if file_lock.probe_existing_exclusive(lock) is not file_lock.LockAvailability.HELD:
        raise AssertionError("The sweep released the picture lock before removal ended.")
    AFTER_REMOVAL

removal_guard.remove_cleanup = check_removal
"""

WITHDRAW = CHECK_LOCK.replace("AFTER_REMOVAL", "removal_approval.record_path(picture_sweep.KIND).unlink(missing_ok=True)")

BETWEEN_REMOVALS = CHECK_LOCK.replace("    AFTER_REMOVAL\n", "") + """
from contextlib import contextmanager
from scripts.production import change_review

hold = change_review.image_reference_lock

@contextmanager
def observe_release():
    with hold():
        yield
    if not first.exists() and second.exists() and file_lock.probe_existing_exclusive(lock) is file_lock.LockAvailability.AVAILABLE:
        print("The picture lock is free between removals.")

change_review.image_reference_lock = observe_release
"""

LAST_CHECK = """
scan = list_records.scan_list_records

def stop_after_search(*args, **kwargs):
    result = scan(*args, **kwargs)
    if kwargs.get("naming") == (first.name,):
        STOP
    return result

def stop_during_removal(*args, **kwargs):
    list_records.scan_list_records = stop_after_search
    try:
        remove(*args, **kwargs)
    finally:
        list_records.scan_list_records = scan

removal_guard.remove_cleanup = stop_during_removal
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class PictureChangeTests(PictureCase):
    def test_a_new_reference_and_a_changed_image_keep_the_listed_folders(self) -> None:
        last = self.picture("eeeeeeeeeeef")
        change = """review.write_text(review.read_text() + f"| C2 | {first.name} |\\n")
    (second / "image.png").write_bytes(b"replacement")"""
        printed, rows = self.sweep(AFTER_LIST.replace("EVENT", change, 1))
        self.assertCountEqual([row.path.name for row in rows], (*FREE, last.name), printed)
        self.assertFalse(last.exists(), printed)
        self.assertEqual((self.pictures / FREE[0] / "image.png").read_bytes(), b"saved picture")
        self.assertEqual((self.pictures / FREE[1] / "image.png").read_bytes(), b"replacement")
        self.assertIn("changed", printed)

    def test_a_bad_source_after_publication_keeps_every_picture(self) -> None:
        before = inventory(self.pictures)
        cut_item = """from scripts.production import list_records
    record, = list_records.scan_list_records()
    item = list_records.item_store(record.keeper).path(record.item.id)
    item.write_text(item.read_text().partition("## ")[0])"""
        for damage in (cut_item, "review.write_bytes(bytes([255]))"):
            with self.subTest(damage=damage):
                saved = self.item.read_bytes()
                printed, rows = self.sweep(AFTER_LIST.replace("EVENT", damage, 1))
                self.assertCountEqual([row.path.name for row in rows], FREE, printed)
                self.assertEqual(inventory(self.pictures), before, printed)
                self.assertEqual(printed.count("picture sweep:"), 1, printed)
                _ = self.item.write_bytes(saved)

    def test_an_unreadable_source_keeps_pictures_and_allows_build_cleanup(self) -> None:
        build = self.sandbox.host_path(self.sandbox.build)
        self.sandbox.host_path(self.sandbox.home / "worktrees/proof/unit").mkdir(parents=True)
        before = inventory(self.pictures)
        closed_errors = DURING_REMOVAL.replace("EVENT", "sys.stderr.close()")
        for source, damage, program in ((self.item, b"\xff", ""), (self.review, b"\xff", ""),
                                        (self.document, b"- **Change review:** ~nouser/review.md", ""),
                                        (self.item, b"\xff", closed_errors)):
            with self.subTest(source=source, program=program):
                saved = source.read_bytes()
                _ = source.write_bytes(damage)
                folder = output(build, "gone")
                printed, rows = self.sweep(program)
                _ = source.write_bytes(saved)
                self.assertEqual([row.path.name for row in rows], ["gone"], printed)
                self.assertFalse(folder.exists(), printed)
                self.assertEqual(inventory(self.pictures), before, printed)
                self.assertEqual(printed.count("picture sweep:"), 0 if program else 1, printed)

    def test_the_picture_lock_is_free_between_removals(self) -> None:
        printed, rows = self.sweep(DURING_REMOVAL.replace("EVENT", BETWEEN_REMOVALS))
        self.assertCountEqual([row.path.name for row in rows], FREE, printed)
        self.assertIn("The picture lock is free between removals.", printed)
        self.assertEqual(list(self.pictures.iterdir()), [], printed)

    def test_withdrawal_after_one_removal_keeps_the_next_picture(self) -> None:
        printed, rows = self.sweep(DURING_REMOVAL.replace("EVENT", WITHDRAW))
        self.assertCountEqual([row.path.name for row in rows], FREE, printed)
        remaining = [path for path in self.pictures.iterdir()]
        self.assertEqual(len(remaining), 1, printed)
        self.assertEqual((remaining[0] / "image.png").read_bytes(), b"saved picture")
        self.assertIn("waits for nate's approval", printed)

    def test_a_late_list_reference_or_read_error_keeps_the_picture(self) -> None:
        item = self.sandbox.home / self.item.relative_to(self.sandbox.host_path(self.sandbox.home))
        change = f"""
item = Path({str(item)!r})
saved = item.read_bytes()

def save_after_read(checked, *args, **kwargs):
    if checked.path == first:
        item.write_bytes(saved.replace(b"{ITEM}", first.name.encode()))
    else:
        item.write_bytes(second.name.encode() + bytes([255]))
    try:
        remove(checked, *args, **kwargs)
    finally:
        item.write_bytes(saved)

removal_guard.remove_cleanup = save_after_read
"""
        before = inventory(self.pictures)
        printed, rows = self.sweep(DURING_REMOVAL.replace("EVENT", change))
        self.assertCountEqual([row.path.name for row in rows], FREE, printed)
        self.assertEqual(inventory(self.pictures), before, printed)
        self.assertIn("a List item names", printed)
        self.assertIn(FREE[1], printed)

    def test_a_stop_during_the_last_search_keeps_the_batch(self) -> None:
        before = inventory(self.pictures)
        for stop in ("removal_approval.record_path(picture_sweep.KIND).unlink()", "os.kill(os.getpid(), signal.SIGTERM)"):
            with self.subTest(stop=stop):
                change = LAST_CHECK.replace("STOP", stop)
                printed, rows = self.sweep(DURING_REMOVAL.replace("EVENT", change))
                self.assertCountEqual([row.path.name for row in rows], FREE, printed)
                self.assertEqual(inventory(self.pictures), before, printed)
                self.sandbox.approve(picture_sweep.KIND)

    def test_an_interruption_keeps_the_first_removal_record(self) -> None:
        interrupt = """
def interrupt_second(checked, *args, **kwargs):
    if checked.path == second:
        os._exit(23)
    remove(checked, *args, **kwargs)

removal_guard.remove_cleanup = interrupt_second
"""
        printed, rows = self.sweep(DURING_REMOVAL.replace("EVENT", interrupt), expected_status=23)
        self.assertEqual([path.name for path in self.pictures.iterdir()], [FREE[1]], printed)
        self.assertIn(f"removed {picture_sweep.CAUSE} {str(rows[0].path)!r}", printed)
        self.assertEqual([row["folder"] for row in self.removals()], [str(rows[0].path)], printed)

    def test_a_failed_print_keeps_the_record_and_allows_the_next_removal(self) -> None:
        change = """
def fail_for_first(message, **kwargs):
    print(message, **kwargs)
    if repr(str(first)) in message:
        raise BrokenPipeError("output closed")

picture_sweep.print = fail_for_first
"""
        printed, rows = self.sweep(DURING_REMOVAL.replace("EVENT", change), expected_status=1)
        self.assertIn("output closed", printed)
        self.assertNotIn("kept ", printed)
        self.assertEqual(list(self.pictures.iterdir()), [], printed)
        self.assertEqual([row["folder"] for row in self.removals()], [str(row.path) for row in rows], printed)

    def test_a_partial_removal_records_the_freed_bytes_and_continues(self) -> None:
        change = """
rmdir = os.rmdir

def add_file(name, *args, **kwargs):
    if name == first.name:
        (first / "new").write_text("keep")
    rmdir(name, *args, **kwargs)

os.rmdir = add_file
"""
        size = sum(file.stat().st_blocks * 512 for file in (self.pictures / FREE[0]).iterdir())
        printed, rows = self.sweep(DURING_REMOVAL.replace("EVENT", change), expected_status=1)
        self.assertEqual((self.pictures / FREE[0] / "new").read_text(), "keep")
        self.assertFalse((self.pictures / FREE[1]).exists(), printed)
        self.assertIn("removed part of", printed)
        self.assertIn("Directory not empty", printed)
        self.assertCountEqual([(row["folder"], row["extent"], row["bytes_freed"]) for row in self.removals()],
                              [(str(rows[0].path), "partial", size), (str(rows[1].path), "whole", rows[1].size)], printed)

    def test_a_failed_log_write_allows_the_next_removal(self) -> None:
        change = """
log = store.host_file(store.host_name(), time.time())

def block_first_record(checked, *args, **kwargs):
    if checked.path == first:
        log.mkdir(parents=True)
    else:
        log.rmdir()
    remove(checked, *args, **kwargs)

removal_guard.remove_cleanup = block_first_record
"""
        printed, rows = self.sweep(DURING_REMOVAL.replace("EVENT", change), expected_status=1)
        self.assertIn("could not record removal", printed)
        self.assertEqual(list(self.pictures.iterdir()), [], printed)
        self.assertEqual([row["folder"] for row in self.removals()], [str(rows[1].path)], printed)
