"""Check how the console reads its Undo time, its theme and the Studio closed-items switch."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest import TestCase
from unittest.mock import patch

from scripts.agents import remote
from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.review_links import console_theme, console_tune, settings_page
from scripts.whoami import github_unlock

UNLOCK_DAYS = 12


class UndoTimeTests(TestCase):
    def test_undo_time_uses_the_saved_choice_or_the_config_default(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(settings_page.undo_seconds(root, config), 10)
            path = root / settings_page.SETTINGS_FILE
            _ = path.write_text('{"seconds":7}', encoding="utf-8")
            self.assertEqual(settings_page.undo_seconds(root, config), 7)

    def test_invalid_saved_undo_time_uses_the_config_default(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / settings_page.SETTINGS_FILE
            for contents in ("{", "[]", '{"seconds":true}', '{"seconds":11}', '{"seconds":"7"}'):
                with self.subTest(contents=contents):
                    _ = path.write_text(contents, encoding="utf-8")
                    self.assertEqual(settings_page.undo_seconds(root, config), 10)


class StudioClosedSwitchTests(TestCase):
    def test_the_help_only_describes_links_to_closed_items(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        with TemporaryDirectory() as folder, patch.object(settings_page, "unlock_card", return_value=""):
            page = settings_page.render(Path(folder), config, "token")
        self.assertNotIn(b"When off, the Studio hides closed items.", page)
        self.assertIn(b'aria-describedby="studio-closed-help"', page)
        self.assertIn(b'<span id="studio-closed-help">A link to a closed item in an open item still opens it.</span>',
                      page)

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


class GitHubUnlockCardTests(TestCase):
    def test_the_card_shows_the_days_slider_and_each_machine(self) -> None:
        home = Path(self.enterContext(TemporaryDirectory()))
        config = home / "config/accounts.conf"
        _ = write_config_fixture(config, f"github_unlock_days={UNLOCK_DAYS}\ngithub_unlock_remote_read_minutes=5\n")
        _ = write_config_fixture(config.with_name("machines.conf"),
            "aliases=natedev mac\nnatedev.platform=linux\nnatedev.hosts=natedev\n"
            + "mac.platform=darwin\nmac.hosts=mac-host\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(home), "CONF_DIR": str(config.parent), "USER_ZONE": "America/New_York"})))
        _ = self.enterContext(patch.object(remote, "local_machine", return_value="natedev"))
        _ = self.enterContext(patch.object(remote, "other_machine", return_value="mac"))
        now = datetime.now(timezone.utc)
        state = home / ".local/state/github-unlock"
        state.mkdir(parents=True)
        lifetime = int(timedelta(days=UNLOCK_DAYS + 1).total_seconds())
        for machine, cached in (("natedev", github_unlock.SshCache.WARM), ("mac", github_unlock.SshCache.COLD)):
            _ = (state / f"{machine}.json").write_text(github_unlock.UnlockObservation(
                now - timedelta(hours=1), lifetime, cached, now).json_line(), encoding="utf-8")
        card = settings_page.unlock_card()
        self.assertIn('min="1" max="90" step="1" value="12"', card)
        self.assertIn('data-page="settings" data-key="github_unlock_days"', card)
        self.assertIn(f"({UNLOCK_DAYS} days left)", card)
        self.assertIn("<b>mac</b><span>locked: run <code>github-warmup</code> in a terminal on mac</span>", card)

    def test_the_go_route_accepts_only_whole_days_from_1_to_90(self) -> None:
        setting = console_tune.SETTINGS[(console_tune.SETTINGS_PAGE, github_unlock.UNLOCK_DAYS_KEY)]
        self.assertEqual(setting.document, "accounts")
        for value in ("0", "91", "2.5"):
            with self.subTest(value=value):
                self.assertIsInstance(setting.validate(value), console_tune.Refused)
        self.assertEqual([setting.validate(value) for value in ("1", "90")], [1, 90])
