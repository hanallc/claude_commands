"""Check how the console reads its Undo time, its theme and the Studio closed-items switch."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from scripts.lib import conf
from scripts.review_links import console_theme, settings_page


class UndoTimeTests(TestCase):
    def test_undo_time_uses_the_saved_choice_or_the_config_default(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(settings_page.undo_seconds(root, config), 10)
            path = root / settings_page.SETTINGS_FILE
            _ = path.write_text('{"seconds":20}', encoding="utf-8")
            self.assertEqual(settings_page.undo_seconds(root, config), 20)

    def test_invalid_saved_undo_time_uses_the_config_default(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / settings_page.SETTINGS_FILE
            for contents in ("{", "[]", '{"seconds":true}', '{"seconds":15}', '{"seconds":"20"}'):
                with self.subTest(contents=contents):
                    _ = path.write_text(contents, encoding="utf-8")
                    self.assertEqual(settings_page.undo_seconds(root, config), 10)


class StudioClosedSwitchTests(TestCase):
    def test_the_switch_is_off_until_saved_and_a_damaged_file_reads_off(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertFalse(settings_page.studio_shows_closed(root))
            with self.assertRaises(ValueError):
                _ = settings_page.save_studio_closed(root, "yes")
            self.assertFalse((root / settings_page.STUDIO_CLOSED_FILE).exists())
            self.assertTrue(settings_page.save_studio_closed(root, "on"))
            self.assertTrue(settings_page.studio_shows_closed(root))
            self.assertFalse(settings_page.save_studio_closed(root, "off"))
            self.assertFalse(settings_page.studio_shows_closed(root))
            for contents in ("{", "[]", '{"show_closed":1}', '{"show_closed":"true"}'):
                with self.subTest(contents=contents):
                    _ = (root / settings_page.STUDIO_CLOSED_FILE).write_text(contents, encoding="utf-8")
                    self.assertFalse(settings_page.studio_shows_closed(root))


class ThemeTests(TestCase):
    def test_a_saved_theme_marks_each_document_and_no_save_follows_the_system(self) -> None:
        page = b'<!doctype html><html lang="en"><head></head><body></body></html>'
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(settings_page.theme(root), settings_page.SystemTheme())
            self.assertIs(settings_page.with_theme(page, settings_page.theme(root)), page)
            for choice in settings_page.Theme:
                with self.subTest(choice=choice):
                    self.assertEqual(settings_page.save_theme(root, choice.value), choice)
                    self.assertEqual(settings_page.theme(root), choice)
                    self.assertEqual(settings_page.with_theme(page, choice),
                                     page.replace(b"<html", f'<html data-theme="{choice.value}"'.encode()))

    def test_an_unknown_or_damaged_theme_saves_nothing_and_follows_the_system(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaises(ValueError):
                _ = settings_page.save_theme(root, "blue")
            self.assertFalse((root / settings_page.THEME_FILE).exists())
            for contents in ("{", "[]", '{"theme":"blue"}', '{"theme":1}'):
                with self.subTest(contents=contents):
                    _ = (root / settings_page.THEME_FILE).write_text(contents, encoding="utf-8")
                    self.assertEqual(settings_page.theme(root), settings_page.SystemTheme())

    def test_the_tokens_hold_a_high_contrast_palette_for_each_theme_name(self) -> None:
        palette = console_theme.palette("--a:1", "--a:2", "--a:3", scheme=True, scope=" .x")
        self.assertEqual(palette.splitlines(), [
            ":root .x{color-scheme:light;--a:1}",
            '@media (prefers-color-scheme:dark){:root:not([data-theme="light"]) .x{color-scheme:dark;--a:2}}',
            ':root[data-theme="dark"] .x{color-scheme:dark;--a:2}',
            ':root[data-theme="contrast"] .x{color-scheme:dark;--a:3}'])
        self.assertIn(':root[data-theme="contrast"]{color-scheme:dark;--bg:#000000;', console_theme.TOKENS)
        self.assertIn(':root[data-theme="contrast"] a{color:var(--accent);text-decoration:underline}', console_theme.TOKENS)
