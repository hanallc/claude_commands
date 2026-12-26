"""Check the shared copies and the private changes of each run."""

import io
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stderr
from dataclasses import replace
from functools import cached_property
from pathlib import Path
from threading import Barrier, Event
from typing import TextIO
from unittest.mock import patch

from scripts.lib import cancellation
from scripts.lib.file_lock import LockResult, exclusive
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
        with ExitStack() as first_run, ExitStack() as second_run:
            first = first_run.enter_context(base.acquire(self.settings, box.copy_store))
            self.assertEqual(self.settings.folder.stat().st_mode & 0o777, 0o700)
            record, = self.settings.folder.glob("base-*.lock")
            _ = (self.store.path / "note").write_text("new")

            def unexpected(store: manifest.Store, target: Path) -> None:
                self.fail(f"The second run copied {store.name} to {target}")

            second = second_run.enter_context(base.acquire(self.settings, unexpected))
            self.assertEqual(first, second)
            first_run.close()
            self.assertEqual((second[0].source / "note").read_text(), "original")
            self.assertTrue(record.is_file())
        self.assertFalse(record.with_suffix("").exists())
        self.assertFalse(record.exists())

    def test_simultaneous_release(self) -> None:
        ready = Barrier(2, timeout=15)

        def run() -> Path:
            with base.acquire(self.settings, box.copy_store) as shared:
                _ = ready.wait()
                return shared[0].source

        settings = self.settings
        with (patch.object(shutil, "rmtree", wraps=shutil.rmtree) as remove,
              ThreadPoolExecutor(max_workers=2) as pool):
            first, second = pool.submit(run), pool.submit(run)
            self.assertEqual(first.result(), second.result())
            self.assertEqual(remove.call_count, 1)
        self.assertEqual(list(settings.folder.glob("base-*")), [])

    def test_start_during_removal(self) -> None:
        removing, started, copied = Event(), Event(), Event()
        original = shutil.rmtree
        settings = self.settings

        def remove(path: Path) -> None:
            if not removing.is_set():
                removing.set()
                self.assertTrue(started.wait(15))
                self.assertFalse(copied.wait(0.5))
            original(path)

        def copy(store: manifest.Store, target: Path) -> None:
            copied.set()
            box.copy_store(store, target)

        def next_run() -> Path:
            self.assertTrue(removing.wait(15))
            with exclusive(settings.folder / "bases.lock", wait=False) as result:
                started.set()
                self.assertIs(result, LockResult.BUSY)
            with base.acquire(settings, copy) as shared:
                self.assertEqual((shared[0].source / "note").read_text(), "current")
                return shared[0].source

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(shutil, "rmtree", new=remove):
            with base.acquire(settings, box.copy_store) as first:
                _ = (self.store.path / "note").write_text("current")
                second = pool.submit(next_run)
            self.assertNotEqual(first[0].source, second.result())
        self.assertEqual(list(settings.folder.glob("base-*")), [])

    def test_failed_removal_leaves_the_partial_base(self) -> None:
        settings = self.settings
        with ExitStack() as run:
            first = run.enter_context(base.acquire(settings, box.copy_store))
            record, = settings.folder.glob("base-*.lock")
            left = record.with_suffix("")
            original = shutil.rmtree

            def remove(path: Path) -> None:
                if path == left:
                    (first[0].source / "note").unlink()
                    raise OSError("partial removal")
                original(path)

            @contextmanager
            def start_after_unlock(path: Path) -> Generator[None]:
                try:
                    with exclusive(path):
                        yield
                except OSError:
                    # Check the lock before the next run can block on the damaged base.
                    with exclusive(record, wait=False) as result:
                        self.assertIs(result, LockResult.ACQUIRED)
                    with redirect_stderr(io.StringIO()) as errors, base.acquire(settings, box.copy_store) as fresh:
                        self.assertNotEqual(first, fresh)
                        self.assertEqual((fresh[0].source / "note").read_text(), "original")
                    self.assertIn(str(left), errors.getvalue())
                    raise

            with (patch.object(shutil, "rmtree", new=remove), patch.object(base, "exclusive", new=start_after_unlock),
                  self.assertRaisesRegex(OSError, "partial removal")):
                run.close()
        self.assertEqual((first[0].source / "remove").read_text(), "keep")
        self.assertFalse((first[0].source / "note").exists())

    def test_sweep_holds_both_locks_until_the_base_goes(self) -> None:
        folder = self.settings.folder
        path = folder / ("base-" + "a" * 32)
        path.mkdir(parents=True)
        record = path.with_suffix(".lock")
        record.touch()
        lock = folder / "bases.lock"
        lock.touch()
        with base.lock_free_base(path, 0):
            for file in (lock, record):
                with exclusive(file, wait=False) as result:
                    self.assertIs(result, LockResult.BUSY)
            base.remove_locked(path)
        with exclusive(lock, wait=False) as result:
            self.assertIs(result, LockResult.ACQUIRED)
        self.assertEqual(list(folder.iterdir()), [lock])

    def test_killed_holder(self) -> None:
        child = """
import os, signal, sys
from pathlib import Path
from scripts.list_copy import base, box, manifest
store = manifest.Store("example", Path(sys.argv[1]))
with base.acquire(manifest.BaseSettings(Path(sys.argv[2]), 1, (store,)), box.copy_store):
    os.kill(os.getpid(), signal.SIGKILL)
"""
        folder = self.settings.folder
        result = subprocess.run([sys.executable, "-c", child, self.store.path, folder], timeout=30, check=False)
        self.assertEqual(result.returncode, -signal.SIGKILL)
        record, = folder.glob("base-*.lock")
        left = record.with_suffix("")
        _ = (self.store.path / "note").write_text("current")
        for case in ("free lock", "missing lock"):
            with self.subTest(case=case), redirect_stderr(io.StringIO()) as errors:
                if case == "missing lock":
                    record.unlink()
                with base.acquire(self.settings, box.copy_store) as fresh:
                    self.assertEqual((fresh[0].source / "note").read_text(), "current")
                self.assertIn(f"{left} (12 bytes)", errors.getvalue())
                self.assertEqual((left / self.store.path.relative_to("/") / "note").read_text(), "original")
                self.assertEqual(record.exists(), case == "free lock")

    @unittest.skipUnless(shutil.which("bwrap"), "this machine has no bwrap")
    def test_stopped_run_removes_its_copy_and_its_base(self) -> None:
        child = """
import sys
from functools import partial
from pathlib import Path
from unittest.mock import patch
from scripts.list_copy import box, list_copy, manifest
store = manifest.Store("example", Path(sys.argv[1]))
settings = manifest.CopySettings("", 5, (store,), base=manifest.BaseSettings(Path(sys.argv[2]), 60, (store,)))
with (patch.object(manifest, "read", return_value=settings),
      patch.object(list_copy, "fresh_copy", new=partial(box.fresh_copy, with_library=False))):
    raise SystemExit(list_copy.main(["run", "--parent", sys.argv[3], "--", "/bin/sh", "-c", "echo ready; exec sleep 60"]))
"""
        copies = self.root / "copies"
        copies.mkdir()
        for number in (signal.SIGTERM, signal.SIGINT):
            for held in (False, True):
                with self.subTest(signal=number.name, held=held), ExitStack() as other:
                    if held:
                        _ = other.enter_context(base.acquire(self.settings, box.copy_store))
                    with subprocess.Popen([sys.executable, "-c", child, self.store.path, self.settings.folder, copies],
                                          stdout=subprocess.PIPE, text=True) as process:
                        assert process.stdout is not None
                        self.assertEqual(process.stdout.readline(), "ready\n")
                        process.send_signal(number)
                        self.assertEqual(process.wait(timeout=90), 128 + number)
                    self.assertEqual(list(copies.iterdir()), [])
                    # A base and its lock file stay only for the other run.
                    self.assertEqual(len(list(self.settings.folder.glob("base-*"))), 2 if held else 0)

    def test_stop_during_the_removal_waits_for_its_end(self) -> None:
        settings = manifest.CopySettings("", 5, (), base=self.settings)

        release = base.Base.release

        def stop(entry: base.Base, handle: TextIO) -> None:
            signal.raise_signal(signal.SIGTERM)
            release(entry, handle)

        with (patch.object(base.Base, "release", new=stop),
              self.assertRaises(SystemExit) as stopped, cancellation.exit_on_signal(),
              box.fresh_copy(settings, with_library=False) as copy):
            pass
        self.assertFalse(copy.folder.exists())
        self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(list(self.settings.folder.glob("base-*")), [])

    def test_replacement(self) -> None:
        for case in ("old", "future", "other stores", "other path", "new base"):
            with self.subTest(case=case):
                settings = replace(self.settings, folder=self.root / case)
                other = settings.folder / "unrelated"
                other.mkdir(parents=True)
                _ = (other / "note").write_text("keep")
                with patch("time.time", return_value=100.0), base.acquire(settings, box.copy_store) as first:
                    if case == "other stores":
                        settings = replace(settings, stores=(replace(self.store, leave_out=("remove",)),))
                    elif case == "other path":
                        source = self.root / "another"
                        source.mkdir()
                        settings = replace(settings, stores=(replace(self.store, path=source),))
                    _ = (settings.stores[0].path / "note").write_text(case)
                    now = {"old": 161.0, "future": 99.0}.get(case, 101.0)
                    with (patch("time.time", return_value=now),
                          base.acquire(settings, box.copy_store, new_base=case == "new base") as fresh):
                        self.assertNotEqual(first[0].source, fresh[0].source)
                        self.assertEqual((fresh[0].source / "note").read_text(), case)
                        with base.acquire(settings, box.copy_store) as newest:
                            self.assertEqual(newest, fresh)
                    self.assertTrue(first[0].source.is_dir())
                    self.assertFalse(fresh[0].source.exists())
                self.assertFalse(first[0].source.exists())
                self.assertEqual((other / "note").read_text(), "keep")

    def test_interrupted_copy(self) -> None:
        def interrupted(store: manifest.Store, target: Path) -> None:
            box.copy_store(store, target)
            raise InterruptedError

        with self.assertRaises(InterruptedError), base.acquire(self.settings, interrupted):
            self.fail("The interrupted copy reached the run")
        self.assertEqual(list(self.settings.folder.glob("base-*")), [])

    def test_unreadable_record(self) -> None:
        with base.acquire(self.settings, box.copy_store) as first:
            record, = self.settings.folder.glob("base-*.lock")
            _ = record.write_text("[")
            with redirect_stderr(io.StringIO()) as errors, base.acquire(self.settings, box.copy_store) as fresh:
                self.assertNotEqual(first[0].source, fresh[0].source)
            self.assertIn(str(record), errors.getvalue())
            self.assertEqual(record.read_text(), "[")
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
            with (patch.object(box, "copy_store", side_effect=AssertionError("The second run copied the shared store")),
                  box.fresh_copy(settings, with_library=False) as second):
                self.assertFalse(second.path(self.store.path).exists())
                self.assertEqual(second.layers[0].shared, layer.shared)
                read = second.run(["/bin/sh", "-ec", 'cd "$1"; cat note remove; test ! -e added', "read", path], timeout=60)
                self.assertEqual(read.returncode, 0, read.stderr)
                self.assertEqual(read.stdout, "originalkeep")
            self.assertFalse(second.folder.exists())
        self.assertFalse(first.folder.exists())
