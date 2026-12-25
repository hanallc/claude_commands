"""The trim keeps the newest whole lines of a large log."""
from __future__ import annotations

from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import tempfile
from typing import override
import unittest
from unittest import mock

from scripts.lib import trim_log
from scripts.lib.sizes import MIB
from scripts.lint.memory_test_support import write_config_fixture


class TrimLogTests(unittest.TestCase):
    log: Path = Path()

    @override
    def setUp(self) -> None:
        self.log = Path(self.enterContext(tempfile.TemporaryDirectory())) / "events.log"

    def test_a_large_log_keeps_the_newest_whole_lines_and_its_mode(self) -> None:
        lines = [f"line {number:03}\n" for number in range(100)]
        # Each line has 9 bytes. The first limit cuts a line, and the second limit cuts at a line start.
        for limit, kept in ((100, 5), (90, 5), (108, 6)):
            with self.subTest(limit=limit):
                _ = self.log.write_text("".join(lines), encoding="utf-8")
                self.log.chmod(0o600)
                trim_log.trim(self.log, limit)
                self.assertEqual(self.log.read_text(encoding="utf-8"), "".join(lines[-kept:]))
                self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)
                self.assertEqual(list(self.log.parent.iterdir()), [self.log])

    def test_a_log_at_the_limit_stays_the_same_file(self) -> None:
        _ = self.log.write_text("line\n" * 20, encoding="utf-8")
        before = self.log.stat()
        trim_log.trim(self.log, 100)
        after = self.log.stat()
        self.assertEqual((after.st_ino, after.st_size, after.st_mtime_ns), (before.st_ino, 100, before.st_mtime_ns))

    def test_a_missing_log_is_no_fault_and_makes_no_file(self) -> None:
        trim_log.trim(self.log, 100)
        self.assertFalse(self.log.exists())

    def test_the_command_reads_the_limit_and_reports_a_fault_in_one_line(self) -> None:
        config = self.log.parent / "config"
        _ = write_config_fixture(config / "watcher_logs.conf", "events_log_max_mib=1\n")
        self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(config)}))
        _ = self.log.write_bytes(b"line\n" * MIB)
        self.assertEqual(trim_log.main([str(self.log)]), 0)
        self.assertLessEqual(self.log.stat().st_size, MIB // 2)
        self.assertGreater(self.log.stat().st_size, MIB // 2 - 5)
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(trim_log.main([str(config)]), 1)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)


if __name__ == "__main__":
    _ = unittest.main()
