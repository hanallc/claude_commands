#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Tests for pass_end.py: the pass-end removal list."""
from __future__ import annotations

import io
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Collection
from contextlib import AbstractContextManager, redirect_stdout
from pathlib import Path
from typing import cast
from unittest import mock

from scripts.copies import copies
from scripts.lib import build_copies, pass_end
from scripts.lib.file_lock import LockAvailability, probe_existing_exclusive
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.list_copy import box, manifest


class PassEndListTests(unittest.TestCase):
    """The pass-end list names idle copies and finished scratch, and removes nothing."""

    def folders(self) -> tuple[Path, Path, Path]:
        """Return the home, the run folder and the unit's copy folder, with the home and copy scan patched."""
        from scripts.direct import workers

        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        units = home / "build" / "claude" / "unit"
        _ = self.enterContext(mock.patch.object(Path, "home", return_value=home))
        _ = self.enterContext(mock.patch.object(copies, "unit_copy_folders", return_value=[units]))
        _ = self.enterContext(mock.patch.object(workers, "protected_working_directories", return_value=()))
        return home, home / "run", units

    def listed(self, run: Path, directories: tuple[Path, ...] = (), busy: Collection[Path] = ()) -> list[dict[str, object]]:
        from scripts.lib import checkout_safety

        def claim(path: Path) -> AbstractContextManager[None]:
            if path in busy:
                raise build_copies.BuildFolderInUse(f"{path}: the lease owner is live")
            return mock.MagicMock()

        scan = checkout_safety.ProcessDirectoriesRead(tuple(checkout_safety.ProcessDirectory(42, path) for path in directories))
        with (mock.patch.object(checkout_safety, "process_directories", return_value=scan),
              mock.patch.object(build_copies, "claim_unused_build_folder", side_effect=claim),
              redirect_stdout(io.StringIO())):
            published = pass_end.list_pass_end_folders("unit", run)
        if published is None:
            return []
        return [cast(dict[str, object], json.loads(line)) for line in published.read_text().splitlines()]

    def test_idle_copies_and_finished_scratch_are_listed_and_nothing_is_removed(self) -> None:
        _, run, units = self.folders()
        idle, busy = units / "1", units / "2"
        checkout = run / "phases" / "p1" / "review"
        for folder in (idle, busy, checkout / ".git"):
            folder.mkdir(parents=True)
        rows = self.listed(run, busy=(busy,))
        self.assertEqual({(row["path"], row["tool"]) for row in rows},
                         {(str(idle), "pass_end"), (str(checkout), "pass_end")})
        self.assertTrue(all(row["fingerprint"] == "" for row in rows))
        self.assertTrue(idle.is_dir() and busy.is_dir() and checkout.is_dir())

    def test_a_scratch_folder_with_a_live_process_stays_off_the_list(self) -> None:
        _, run, _ = self.folders()
        checkout = run / "review"
        (checkout / ".git").mkdir(parents=True)
        self.assertEqual(self.listed(run, directories=(checkout.resolve() / "src",)), [])

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "requires Linux and Bubblewrap")
    def test_a_sealed_checkout_stays_off_the_list_until_the_box_exits(self) -> None:
        from scripts.lint import tmp_sweep

        _, run, _ = self.folders()
        home = run / "copy/root/home"
        active = home / "repo"
        idle = run / "idle"
        for checkout in (active, idle):
            (checkout / ".git").mkdir(parents=True)

        def listed_paths() -> set[str]:
            with redirect_stdout(io.StringIO()):
                report = pass_end.list_pass_end_folders("unit", run)
            self.assertIsNotNone(report)
            assert report is not None
            return {cast(dict[str, str], json.loads(line))["path"] for line in report.read_text().splitlines()}

        def removal_uses() -> set[tuple[str, str]]:
            uses = tmp_sweep.removal_process_paths(str(run))
            self.assertEqual(tmp_sweep.process_scan_failure(uses), "")
            assert isinstance(uses, tmp_sweep.ProcessUsesKnown)
            return {(path, how) for path, _, how in uses.paths}

        command = ["bwrap", "--ro-bind", "/", "/", "--ro-bind", str(home), "/tmp",
                   "--chdir", "/tmp/repo", "--", "/bin/sh", "-c", "pwd; read -r done"]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as box:
            assert box.stdout is not None
            self.assertTrue(select.select([box.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
            self.assertEqual(box.stdout.readline(), "/tmp/repo\n")
            during = listed_paths()
            mounted = removal_uses()
            _ = box.communicate("done\n", timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(box.returncode, 0)
        self.assertEqual(during, {str(idle)})
        self.assertEqual(listed_paths(), {str(active), str(idle)})
        self.assertIn((str(home), "has it mounted in a sealed program"), mounted)
        self.assertEqual(removal_uses(), set())

    def test_a_list_copy_stays_off_the_list_while_its_run_holds_the_lock_with_no_process_in_it(self) -> None:
        home, run, _ = self.folders()
        code, repository, shared = home / "code", home / "stores/repository", home / "stores/shared"
        for folder in (code / box.DOCUMENTS, repository / ".git", shared, run / "tmp", run / "idle/.git"):
            folder.mkdir(parents=True)
        stores = manifest.Store("repository", repository), manifest.Store("shared", shared)
        settings = manifest.CopySettings("", 5, stores, base=manifest.BaseSettings(home / "bases", 1, stores[1:]))
        with (mock.patch.dict(os.environ, TMPDIR=str(run / "tmp")),
              box.fresh_copy(settings, code=code, with_library=False) as copy):
            lock, = (home / "bases").glob("base-*.lock")
            self.assertIs(probe_existing_exclusive(lock), LockAvailability.HELD)
            self.assertTrue((copy.path(repository) / ".git").is_dir())
            self.assertEqual([row["path"] for row in self.listed(run)], [str(run / "idle")])

    def test_only_the_folder_name_that_the_list_copy_tool_makes_is_left_out(self) -> None:
        _, run, _ = self.folders()
        other = run / "tmp/list-copy-notes"
        for folder in (run / "tmp/list-copy-ab_12cde/root/repository/.git", other / ".git"):
            folder.mkdir(parents=True)
        self.assertEqual([row["path"] for row in self.listed(run)], [str(other)])

    def test_no_list_is_written_when_nothing_is_idle(self) -> None:
        home, run, _ = self.folders()
        self.assertEqual(self.listed(run), [])
        self.assertFalse((home / ".local/state/removal-lists").exists())


if __name__ == "__main__":
    _ = unittest.main()
