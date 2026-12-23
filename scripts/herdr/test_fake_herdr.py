"""Check the process files that the Herdr fixture writes."""

import tempfile
import unittest
from pathlib import Path

from scripts.herdr import fake_herdr


class ProcessFileTests(unittest.TestCase):
    def test_open_reader_keeps_the_complete_previous_command_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            process = root / "41"
            cmdline = process / "cmdline"
            fake_herdr.write_argv(root, 41, ["claude", "--resume", "first"], parent=7)
            with cmdline.open("rb") as reader:
                fake_herdr.write_argv(root, 41, ["codex", "resume", "second"])
                self.assertEqual(reader.read(), b"claude\0--resume\0first\0")
            self.assertEqual(cmdline.read_bytes(), b"codex\0resume\0second\0")
            fake_herdr.write_argv(root, 41, ["other"], only_missing=True)
            self.assertEqual(cmdline.read_bytes(), b"codex\0resume\0second\0")
            self.assertEqual((process / "stat").read_text(), "41 (fixture) S 7 " + "0 " * 17 + "1\n")
            self.assertEqual({path.name for path in process.iterdir()}, {"cmdline", "stat"})
