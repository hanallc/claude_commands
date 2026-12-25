"""Test the selection of journal files and the read of all files after a failure."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
from typing import override
import unittest
from unittest import mock

from scripts.lib import journal_files

HOUR = 3600


class JournalFileTests(unittest.TestCase):
    persistent: Path = Path()
    volatile: Path = Path()
    reads: list[list[str]] = []

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        roots = root / "var", root / "run"
        self.persistent, self.volatile = (folder / "fixture-machine" for folder in roots)
        self.persistent.mkdir(parents=True)
        self.volatile.mkdir(parents=True)
        machine = root / "machine-id"
        _ = machine.write_text("fixture-machine\n")
        _ = self.enterContext(mock.patch.object(journal_files, "MACHINE_ID", machine))
        _ = self.enterContext(mock.patch.object(journal_files, "JOURNAL_ROOTS", roots))
        self.reads = []

    def add(self, *paths: Path) -> list[str]:
        for path in paths:
            path.touch()
        return [f"--file={path}" for path in paths]

    def names(self, owner: str = "*", *, since: float) -> set[str]:
        return {file.path.name for file in journal_files.readable_files(owner, since=since)}

    def test_a_new_archived_file_counts_in_both_roots(self) -> None:
        _ = self.add(self.persistent / "system@1.journal", self.persistent / "system@2.journal~",
                     self.volatile / "system@3.journal", self.persistent / "notes.txt",
                     self.persistent.parent / "system@4.journal")
        self.assertEqual(self.names(since=time.time()), {"system@1.journal", "system@2.journal~", "system@3.journal"})

    def test_the_change_time_and_not_the_modification_time_selects_an_archived_file(self) -> None:
        archived = self.persistent / "system@1.journal"
        _ = self.add(archived)
        os.utime(archived, (1, 1))
        self.assertEqual(self.names(since=time.time()), {archived.name})

    def test_an_old_archived_file_is_left_out_but_an_open_file_is_not(self) -> None:
        # A test cannot set the change time of a file, so the read starts after it.
        _ = self.add(self.persistent / "system@1.journal", self.persistent / "system@2.journal~",
                     self.persistent / "system.journal", self.volatile / "user-1000.journal")
        self.assertEqual(self.names(since=time.time() + HOUR), {"system.journal", "user-1000.journal"})

    def test_an_owner_selects_only_its_files(self) -> None:
        _ = self.add(self.persistent / "user-1000.journal", self.persistent / "user-1000@1.journal",
                     self.persistent / "user-10001.journal", self.persistent / "system.journal")
        self.assertEqual(self.names("user-1000", since=time.time()), {"user-1000.journal", "user-1000@1.journal"})

    def test_a_good_read_uses_only_the_named_files(self) -> None:
        named = self.add(self.persistent / "system.journal")

        def read(files: list[str]) -> str:
            self.reads.append(files)
            return "named"

        self.assertEqual(journal_files.read_since(time.time(), read), "named")
        self.assertEqual(self.reads, [named])

    def test_no_file_reads_all_files(self) -> None:
        journal_files.read_since(time.time(), self.reads.append)
        self.assertEqual(self.reads, [[]])

    def test_a_failed_named_file_reads_all_files(self) -> None:
        named = self.add(self.persistent / "system.journal")

        def read(files: list[str]) -> str:
            self.reads.append(files)
            if files:
                raise subprocess.CalledProcessError(1, "journalctl")
            return "all"

        self.assertEqual(journal_files.read_since(time.time(), read), "all")
        self.assertEqual(self.reads, [named, []])

    def test_a_rotation_during_the_read_reads_all_files(self) -> None:
        open_file = self.persistent / "system.journal"
        named = self.add(open_file)

        def read(files: list[str]) -> str:
            self.reads.append(files)
            if files:
                _ = open_file.rename(self.persistent / "system@1.journal")
                open_file.touch()
            return "named" if files else "all"

        self.assertEqual(journal_files.read_since(time.time(), read), "all")
        self.assertEqual(self.reads, [named, []])

    def test_a_timeout_starts_no_second_read(self) -> None:
        _ = self.add(self.persistent / "system.journal")

        def read(files: list[str]) -> str:
            self.reads.append(files)
            raise subprocess.TimeoutExpired("journalctl", 1)

        with self.assertRaises(subprocess.TimeoutExpired):
            _ = journal_files.read_since(time.time(), read)
        self.assertEqual(len(self.reads), 1)


if __name__ == "__main__":
    _ = unittest.main()
