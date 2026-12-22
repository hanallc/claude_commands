"""Check the shared copies and the private changes of each run."""

import shutil
import tempfile
import unittest
from dataclasses import replace
from functools import cached_property
from pathlib import Path
from unittest.mock import patch

from scripts.list_copy import base, box, list_copy, manifest, proof


class BaseTests(unittest.TestCase):
    @cached_property
    def root(self) -> Path:
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    @cached_property
    def store(self) -> manifest.Store:
        source = self.root / "source"
        source.mkdir()
        _ = (source / "note").write_text("original")
        _ = (source / "remove").write_text("keep")
        return manifest.Store("example", source)

    @cached_property
    def settings(self) -> manifest.BaseSettings:
        return manifest.BaseSettings(self.root / "bases", 1, (self.store,))

    def test_reuse(self) -> None:
        self.settings.folder.mkdir()
        self.settings.folder.chmod(0o755)
        with base.acquire(self.settings, box.copy_store) as first:
            self.assertEqual(self.settings.folder.stat().st_mode & 0o777, 0o700)
        _ = (self.store.path / "note").write_text("new")
        with base.acquire(self.settings, box.copy_store) as second:
            self.assertEqual(first, second)
            self.assertEqual((second[0].source / "note").read_text(), "original")

    def test_replacement(self) -> None:
        for case in ("old", "other stores", "other path", "incomplete"):
            with self.subTest(case=case):
                settings = replace(self.settings, folder=self.root / case)
                other = settings.folder / "unrelated"
                other.mkdir(parents=True)
                _ = (other / "note").write_text("keep")
                with patch("time.time", return_value=100.0):
                    if case == "incomplete":
                        def interrupted(store: manifest.Store, target: Path) -> None:
                            box.copy_store(store, target)
                            raise InterruptedError

                        with self.assertRaises(InterruptedError), base.acquire(settings, interrupted):
                            self.fail("The interrupted copy reached the run")
                    else:
                        with base.acquire(settings, box.copy_store):
                            pass
                old, = (path for path in settings.folder.glob("base-*") if path.is_dir())
                if case == "other stores":
                    settings = replace(settings, stores=(replace(self.store, leave_out=("remove",)),))
                elif case == "other path":
                    source = self.root / "another"
                    source.mkdir()
                    settings = replace(settings, stores=(replace(self.store, path=source),))
                _ = (settings.stores[0].path / "note").write_text(case)
                with (patch("time.time", return_value=161.0 if case == "old" else 101.0),
                      base.acquire(settings, box.copy_store) as fresh):
                    self.assertFalse(old.exists())
                    self.assertEqual((fresh[0].source / "note").read_text(), case)
                    self.assertEqual((other / "note").read_text(), "keep")

    def test_busy_base(self) -> None:
        with base.acquire(self.settings, box.copy_store) as first:
            _ = (self.store.path / "note").write_text("current")
            with base.acquire(self.settings, box.copy_store, new_base=True) as second:
                self.assertEqual((first[0].source / "note").read_text(), "original")
                self.assertEqual((second[0].source / "note").read_text(), "current")
            with base.acquire(self.settings, box.copy_store) as third:
                self.assertEqual(third, second)
                self.assertTrue(first[0].source.is_dir())
        with base.acquire(self.settings, box.copy_store) as last:
            self.assertEqual(last, second)
            self.assertFalse(first[0].source.exists())

    def test_unreadable_record(self) -> None:
        with base.acquire(self.settings, box.copy_store) as first:
            record = self.settings.folder / "bases.json"
        _ = record.write_text("[")
        with self.assertRaises(ValueError), base.acquire(self.settings, box.copy_store, new_base=True):
            self.fail("The run ignored a damaged record")
        self.assertEqual((first[0].source / "note").read_text(), "original")

    @unittest.skipUnless(shutil.which("bwrap"), "this machine has no bwrap")
    def test_private_layer(self) -> None:
        settings = manifest.CopySettings("", 5, (self.store,), base=self.settings)
        with box.fresh_copy(settings, with_library=False) as first:
            path = str(self.store.path)
            write = first.run(["/bin/sh", "-ec", 'cd "$1"; echo new > added; echo changed > note; rm remove',
                               "write", path], timeout=60)
            self.assertEqual(write.returncode, 0, write.stderr)
            read = first.run(["/bin/sh", "-ec", 'cd "$1"; cat added note; test ! -e remove', "read", path], timeout=60)
            self.assertEqual(read.returncode, 0, read.stderr)
            self.assertEqual(read.stdout, "new\nchanged\n")
            mounts = first.run(["cat", "/proc/self/mountinfo"], timeout=60)
            self.assertEqual(mounts.returncode, 0, mounts.stderr)
            with patch.object(Path, "read_text", return_value=mounts.stdout):
                writable = proof.writable_mounts()
            self.assertTrue(list_copy.mount_checks(first, writable)[0]["passed"], writable)
            layer, = first.layers
            self.assertIn(f"{layer.upper} at {path} (overlay)", writable)
            self.assertEqual((layer.shared.source / "note").read_text(), "original")
            self.assertFalse((layer.shared.source / "added").exists())
            self.assertEqual((layer.shared.source / "remove").read_text(), "keep")
            self.assertEqual((layer.work / "work").stat().st_mode & 0o777, 0)
        self.assertFalse(first.folder.exists())
        with (patch.object(box, "copy_store", side_effect=AssertionError("The second run copied the shared store")),
              box.fresh_copy(settings, with_library=False) as second):
            self.assertFalse(second.path(self.store.path).exists())
            self.assertEqual(second.layers[0].shared, layer.shared)
            read = second.run(["/bin/sh", "-ec", 'cd "$1"; cat note remove; test ! -e added', "read", path], timeout=60)
            self.assertEqual(read.returncode, 0, read.stderr)
            self.assertEqual(read.stdout, "originalkeep")
        self.assertFalse(second.folder.exists())
