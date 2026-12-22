"""Test the shared production log writer in a private folder."""
from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from scripts.production import production_log, update_registration
from scripts.production.production_doc import read_production
from scripts.production.update_registration_test_support import RegistrationFixture


class ProductionLogTests(RegistrationFixture):
    def test_log_and_code_writer_keep_both_events(self) -> None:
        production = read_production("example")
        original = production_log.format_state("### STATE 08:00 PST", ("none", "none", "review results"))
        _ = production.log.write_text(original, encoding="utf-8")
        barrier = Barrier(2)

        def code_event() -> None:
            _ = barrier.wait(timeout=10)
            _ = production_log.append_lines(production.log, ("- 08:01 PST: alpha merged its update.",))

        def command_event() -> None:
            _ = barrier.wait(timeout=10)
            update_registration.append_log(production, "sdlc sent the result.", None, False, check_length=True)

        with ThreadPoolExecutor(max_workers=2) as writers:
            code = writers.submit(code_event)
            command = writers.submit(command_event)
            code.result(timeout=10)
            command.result(timeout=10)
        text = production.log.read_text(encoding="utf-8")
        self.assertTrue(text.endswith(original))
        history = text.removesuffix(original).splitlines()
        self.assertEqual(len(history), 2)
        self.assertTrue(any(line.endswith(": sdlc sent the result.") for line in history))
        self.assertIn("- 08:01 PST: alpha merged its update.", history)


class CodeWriterTests(unittest.TestCase):
    def test_append_to_a_missing_folder_fails_and_makes_no_folder(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            moved = Path(root) / "old-checkout"
            with self.assertRaises(FileNotFoundError):
                _ = production_log.append_lines(moved / "docs" / "log.md", ("- 08:01 PST: alpha merged.",))
            self.assertFalse(moved.exists())

    def test_code_event_goes_before_state_at_full_length(self) -> None:
        original = production_log.format_state("### STATE 08:00 PST", ("none", "none", "review results"))
        event = "- 08:01 PST: alpha recorded " + "x" * 210
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "production.log"
            _ = log.write_text(original, encoding="utf-8")
            _ = production_log.append_lines(log, (event,))
            self.assertEqual(log.read_text(encoding="utf-8"), event + "\n" + original)
            self.assertEqual(list(log.parent.iterdir()), [log])

    def test_first_append_preserves_a_backup_of_a_legacy_log(self) -> None:
        original = ("- 08:00 PST: alpha started phase 2.\n### STATE 08:01 PST\n"
                    "alpha: Phase 2; last merged none; waits on review\nNext: review the result\n")
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "production.log"
            _ = log.write_text(original, encoding="utf-8")
            _ = production_log.append_lines(log, ("- 08:02 PST: alpha sent the result.",))
            self.assertTrue(log.read_text(encoding="utf-8").endswith("Next: review the result\n"))
            self.assertNotIn("last merged", log.read_text(encoding="utf-8"))
            backup = production_log.compact(log)
            self.assertEqual(backup.read_text(encoding="utf-8"), original)
