"""Check how the console reads its Undo time."""
from __future__ import annotations

from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scripts.lib import atomic_file, conf
from scripts.review_links import page_frame, send_hold, settings_page
from scripts.review_links.test_page_frame import check_native_recovery


class UndoTimeTests(TestCase):
    def test_settings_save_and_undo_reports_recover_after_restart(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        with TemporaryDirectory() as save_folder, TemporaryDirectory() as undo_folder:
            root = Path(save_folder)
            register = partial(settings_page.register_saves, root=root)
            check_native_recovery(self, root, settings_page.SAVE_TARGET, register, "request",
                                  partial(settings_page.save, root, config, "20", request_key="request"))
            root = Path(undo_folder)
            hold = settings_page.save(root, config, "20")["hold"]
            register = partial(settings_page.register_saves, root=root)
            check_native_recovery(self, root, page_frame.PageSaveTarget("settings", "undo", hold),
                                  register, hold, partial(settings_page.undo, root, hold, record_sync=True),
                                  expected="undone")
            self.assertEqual(settings_page.undo_seconds(root, config), 10)

    def test_save_and_undo_have_separate_receipts_after_a_lost_reply(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        root = Path(self.enterContext(TemporaryDirectory()))
        self.assertIsInstance(settings_page.visible_save_receipt(root, "save"), settings_page.NoMatchingSaveReceipt)
        with self.assertRaises(ValueError):
            _ = settings_page.save(root, config, "invalid", request_key="save")
        self.assertIsInstance(settings_page.visible_save_receipt(root, "save"), settings_page.NoMatchingSaveReceipt)
        saved = settings_page.save(root, config, "20", request_key="save")
        receipt = settings_page.visible_save_receipt(root, "save")
        self.assertIsInstance(receipt, settings_page.UndoReceipt)
        self.assertEqual(settings_page.visible_save_receipt(root, "save"), receipt)
        self.assertIsInstance(settings_page.visible_save_receipt(root, "other"), settings_page.NoMatchingSaveReceipt)
        self.assertFalse(settings_page.visible_undo(root, saved["hold"]))
        self.assertIs(settings_page.undo(root, saved["hold"]), send_hold.UndoResult.UNDONE)
        self.assertTrue(settings_page.visible_undo(root, saved["hold"]))
        self.assertFalse(settings_page.visible_undo(root, "other"))
        self.assertEqual(settings_page.undo_seconds(root, config), saved["previous"])

    def test_visible_save_receipt_does_not_hide_the_sync_error(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        root = Path(self.enterContext(TemporaryDirectory()))
        with patch.object(atomic_file, "sync_folder", side_effect=OSError("fixture sync failure")):
            with self.assertRaises(settings_page.SaveSyncUnconfirmed) as result:
                _ = settings_page.save(root, config, "20", request_key="save")
        self.assertEqual(result.exception.visible["seconds"], 20)
        self.assertIsInstance(settings_page.visible_save_receipt(root, "save"), settings_page.UndoReceipt)
        self.assertFalse(settings_page.confirms_sync(root, "save", "save"))
        self.assertEqual(settings_page.undo_seconds(root, config), 20)

    def test_undo_time_uses_the_saved_choice_or_the_config_default(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(settings_page.undo_seconds(root, config), 10)
            path = root / settings_page.SETTINGS_FILE
            _ = path.write_text('{"seconds":20}', encoding="utf-8")
            self.assertEqual(settings_page.undo_seconds(root, config), 20)
            for contents in ("{", "[]", '{"seconds":true}', '{"seconds":15}', '{"seconds":"20"}'):
                with self.subTest(contents=contents):
                    _ = path.write_text(contents, encoding="utf-8")
                    self.assertEqual(settings_page.undo_seconds(root, config), 10)
