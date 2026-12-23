#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Tests for pass_end.py: the pass-end removal list."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from collections.abc import Collection
from contextlib import AbstractContextManager, redirect_stdout
from pathlib import Path
from typing import cast
from unittest import mock

from scripts.copies import copies
from scripts.lib import build_copies, pass_end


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

    def test_no_list_is_written_when_nothing_is_idle(self) -> None:
        home, run, _ = self.folders()
        self.assertEqual(self.listed(run), [])
        self.assertFalse((home / ".local/state/removal-lists").exists())


if __name__ == "__main__":
    _ = unittest.main()
