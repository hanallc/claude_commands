"""Check use stamps for Verify's assigned Cargo targets."""

from __future__ import annotations

from contextlib import redirect_stderr
import fcntl
from io import StringIO
from itertools import count
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from scripts.direct import verify_target
from scripts.lib import build_folder_lock, build_folders, copy_record


class VerifyTargetTests(unittest.TestCase):
    def test_only_a_proved_clone_in_the_build_root_holds_its_output(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        _ = self.enterContext(patch.object(copy_record, "build_root", return_value=root))
        # Each record names a folder. A good record names its own folder.
        records = {"clone-good": "clone-good", "clone-moved": "clone-old", "linked": "clone-own-link",
                   "slot": "slot", "old-claude/unit/clone-saved": "old-claude/unit/clone-saved"}
        for name, named in records.items():
            (root / name).mkdir(parents=True)
            _ = (root / name / copy_record.RECORD).write_text(json.dumps(
                {"task": "gate:proof", "test_hana_clone": True, "clone_path": str(root / named)}))
        (root / "clone-plain").mkdir()
        (root / "clone-link").symlink_to(root / "clone-good")
        (root / "clone-own-link").symlink_to(root / "linked")
        for name, expected in (("clone-good", root), ("clone-plain", None), ("clone-moved", None),
                               ("clone-link", None), ("clone-own-link", None), ("slot", None),
                               ("old-claude/unit/clone-saved", None)):
            with self.subTest(name=name):
                self.assertEqual(verify_target.placement_root(root / name / "target", root, None), expected)

    def test_assigned_output_refreshes_its_use_stamp(self) -> None:
        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        root = folder / "build"
        checkout = folder / "checkout"
        checkout.mkdir()
        for name in ("repo/unit/worktree", "repo/main", "repo/unit/1"):
            with self.subTest(name=name):
                output = root / name
                output.mkdir(parents=True)
                output.with_name(output.name + ".lock").touch()
                stamp = output / build_folders.COPY_USE_STAMP
                assignment = f"{checkout}\n"
                _ = stamp.write_text(assignment)
                os.utime(stamp, (1, 1))

                with patch.dict(os.environ, {"HOME": str(folder), "CARGO_TARGET_DIR": str(output)}, clear=True):
                    self.assertEqual(verify_target.cargo_folders(checkout, root, None, os.getpid()), (output, output))

                if name == "repo/unit/1":
                    self.assertEqual(stamp.stat().st_mtime, 1)
                else:
                    self.assertGreater(stamp.stat().st_mtime, 1)
                self.assertEqual(stamp.read_text(), assignment)

    def test_an_allocated_output_has_the_form_that_the_guard_accepts(self) -> None:
        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        root = folder / "build"
        checkout = folder / "checkout"
        for path in (root, checkout):
            path.mkdir()
        with (patch.dict(os.environ, {"HOME": str(folder)}, clear=True),
              patch.object(build_folders, "build_root", return_value=root)):
            output = verify_target.allocate_output(checkout, root, os.getpid())
        parts = output.relative_to(root).parts
        self.assertEqual(parts[0], build_folder_lock.VERIFY_REPO)
        self.assertTrue(build_folder_lock.names_verify_output(parts), parts)

    def test_assigned_output_without_a_stamp_gets_an_empty_one(self) -> None:
        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        root = folder / "build"
        checkout = folder / "checkout"
        checkout.mkdir()
        for name, has_lock in (("repo/unit/worktree", True), ("repo/unit/unlocked", False), ("repo/main", False)):
            with self.subTest(name=name):
                output = root / name
                output.mkdir(parents=True)
                lock = output.with_name(output.name + ".lock")
                if has_lock:
                    lock.touch()
                before = time.time()

                with patch.dict(os.environ, {"HOME": str(folder), "CARGO_TARGET_DIR": str(output)}, clear=True):
                    self.assertEqual(verify_target.cargo_folders(checkout, root, None, os.getpid()), (output, output))

                stamp = output / build_folders.COPY_USE_STAMP
                self.assertEqual(stamp.read_bytes(), b"")
                # A file time can be one clock tick behind the clock of the test.
                self.assertGreater(stamp.stat().st_mtime, before - 1)
                self.assertTrue(lock.is_file())

    def test_output_in_a_source_checkout_gets_no_lock_and_no_use(self) -> None:
        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        root = folder / "build"
        for name, checkout in (("copies-source-7/source/target", root / "copies-source-7/source"),
                               ("repo/merges/search", root / "repo/merges/search")):
            for marked in (False, True):
                with self.subTest(name=name, marked=marked):
                    output = root / name
                    output.mkdir(parents=True, exist_ok=True)
                    (checkout / ".git").mkdir(exist_ok=True)
                    stamp = output / build_folders.COPY_USE_STAMP
                    if marked:
                        stamp.touch()
                        os.utime(stamp, (1, 1))

                    with patch.dict(os.environ, {"HOME": str(folder), "CARGO_TARGET_DIR": str(output)}, clear=True):
                        self.assertEqual(verify_target.cargo_folders(checkout, root, None, os.getpid()), (output, output))

                    self.assertFalse(output.with_name(output.name + ".lock").exists())
                    self.assertEqual([stamp.stat().st_mtime] if stamp.exists() else [], [1] if marked else [])

    def test_assigned_output_waits_until_its_lock_is_free(self) -> None:
        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        root = folder / "build"
        checkout = folder / "checkout"
        checkout.mkdir()
        # A holder that made the lock file, such as a worktree move, removes it before it releases the lock.
        for name, removes_lock in (("held", False), ("moved", True)):
            with self.subTest(name=name):
                output = root / "repo/unit" / name
                output.mkdir(parents=True)
                lock = output.with_name(output.name + ".lock")
                environment = {"HOME": str(folder), "CARGO_TARGET_DIR": str(output)}
                with lock.open("w") as holder:
                    fcntl.flock(holder, fcntl.LOCK_EX)
                    waits = count(1)

                    def release(_seconds: float) -> None:
                        if next(waits) == 3:
                            if removes_lock:
                                lock.unlink()
                            fcntl.flock(holder, fcntl.LOCK_UN)

                    # Each look at the clock is 1000 seconds later, so a wait with a time limit ends too early.
                    with (patch.dict(os.environ, environment, clear=True), redirect_stderr(StringIO()) as printed,
                          patch.object(time, "monotonic", side_effect=count(step=1000)),
                          patch.object(time, "sleep", side_effect=release)):
                        self.assertEqual(verify_target.cargo_folders(checkout, root, None, os.getpid()), (output, output))

                self.assertEqual(next(waits), 4)
                self.assertEqual(printed.getvalue(), f"verify.sh: waiting for the lock of the build folder {output}\n")
                self.assertEqual((output / build_folders.COPY_USE_STAMP).read_bytes(), b"")
                self.assertTrue(lock.is_file())
