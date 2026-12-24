"""Check use stamps for Verify's assigned Cargo targets."""

from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.direct import verify_target
from scripts.lib import build_folders


class VerifyTargetTests(unittest.TestCase):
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

    def test_assigned_output_without_a_stamp_stays_unstamped(self) -> None:
        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        root = folder / "build"
        checkout = folder / "checkout"
        checkout.mkdir()
        output = root / "repo/unit/worktree"
        output.mkdir(parents=True)
        output.with_name(output.name + ".lock").touch()

        with patch.dict(os.environ, {"HOME": str(folder), "CARGO_TARGET_DIR": str(output)}, clear=True):
            self.assertEqual(verify_target.cargo_folders(checkout, root, None, os.getpid()), (output, output))

        self.assertFalse((output / build_folders.COPY_USE_STAMP).exists())
