"""Tests for statusline.sh and statusline.jq: the role, the usage line, its reset times, and their zone."""

from __future__ import annotations
from scripts.accounts import account_colors
from scripts.lint.memory_test_support import write_config_fixture
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Event
from pathlib import Path
from collections.abc import Callable
from typing import cast, final, override
from unittest.mock import patch
from scripts.accounts import new_account
from scripts.for_you.action import ActionStore
from scripts.lib import conf, conf_reads, file_lock, peer_reach
from scripts.lib.session_footer import ScreenModel, current_claude_model
from scripts.production import staff
from scripts.rebuild import need
from scripts.statusline import adhoc_items, assignment, codex_footer, rebuild_row
from scripts.whoami.note_file import note_name
from scripts.statusline.statusline_test_support import (
    limits,
    ANSI, ContextInput, ContextWindow, OWNER, PROGRAM, RoleFixture, SHELLS,
    SHELL_ENVIRONMENT, UNIT, USER_ZONE, WORKER, ZONE_FILES, fixture_account_label, fixture_actions,
    fixture_colors, fixture_command, fixture_rebuild_settings, seed_rebuild_cache, shared_rows, staff_text,
    status_lines as status_lines, write_shared_rows,
)


class ColorTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.colors: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.colors = fixture_colors(root / "statusline.conf")

    def test_direct_jq_without_a_label_shows_only_the_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            colors = Path(directory) / "statusline.conf"
            _ = colors.write_text("role.showrunner=purple\n", encoding="utf-8")
            for arguments in ([], ["--arg", "assignment", ""]):
                with self.subTest(arguments=arguments):
                    result = subprocess.run(
                        ["jq", "-r", "--arg", "pwd", "/tmp/fallback",
                         "--arg", "role", "showrunner", *arguments,
                         "--rawfile", "colors", str(colors), "-f", str(PROGRAM)],
                        input=json.dumps({"workspace": {"current_dir": "/tmp/project"}}),
                        capture_output=True, text=True, check=True,
                        env={**SHELL_ENVIRONMENT, "PATH": os.environ["PATH"]},
                    )
                    line = result.stdout.splitlines()[0]
                    self.assertEqual(line, "/tmp/project")
                    self.assertNotIn(" | ", line)
                    self.assertNotIn("\x1b", line)

    def test_direct_jq_with_invalid_or_non_object_staff_text_keeps_both_lines(self) -> None:
        payload = {**limits({"used_percentage": 38}, {"used_percentage": 60}),
                   "workspace": {"current_dir": "/tmp/project"}, "model": {"display_name": "Opus"}}
        for record in ('{"schema":1,"rows":', "42", "[]"):
            with self.subTest(record=record):
                self.assertEqual(status_lines(payload, colors=self.colors, staff_text=record, STAFF_ID=UNIT.id), [
                    "unassigned | /tmp/project",
                    "\x1b[38;2;83;213;253mclaude1\x1b[0m | Opus | weekly \x1b[92m40% left\x1b[0m",
                ])

    def test_the_user_s_examples_render_the_role_with_its_path_then_the_account_model_tokens_and_weekly(self) -> None:
        home = os.environ["HOME"]
        payload = {**limits({"used_percentage": 20}, {"used_percentage": 9}), "session_id": OWNER.id,
                   "model": {"display_name": "Opus 5.5"}, "effort": {"level": "high"},
                   "context_window": ContextWindow(total_input_tokens=103_438, context_window_size=250_000)}
        for cwd, path in (("/etc/nixos/", "/etc/nixos"), (f"{home}/rust/hana_catalyst", "~/rust/hana_catalyst"),
                          (home, "~"), (f"{home}x/elsewhere", f"{home}x/elsewhere"), ("/", "/")):
            with self.subTest(cwd=cwd):
                self.assertEqual(status_lines({**payload, "workspace": {"current_dir": cwd}},
                                             staff_text=staff_text(staff.StaffRow(OWNER.id, "showrunner", "natedev", staff.StaffRoot(), current_session=OWNER.id)),
                                             STAFF_ID=OWNER.id), [
                    f"natedev showrunner | {path}", "claude1 | Opus 5.5 high | 103,438 | weekly 91% left"])
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HOME": directory}):
            folder = Path(directory) / "rust/hana_catalyst_cables"
            lines = status_lines({**payload, "session_id": UNIT.id, "workspace": {"current_dir": str(folder)}},
                                 staff_text=staff_text(
                                     staff.StaffRow(OWNER.id, "showrunner", "hana", staff.StaffRoot(), current_session=OWNER.id),
                                     staff.StaffRow(UNIT.id, "unit", "cables", staff.ReportsTo(OWNER.id), current_session=UNIT.id, unit_type=staff.UnitDetails("direct"))), STAFF_ID=UNIT.id)
            # statusline.sh adds the branch; test_statusline_branches.py checks the complete row.
            self.assertEqual(lines[0], "cables unit for hana | ~/rust/hana_catalyst_cables")

    def test_fixture_role_colors_and_plain_unassigned(self) -> None:
        cases = (
            ("\x1b[38;5;141mshow showrunner\x1b[0m", OWNER.id),
            ("\x1b[33mtrunk unit for show\x1b[0m", UNIT.id),
            ("\x1b[38;2;255;4;163mworker\x1b[0m", WORKER.id),
            ("unassigned", ""),
        )
        for expected, identity in cases:
            with self.subTest(role=expected):
                line = status_lines({"session_id": identity}, colors=self.colors,
                                    staff_text=staff_text(OWNER, UNIT, WORKER), STAFF_ID=identity)[0]
                self.assertEqual(line.split(" | ")[0], expected)

    def test_configured_account_colors_and_unknown_label(self) -> None:
        colors = conf.read(self.colors).values()
        for key in colors:
            if not key.startswith("account."):
                continue
            account = key.removeprefix("account.")
            with self.subTest(account=account):
                self.assertEqual(status_lines({}, account=account, colors=self.colors)[1].split(" | ")[0],
                                 fixture_account_label(account, self.colors))
        self.assertEqual(status_lines({}, account="claude99", colors=self.colors)[1].split(" | ")[0], "claude99")

    def test_account_hex_colors_preserve_hashes_and_strip_whitespace_comments(self) -> None:
        for value, expected in (
            ("#a0522d", "\x1b[38;2;160;82;45mclaude1\x1b[0m"),
            ("#A0B1FF\t# comment", "\x1b[38;2;160;177;255mclaude1\x1b[0m"),
            ("#000000 # comment", "\x1b[38;2;0;0;0mclaude1\x1b[0m"),
            ("brown # comment", "\x1b[38;5;137mclaude1\x1b[0m"),
            ("brown#fragment", "claude1"), ("#abcd", "claude1"),
            ("#gg1122", "claude1"), ("#1234567", "claude1"),
        ):
            with self.subTest(value=value):
                config = f"# account.claude1=red\n  # account.claude1=blue\naccount.claude1={value}\n"
                self.assertEqual(status_lines({}, colors=config)[1].split(" | ")[0], expected)

    def test_every_new_account_palette_color_is_renderable_by_the_status_line(self) -> None:
        for color in new_account.STATUSLINE_PALETTE:
            with self.subTest(color=color):
                field = status_lines({}, colors=f"account.claude1={color}\n")[1].split(" | ")[0]
                self.assertRegex(field, r"^\x1b\[[0-9;]+mclaude1\x1b\[0m$")

    def assert_worker_color_renders(self, colors: Path | str) -> None:
        line = status_lines({"session_id": WORKER.current_session}, colors=colors,
                            staff_text=staff_text(WORKER))[0]
        self.assertRegex(line.split(" | ", 1)[0], r"^\x1b\[[0-9;]+mworker\x1b\[0m$")

    def test_worker_color_must_render(self) -> None:
        self.assert_worker_color_renders(self.colors)
        with self.assertRaises(AssertionError):
            self.assert_worker_color_renders("role.worker=invalid-color\n")

    def test_token_thresholds_use_the_unrounded_window_percentage(self) -> None:
        for tokens, code in ((79_000, 92), (79_999, 92), (80_000, 93),
                             (89_000, 93), (89_999, 93), (90_000, 91)):
            with self.subTest(tokens=tokens):
                payload = ContextInput(context_window=ContextWindow(total_input_tokens=tokens, context_window_size=100_000))
                field = status_lines(payload, colors=self.colors)[1].split(" | ")[1]
                self.assertEqual(field, f"\x1b[{code}m{tokens:,}\x1b[0m")

    def test_tokens_without_a_positive_window_size_are_uncolored(self) -> None:
        for window in (ContextWindow(total_input_tokens=90_000),
                       ContextWindow(total_input_tokens=90_000, context_window_size=0),
                       ContextWindow(total_input_tokens=90_000, context_window_size=-1)):
            with self.subTest(window=window):
                self.assertEqual(status_lines(ContextInput(context_window=window), colors=self.colors)[1].split(" | ")[1], "90,000")

    def test_each_usage_window_colors_the_integer_left_at_both_thresholds(self) -> None:
        for name, index in (("5-hour", 1), ("weekly", -1)):
            for used, left, code in ((89, 11, 92), (90, 10, 93), (94, 6, 93), (95, 5, 91), (89.1, 10, 93)):
                # The 5-hour window shows only when under 10% of it is left.
                if name == "5-hour" and left >= 10:
                    continue
                with self.subTest(window=name, used=used):
                    payload = limits({"used_percentage": used}, {"used_percentage": used})
                    field = status_lines(payload, colors=self.colors)[1].split(" | ")[index]
                    self.assertEqual(field, f"{name} \x1b[{code}m{left}% left\x1b[0m")

    def test_empty_config_unknown_keys_and_invalid_colors_leave_the_piece_uncolored(self) -> None:
        for config in (Path("/dev/null"), "unknown.setting=bright-red\n",
                       "account.claude1=ultraviolet\n"):
            with self.subTest(config=config):
                self.assertEqual(status_lines({}, colors=config), status_lines({}))

    def test_invalid_threshold_leaves_its_family_uncolored_without_disabling_other_fields(self) -> None:
        payload = ContextInput(context_window=ContextWindow(total_input_tokens=90_000, context_window_size=100_000))
        usage = limits({"used_percentage": 95}, {"used_percentage": 90})
        for family in ("tokens", "left"):
            for threshold in ("warn", "alarm"):
                with self.subTest(family=family, threshold=threshold):
                    config = self.colors.read_text(encoding="utf-8") + f"\n{family}.{threshold}=not-a-number\n"
                    lines = status_lines({**payload, **usage}, colors=config)
                    account = "\x1b[38;2;83;213;253mclaude1\x1b[0m"
                    if family == "tokens":
                        self.assertEqual(lines[1], f"{account} | 90,000 | 5-hour \x1b[91m5% left\x1b[0m | weekly \x1b[93m10% left\x1b[0m")
                    else:
                        self.assertEqual(lines[1], f"{account} | \x1b[91m90,000\x1b[0m | 5-hour 5% left | weekly 10% left")

    def test_fixture_color_config_parses(self) -> None:
        self.assertTrue(conf.read(self.colors).values())

    def test_account_palette_has_distinct_hues(self) -> None:
        eligible = [color for color in new_account.STATUSLINE_PALETTE
                    if color not in new_account.STATUSLINE_EXCLUDED_COLORS]
        colors = [account_colors.account_color(color) for color in eligible]
        self.assertTrue(all(isinstance(color, account_colors.AccountColor) for color in colors))
        visible = [color.css for color in colors if isinstance(color, account_colors.AccountColor)]
        self.assertEqual(len(visible), len(set(visible)))
        self.assertTrue({"white", "bright-white", "black", "bright-black"}.issubset(new_account.STATUSLINE_EXCLUDED_COLORS))
        for color in eligible:
            self.assertNotIn(color, ("white", "bright-white", "black", "bright-black"))


class ComparisonRefreshTests(unittest.TestCase):
    def test_one_refresh_starts_only_when_the_comparison_is_due(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = home / "statusline.conf"
            _ = config.write_text(fixture_rebuild_settings("~/.local/state/showrunner/rebuilds"))
            seed_rebuild_cache(home, config)
            with (patch.dict(os.environ, {"HOME": directory, "CONF_DIR": directory}, clear=True),
                  patch.object(subprocess, "Popen") as refresh):
                cache = rebuild_row.cache_path(config)
                _ = assignment.refresh_comparison()
                refresh.assert_not_called()
                need.add_need("mac", "a" * 40, "Rebuild", "Fixture")
                _ = assignment.refresh_comparison()
                refresh.assert_not_called()
                cache.unlink()
                damaged = home / "not-a-folder"
                damaged.touch()
                with (patch.dict(os.environ, {"REBUILD_NEEDS_DIR": str(damaged)}),
                      patch.object(need, "read_needs", wraps=need.read_needs) as scan):
                    _ = assignment.refresh_comparison()
                    scan.assert_not_called()
                refresh.assert_called_once()
                refresh.reset_mock()
                _ = cache.write_text("damaged", encoding="utf-8")
                _ = assignment.refresh_comparison()
                refresh.assert_called_once()
                refresh.reset_mock()
                seed_rebuild_cache(home, config)
                _ = cache.write_text(cache.read_text(encoding="utf-8").replace("\n9999999999\n", "\n1\n"),
                                     encoding="utf-8")
                with file_lock.exclusive(cache.with_suffix(".lock")):
                    _ = assignment.refresh_comparison()
                refresh.assert_not_called()
                _ = assignment.refresh_comparison()
                refresh.assert_called_once()
                self.assertEqual(refresh.call_args.args[0][-5:-1], ["refresh", "--config", str(config), "--locked-fd"])

    def test_refresh_uses_the_lock_that_its_reader_passes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "lock"
            with lock.open("a") as held, patch.object(rebuild_row, "write") as write, \
                    patch.object(rebuild_row, "write_changes"):
                self.assertEqual(rebuild_row.main(["refresh", "--config", str(lock), "--locked-fd",
                                                   str(os.dup(held.fileno()))]), 0)
            self.assertTrue(write.call_args.kwargs["locked"])

    def test_a_comparison_that_expires_during_the_read_starts_one_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = home / "statusline.conf"
            _ = config.write_text(fixture_rebuild_settings("~/.local/state/showrunner/rebuilds"))
            seed_rebuild_cache(home, config)
            with (patch.dict(os.environ, {"HOME": directory, "CONF_DIR": directory}, clear=True),
                  patch.object(time, "time", side_effect=[0, 9999999999]),
                  patch.object(subprocess, "Popen") as refresh):
                _ = assignment.refresh_comparison()
            refresh.assert_called_once()
            self.assertEqual(refresh.call_args.args[0][-5:-1], ["refresh", "--config", str(config), "--locked-fd"])

    def test_a_comparison_path_change_uses_the_new_cache_on_the_next_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config, old, new = (home / name for name in ("statusline.conf", "old", "new"))
            _ = config.write_text(fixture_rebuild_settings(str(old)), encoding="utf-8")
            seed_rebuild_cache(home, config, cache=old)
            cache_path = rebuild_row.cache_path

            def move_cache(path: Path) -> Path:
                current = cache_path(path)
                if current == old:
                    _ = config.write_text(fixture_rebuild_settings(str(new)), encoding="utf-8")
                    seed_rebuild_cache(home, config, cache=new)
                return current

            with (patch.dict(os.environ, {"HOME": directory, "CONF_DIR": directory}, clear=True),
                  patch.object(subprocess, "Popen") as refresh,
                  patch.object(rebuild_row, "cache_path", side_effect=move_cache)):
                _ = assignment.refresh_comparison()
                refresh.assert_called_once()
                refresh.reset_mock()
                _ = assignment.refresh_comparison()
                refresh.assert_not_called()
                _ = new.write_text("\n0\n", encoding="utf-8")
                _ = assignment.refresh_comparison()
                refresh.assert_called_once()

    def made_rows(self, home: Path, config: Path, record: Path, **environment: str) -> assignment.SharedRows:
        """Make the shared rows of the fixture and read them again from their file."""
        target = home / "rows/rows.json"
        with patch.dict(os.environ, {"HOME": str(home), "STAFF_FILE": str(record), "CONF_DIR": str(config.parent),
                                     **environment}, clear=True):
            assignment.make_shared_rows(target)
        return cast(assignment.SharedRows, json.loads(target.read_text(encoding="utf-8")))

    def test_an_open_run_without_recorder_state_has_no_action_or_rebuild_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config, record = home / "statusline.conf", home / "staff.json"
            _ = config.write_text(fixture_rebuild_settings("~/.local/state/showrunner/rebuilds"))
            _ = record.write_text(staff_text(replace(OWNER, run=staff.OpenRun(home))))
            seed_rebuild_cache(home, config)
            with patch.dict(os.environ, {"HOME": directory}, clear=True):
                need.add_need("mac", "a" * 40, "Rebuild", OWNER.id)
            rows = self.made_rows(home, config, record)
            self.assertNotIn("for_you", rows)
            self.assertNotIn("rebuild", rows)

    def test_a_pending_need_move_leaves_actions_out_of_the_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config, record = home / "statusline.conf", home / "staff.json"
            _ = config.write_text(fixture_rebuild_settings("~/.local/state/showrunner/rebuilds"))
            _ = record.write_text(staff_text(OWNER))
            seed_rebuild_cache(home, config, "rebuild mac")
            with patch.dict(os.environ, {"HOME": directory}, clear=True):
                need.add_need("mac", "a" * 40, "Rebuild", "Fixture")
                need.add_need("natedev", "b" * 40, "Rebuild", "Fixture")
                missing = need.needs_folder() / ("mac-" + "a" * 40 + ".json")
                _ = ActionStore().add(title="Restore access", command="echo ok", machine="mac", cwd="/fixture",
                                      requested_by="show", reason="Login", waits="Release", concerns="Console",
                                      dedupe_key="login")
            read_text = Path.read_text

            def moved_need(path: Path, *args: str, **kwargs: str) -> str:
                if path == missing:
                    raise FileNotFoundError(str(path))
                return read_text(path, *args, **kwargs)

            with patch.object(Path, "read_text", autospec=True, side_effect=moved_need):
                rows = self.made_rows(home, config, record)
            self.assertNotIn("for_you", rows)

    def test_a_read_keeps_the_claim_of_the_next_read_and_writes_a_private_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config, record = home / "statusline.conf", home / "staff.json"
            _ = config.write_text(fixture_rebuild_settings("~/.local/state/showrunner/rebuilds"), encoding="utf-8")
            seed_rebuild_cache(home, config)
            rows = home / "rows"
            rows.mkdir()
            (rows / "claim-1").touch()

            panes = rows / "panes"
            panes.mkdir()
            (panes / "old").touch()
            (panes / "live").touch()
            os.utime(panes / "old", (0, 0))

            def slow_read(_saved: dict[str, str]) -> dict[str, str]:
                (rows / "claim-2").touch()
                return {}

            with patch.object(assignment, "codex_accounts", side_effect=slow_read):
                _ = self.made_rows(home, config, record)
            self.assertEqual([path.name for path in rows.glob("claim-*")], ["claim-2"])
            self.assertEqual([path.name for path in panes.iterdir()], ["live"])
            self.assertEqual((rows / "rows.json").stat().st_mode & 0o777, 0o600)

    def test_a_failed_read_keeps_its_claim_and_the_last_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config, record = home / "statusline.conf", home / "staff.json"
            _ = config.write_text(fixture_rebuild_settings("~/.local/state/showrunner/rebuilds"), encoding="utf-8")
            seed_rebuild_cache(home, config)
            before = self.made_rows(home, config, record)
            claim = home / "rows/claim-1"
            claim.touch()
            with (patch.object(assignment, "codex_accounts", side_effect=OSError("Cannot read the accounts")),
                  self.assertRaises(OSError)):
                _ = self.made_rows(home, config, record)
            self.assertTrue(claim.exists())
            self.assertEqual(json.loads((home / "rows/rows.json").read_text(encoding="utf-8")), before)

    def test_failed_comparison_keeps_the_account_labels(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config, record = home / "statusline.conf", home / "staff.json"
            _ = record.write_text(staff_text(OWNER), encoding="utf-8")
            _ = config.write_text(fixture_rebuild_settings("~/.local/state/showrunner/rebuilds"), encoding="utf-8")
            seed_rebuild_cache(home, config)
            with patch.object(rebuild_row, "read_comparison_cache", side_effect=OSError("Cannot read the cache")):
                rows = self.made_rows(home, config, record)
            self.assertEqual(rows["codex_accounts"], {})
            self.assertNotIn("for_you", rows)


class AdhocItemsTests(unittest.TestCase):
    def test_command_writes_the_session_count_and_zero_hides_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HOME": directory}):
            path = Path(directory) / ".local/state/adhoc_review/review-session"
            self.assertEqual(adhoc_items.row("review-session"), "")
            for remaining, expected in ((3, "3 adhoc items"), (1, "1 adhoc item"), (0, ""), (0, "")):
                with self.subTest(remaining=remaining):
                    result = subprocess.run(
                        ["python3", str(Path(adhoc_items.__file__)), str(remaining)],
                        env={**SHELL_ENVIRONMENT, "PATH": os.environ["PATH"], "HOME": directory,
                             "CLAUDE_CODE_SESSION_ID": "review-session"},
                        capture_output=True, text=True, check=True,
                    )
                    self.assertEqual(result.stdout + result.stderr, "")
                    self.assertEqual(adhoc_items.row("review-session"), expected)
                    self.assertEqual(path.read_text(encoding="utf-8"), str(remaining))

    def test_row_omits_invalid_or_nonpositive_counts_and_an_empty_session(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HOME": directory}):
            path = Path(directory) / ".local/state/adhoc_review/review-session"
            path.parent.mkdir(parents=True)
            for contents in ("not a number", "1.5", "1_0", "0", "-1", ""):
                with self.subTest(contents=contents):
                    _ = path.write_text(contents, encoding="utf-8")
                    self.assertEqual(adhoc_items.row("review-session"), "")
            self.assertEqual(adhoc_items.row(""), "")


def user_time(epoch: int, fmt: str) -> str:
    return datetime.fromtimestamp(epoch, USER_ZONE).strftime(fmt)


class UsageLineTests(unittest.TestCase):
    def test_missing_reset_shows_percent_alone(self) -> None:
        lines = status_lines(limits({"used_percentage": 95}, {"used_percentage": 60, "resets_at": None}))
        self.assertEqual(lines[1], "claude1 | 5-hour 5% left | weekly 40% left")

    def test_the_5_hour_window_shows_only_under_10_percent_left(self) -> None:
        for used, line in ((89.1, "claude1 | weekly 40% left"), (90, "claude1 | weekly 40% left"),
                           (91, "claude1 | 5-hour 9% left | weekly 40% left")):
            with self.subTest(used=used):
                self.assertEqual(status_lines(limits({"used_percentage": used}, {"used_percentage": 60}))[1], line)

    def test_missing_rate_limits_leave_the_account_alone_on_the_second_line(self) -> None:
        self.assertEqual(status_lines({})[1:], ["claude1"])
        self.assertEqual(len(status_lines({}, account="")), 1)

    def test_daylight_saving_edges_match_zoneinfo(self) -> None:
        """Each second either side of every transition, 2026 to 2040, reads as zoneinfo does."""
        epochs: list[int] = []
        hour = datetime(2026, 1, 1, tzinfo=timezone.utc)
        while hour.year < 2041:
            following = hour + timedelta(hours=1)
            if hour.astimezone(USER_ZONE).utcoffset() != following.astimezone(USER_ZONE).utcoffset():
                edge = int(following.timestamp())
                epochs.extend([edge - 1, edge])
            hour = following
        self.assertEqual(len(epochs), 15 * 2 * 2)
        inputs = [limits({"used_percentage": 95, "resets_at": t}, {"used_percentage": 0, "resets_at": t}) for t in epochs]
        lines = status_lines(*inputs)[1::2]
        expected = [
            f"claude1 | 5-hour 5% left until {user_time(t, '%H:%M %Z')} | weekly 100% left until {user_time(t, '%a %H:%M %Z')}"
            for t in epochs
        ]
        self.assertEqual(lines, expected)


@final
class StoredReadingTests(unittest.TestCase):
    """The weekly and 5-hour figures agent_notes stored for the session's label."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.directory = Path()
        self.now = 0
        self.reset = 0
        self.live: dict[str, object] = {}

    @override
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = int(time.time())
        self.reset = self.now + 3 * 86400
        self.live = limits({"used_percentage": 10, "resets_at": self.now + 3600},
                           {"used_percentage": 97, "resets_at": self.now + 86400})

    def labels(self, readings: dict[str, object]) -> Path:
        path = self.directory / "by-label.json"
        _ = path.write_text(json.dumps(readings), encoding="utf-8")
        return path

    def weekly(self, left: float, at: int, resets_at: int | None) -> dict[str, object]:
        return {"weekly": {"left": left, "resets_at": resets_at, "at": at}}

    def fable_line(self, reading: dict[str, object], model: str = "Fable 5.2", *, account: str = "claude 7",
                   colors: Path | str = "") -> str:
        payload = {**self.live, "model": {"display_name": model}, "effort": {"level": "high"},
                   "context_window": ContextWindow(total_input_tokens=12_640, context_window_size=100_000)}
        path = self.labels({"claude7": {"weekly_fable": reading}})
        return status_lines(payload, labels=path, account=account, colors=colors)[1]

    def test_read_fable_line(self) -> None:
        colors = fixture_colors(self.directory / "statusline.conf")
        for left in (91, None):
            with self.subTest(left=left):
                reading: dict[str, object] = {} if left is None else {"left": left, "resets_at": self.reset}
                line = ANSI.sub("", self.fable_line(reading, colors=colors))
                self.assertEqual("91.0%" in line, left is not None)
                self.assertEqual(current_claude_model((line,)), ScreenModel("fable-5-2", "high"))

    def test_read_cut_claude_footer(self) -> None:
        high = ScreenModel("fable-5-2", "high")
        for field, expected in (
            ("Fable 5.2 high…", high),
            ("Fable 5.2 high 9…", high),
            ("Fable 5.2 high 91.…", high),
            ("Fable 5.2 high 91.0…", high),
            ("Fable 5.2 high 91.0% …", high),
            ("Fable 5.2 87%…", ScreenModel("fable-5-2")),
            ("Opus 5.5 h…", ScreenModel()),
        ):
            with self.subTest(field=field):
                self.assertEqual(current_claude_model((f"claude1 | {field}",)), expected)

    def test_a_fable_session_shows_its_fable_percent_after_the_effort(self) -> None:
        colors = fixture_colors(self.directory / "statusline.conf")
        for left, shown, color in ((87, "87.0", 92), (100, "100.0", 92), (5.25, "5.3", 93), (0, "0.0", 91)):
            with self.subTest(left=left):
                line = self.fable_line({"left": left, "resets_at": self.reset, "at": self.now - 60}, colors=colors)
                self.assertIn(f"claude7 | Fable 5.2 high \x1b[{color}m{shown}%\x1b[0m | \x1b[92m12,640\x1b[0m | weekly ",
                              line)

    def test_the_fable_percent_stands_until_its_window_resets(self) -> None:
        old = self.now - 5 * 3600
        for resets_at, shown in ((self.reset, " 87.0%"), (None, " 87.0%"), (self.now - 1, "")):
            with self.subTest(resets_at=resets_at):
                self.assertTrue(self.fable_line({"left": 87, "resets_at": resets_at, "at": old}).startswith(
                    f"claude7 | Fable 5.2 high{shown} | 12,640 | "))

    def test_no_fable_percent_without_a_valid_reading_a_fable_model_or_the_account(self) -> None:
        reading: dict[str, object] = {"left": 87, "resets_at": self.reset, "at": self.now}
        self.assertTrue(self.fable_line({}).startswith("claude7 | Fable 5.2 high | 12,640 | "))
        self.assertTrue(self.fable_line({**reading, "left": 187}).startswith("claude7 | Fable 5.2 high | 12,640 | "))
        self.assertTrue(self.fable_line(reading, "Opus 5.6").startswith("claude7 | Opus 5.6 high | 12,640 | "))
        self.assertTrue(self.fable_line(reading, account="claude1").startswith("claude1 | Fable 5.2 high | 12,640 | "))

    def test_a_fresh_reading_for_the_label_replaces_the_response_figure(self) -> None:
        path = self.labels({"claude1": self.weekly(2.0, self.now - 120, self.reset)})
        self.assertEqual(
            status_lines(self.live, labels=path)[1].split(" | ")[-1],
            f"weekly 2% left until {user_time(self.reset, '%a %H:%M %Z')}",
        )

    def test_legacy_and_canonical_account_caches_find_the_canonical_reading(self) -> None:
        path = self.labels({"claude2": self.weekly(42, self.now - 60, self.reset)})
        for label in ("claude 2", "claude2"):
            with self.subTest(label=label):
                self.assertIn("weekly 42% left", status_lines(self.live, labels=path, account=label)[1])

    def test_a_reading_older_than_ten_minutes_gives_the_response_figure(self) -> None:
        path = self.labels({"claude1": self.weekly(2.0, self.now - 601, self.reset)})
        self.assertTrue(status_lines(self.live, labels=path)[1].endswith("| weekly 3% left until "
                        + user_time(self.now + 86400, "%a %H:%M %Z")))

    def test_a_reading_whose_window_has_reset_gives_the_response_figure(self) -> None:
        path = self.labels({"claude1": self.weekly(2.0, self.now - 60, self.now - 1)})
        self.assertIn("weekly 3% left", status_lines(self.live, labels=path)[1])

    def test_another_label_s_reading_is_not_used(self) -> None:
        path = self.labels({"claude2": self.weekly(50.0, self.now - 60, self.reset)})
        self.assertIn("weekly 3% left", status_lines(self.live, labels=path)[1])

    def test_a_missing_file_given_as_dev_null_gives_the_response_figure(self) -> None:
        self.assertIn("weekly 3% left", status_lines(self.live, labels=Path("/dev/null"))[1])

    def test_a_five_hour_reading_with_no_reset_shows_its_figure_alone(self) -> None:
        path = self.labels({"claude1": {"five_hour": {"left": 5.0, "resets_at": None, "at": self.now - 60}}})
        self.assertTrue(status_lines(self.live, labels=path)[1].startswith("claude1 | 5-hour 5% left | weekly"))

    def test_an_address_as_the_account_never_reaches_the_line(self) -> None:
        self.assertNotIn("@", "\n".join(status_lines(self.live, account="someone@example.invalid")))

    def test_a_numbered_claude_label_reaches_the_line_without_its_space(self) -> None:
        line = status_lines(self.live, account="claude 3")[1]
        self.assertTrue(line.startswith("claude3 | "), line)
        self.assertNotIn("claude 3", line)


@final
class RoleTests(RoleFixture):
    def test_home_account_label_disappears_after_cutover_even_with_a_stale_cache(self) -> None:
        config = self.home / ".claude"
        config.mkdir()
        _ = (config / "account-label").write_text("claude2\n", encoding="utf-8")
        home_json = self.home / ".claude.json"
        _ = home_json.write_text(json.dumps({"oauthAccount": {"emailAddress": "legacy@example.invalid"}}))
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertEqual(ANSI.sub("", self.command_lines({}, shell=shell)[1]), "claude2")
        for content in ("{}", "not JSON", "[]", "42"):
            _ = home_json.write_text(content)
            for shell in SHELLS:
                if shell == "zsh":
                    continue
                with self.subTest(home_identity=content, shell=shell):
                    self.assertNotIn("claude2", ANSI.sub("", "\n".join(self.command_lines({}, shell=shell))))
        home_json.unlink()
        home_json.mkdir()
        for shell in SHELLS:
            with self.subTest(home_identity="directory", shell=shell):
                self.assertNotIn("claude2", ANSI.sub("", "\n".join(self.command_lines({}, shell=shell))))

    def prepare_codex_footer(self, rebuilds: str = "") -> Path:
        config = self.runtime / "config/statusline.conf"
        _ = shutil.copyfile(conf.repository_root() / "config/machines.conf", config.with_name("machines.conf"))
        seed_rebuild_cache(self.home, config, rebuilds)
        return config

    def codex_login(self, login: str) -> Path:
        """Sign the fixture Codex home in to a login."""
        home = self.home / ".codex1"
        home.mkdir(exist_ok=True)
        claims = base64.urlsafe_b64encode(json.dumps({"email": login}).encode()).decode().rstrip("=")
        _ = (home / "auth.json").write_text(json.dumps({"tokens": {"id_token": f"header.{claims}.signature"}}))
        return home

    def codex_note(self, label: str, login: str) -> None:
        notes = self.home / "notes"
        notes.mkdir(exist_ok=True)
        _ = (notes / note_name(label)).write_text(f"---\nlogin: {login}\n---\n", encoding="utf-8")

    def codex_tree(self, snapshot: dict[str, object], **marks: str) -> dict[str, object]:
        if not (self.home / "notes").exists():
            self.codex_note("codex1", "codex1@example.invalid")
        home = self.codex_login("codex1@example.invalid") if not (self.home / ".codex1").exists() else self.home / ".codex1"
        with patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "HOME": str(self.home), "CONF_DIR": str(self.runtime / "config"),
            "FOR_YOU_ACTIONS_DIR": str(fixture_actions(self.home)),
            "STAFF_FILE": str(self.home / ".local/state/staff/staff.json"),
            "CODEX_HOME": str(home), "AGENT_NOTES_DIR": str(self.home / "notes"),
            **ZONE_FILES, **marks,
        }, clear=True):
            result = codex_footer.respond("resources/read", {
                "uri": codex_footer.URI, "_meta": {codex_footer.STATE: snapshot},
            })
        contents = cast(list[dict[str, str]], result["contents"])
        self.assertEqual(len(contents), 1)
        self.assertEqual(contents[0]["uri"], codex_footer.URI)
        self.assertEqual(contents[0]["mimeType"], "application/json")
        return cast(dict[str, object], json.loads(contents[0]["text"]))

    def test_codex_and_claude_use_the_same_footer_rows(self) -> None:
        _ = self.prepare_codex_footer()
        _ = self.write_staff(OWNER, UNIT)
        (self.home / ".git").mkdir()
        _ = (self.home / ".git/HEAD").write_text("ref: refs/heads/fixture\n", encoding="utf-8")
        adhoc = self.home / ".local/state/adhoc_review"
        adhoc.mkdir(parents=True)
        _ = (adhoc / UNIT.id).write_text("2", encoding="utf-8")
        store = ActionStore(fixture_actions(self.home))
        _ = store.add(title="Restore access", command="github-warmup", machine="mac", cwd="/fixture",
                      requested_by="sdlc", reason="Login", waits="Release", concerns="console", dedupe_key="access")
        config = self.home / ".claude1"
        config.mkdir()
        _ = (config / "account-label").write_text("codex1\n", encoding="utf-8")
        reset = int(datetime(2026, 12, 4, 23, 0, tzinfo=timezone.utc).timestamp())
        claude = self.command_lines({
            "session_id": UNIT.current_session, "cwd": str(self.home),
            "model": {"display_name": "Example"}, "effort": {"level": "high"},
            "context_window": {"total_input_tokens": 81000, "context_window_size": 100000},
            "rate_limits": {"five_hour": {"used_percentage": 91, "resets_at": reset},
                            "seven_day": {"used_percentage": 95, "resets_at": reset}},
        }, CLAUDE_CONFIG_DIR=str(config))
        codex = self.codex_tree({
            "thread": {
                "id": UNIT.current_session, "workspace": {"cwd": str(self.home)},
                "model": {"display_name": "Example", "reasoning_level": "high"},
                "usage": {"context": {"used_tokens": 81000, "context_window_size": 100000}},
            },
            "account": {"rate_limits": [{
                "limit_id": "codex",
                "primary_limit": {"used_percent": 91, "window_minutes": 300, "resets_at": reset},
                "secondary_limit": {"used_percent": 95, "window_minutes": 10080, "resets_at": reset},
            }]},
        })
        self.assertEqual(codex["type"], "col")
        rows = cast(list[dict[str, object]], codex["children"])
        self.assertEqual([self.footer_text(row) for row in rows], [ANSI.sub("", row) for row in claude])
        self.assertEqual([self.footer_text(row) for row in rows], [
            "trunk unit for show | ~ | fixture",
            "codex1 | Example high | 81,000 | 5-hour 9% left until 18:00 EST | weekly 5% left until Fri 18:00 EST",
            "Review: 2 adhoc items",
        ])
        self.assertEqual(cast(list[object], rows[0]["children"])[0],
                         {"type": "text", "props": {"color": "yellow"}, "children": ["trunk unit for show"]})
        self.assertIn({"type": "text", "props": {"color": "#ff1261"}, "children": ["codex1"]},
                      cast(list[object], rows[1]["children"]))
        self.assertIn({"type": "text", "props": {"color": "#ffff00"}, "children": ["81,000"]},
                      cast(list[object], rows[1]["children"]))
        self.assertIn({"type": "text", "props": {"color": "#ff87af", "weight": "bold"}, "children": ["2"]},
                      cast(list[object], rows[2]["children"]))

    @staticmethod
    def footer_text(node: object) -> str:
        if isinstance(node, str):
            return node
        record = cast(dict[str, object], node)
        return "".join(RoleTests.footer_text(child) for child in cast(list[object], record["children"]))

    def test_codex_five_hour_window_shows_when_fewer_than_ten_percent_remain(self) -> None:
        _ = self.prepare_codex_footer()
        for used, expected in ((90, False), (90.01, True)):
            with self.subTest(used=used):
                # Codex can report the weekly window first.
                footer = self.codex_tree({"account": {"rate_limits": [
                    {"limit_id": "other", "primary_limit": {"used_percent": 100, "window_minutes": 300}},
                    {"limit_id": "codex",
                     "primary_limit": {"used_percent": 50, "window_minutes": 10080},
                     "secondary_limit": {"used_percent": used, "window_minutes": 300}},
                ]}})
                shown = self.footer_text(footer)
                self.assertEqual("5-hour" in shown, expected)
                self.assertIn("weekly 50% left", shown)

    def test_codex_prefers_the_explicit_five_hour_window_over_the_primary_slot(self) -> None:
        _ = self.prepare_codex_footer()
        footer = self.codex_tree({"account": {"rate_limits": [{
            "limit_id": "codex",
            "primary_limit": {"used_percent": 0},
            "secondary_limit": {"used_percent": 95, "window_minutes": 300},
        }]}})
        self.assertIn("5-hour 5% left", self.footer_text(footer))
        self.assertNotIn("weekly", self.footer_text(footer))

    def test_codex_footer_server_holds_only_its_own_module(self) -> None:
        _ = self.prepare_codex_footer()
        _ = self.write_staff(OWNER, UNIT)
        probe = ("import json, sys; sys.path.insert(0, sys.argv[1]); "
                 "from scripts.statusline import codex_footer as footer; "
                 "tree = footer.respond('resources/read', {'uri': footer.URI, '_meta': {footer.STATE: "
                 "{'thread': {'id': sys.argv[2], 'workspace': {'cwd': sys.argv[3]}}}}}); "
                 "print(json.dumps(sorted(name for name in sys.modules if name.startswith('scripts')))); "
                 "print(json.loads(tree['contents'][0]['text'])['type'])")
        self.codex_note("codex1", "codex1@example.invalid")
        home = self.codex_login("codex1@example.invalid")
        reply = subprocess.run(
            [sys.executable, "-I", "-B", "-S", "-c", probe, str(conf.repository_root()), UNIT.current_session,
             str(self.home)],
            env={"HOME": str(self.home), "PATH": os.environ["PATH"], "CONF_DIR": str(self.runtime / "config"),
                 "STAFF_FILE": str(self.home / ".local/state/staff/staff.json"), "CODEX_HOME": str(home),
                 "AGENT_NOTES_DIR": str(self.home / "notes"), **ZONE_FILES},
            capture_output=True, text=True, check=True, timeout=30,
        )
        modules, kind = reply.stdout.splitlines()
        self.assertEqual(json.loads(modules), ["scripts", "scripts.statusline", "scripts.statusline.codex_footer"])
        self.assertEqual(kind, "col")

    def test_codex_footer_reuses_its_last_footer_until_an_input_the_minute_or_the_reuse_time_changes(self) -> None:
        _ = self.prepare_codex_footer()
        _ = self.write_staff(OWNER, UNIT)
        snapshot: dict[str, object] = {"thread": {"id": UNIT.current_session, "workspace": {"cwd": str(self.home)}}}
        minute = 29_000_000
        with (patch.object(codex_footer, "REUSE_SECONDS", 3600),
              patch.object(codex_footer, "run_status_line", wraps=codex_footer.run_status_line) as shell):
            with patch.object(time, "time", return_value=minute * codex_footer.FOOTER_SECONDS):
                first = self.codex_tree(snapshot)
                self.assertEqual(self.codex_tree(snapshot), first)
                self.assertEqual(shell.call_count, 1)
                changed: dict[str, object] = {"thread": {**cast(dict[str, object], snapshot["thread"]),
                                                         "model": {"display_name": "Other"}}}
                self.assertNotEqual(self.codex_tree(changed), first)
                self.assertEqual(shell.call_count, 2)
            with patch.object(time, "time", return_value=(minute + 1) * codex_footer.FOOTER_SECONDS):
                self.assertEqual(self.codex_tree(snapshot), first)
                self.assertEqual(shell.call_count, 3)
                with patch.object(codex_footer, "REUSE_SECONDS", 0):
                    self.assertEqual(self.codex_tree(snapshot), first)
                self.assertEqual(shell.call_count, 4)

    def test_codex_footer_releases_previous_threads(self) -> None:
        def shell(_folder: str, _env: dict[str, str], _payload: str) -> codex_footer.Finished:
            return codex_footer.Finished(0, "Sample")

        with patch.object(codex_footer, "run_status_line", side_effect=shell):
            for index in range(100):
                state: dict[str, object] = {"thread": {"id": f"thread-{index}", "workspace": {"cwd": str(self.home)}}}
                self.assertEqual(self.footer_text(codex_footer.render(state)), "Sample")
            self.assertEqual(set(codex_footer.LAST_FOOTERS), {("thread-99", str(self.home))})

    def test_codex_account_change_shows_with_the_next_shared_rows(self) -> None:
        config = self.prepare_codex_footer()
        _ = self.write_staff(OWNER, UNIT)
        snapshot: dict[str, object] = {"thread": {"id": UNIT.current_session, "workspace": {"cwd": str(self.home)}}}
        self.codex_note("codex1", "codex1@example.invalid")
        self.codex_note("codex2", "codex2@example.invalid")
        with patch.object(codex_footer, "REUSE_SECONDS", 0):
            for label in ("codex1", "codex2"):
                _ = self.codex_login(f"{label}@example.invalid")
                shared_rows(self.home, str(config.parent)).unlink(missing_ok=True)
                rows = cast(list[object], self.codex_tree(snapshot)["children"])
                self.assertEqual(self.footer_text(rows[1]), label)

    def test_codex_footer_renders_when_staff_and_quota_files_are_missing(self) -> None:
        _ = self.prepare_codex_footer()
        footer = self.codex_tree({"thread": {"workspace": {"cwd": str(self.home)}}})
        rows = cast(list[object], footer["children"])
        self.assertEqual(self.footer_text(rows[0]), "unassigned | ~")

    def test_codex_launcher_loads_its_checkout_from_another_checkout(self) -> None:
        config = self.prepare_codex_footer()
        record = self.write_staff(OWNER, UNIT)
        other = self.home / "other-checkout"
        (other / "scripts/lib").mkdir(parents=True)
        (other / "scripts/lib/py").touch()
        (other / "scripts/statusline").mkdir()
        _ = (other / "scripts/statusline/assignment.py").write_text(
            'raise AssertionError("Loaded assignment from the working directory")\n', encoding="utf-8")
        _ = (other / "sitecustomize.py").write_text(
            'raise AssertionError("Loaded the working directory startup hook")\n', encoding="utf-8")
        bootstrap = ('import runpy, sys; sys.path.insert(0, sys.argv[1]); '
                     'runpy.run_module("scripts.statusline.codex_footer", run_name="__main__", alter_sys=True)')
        reply = subprocess.run(
            [sys.executable, "-I", "-B", "-S", "-c", bootstrap, str(conf.repository_root())],
            cwd=other, env={"HOME": str(self.home), "PATH": os.environ["PATH"],
                            "PYTHONPATH": str(other), "CONF_DIR": str(config.parent), "STAFF_FILE": str(record),
                            **ZONE_FILES},
            input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {
                "uri": codex_footer.URI, "_meta": {codex_footer.STATE: {"thread": {"id": UNIT.current_session}}},
            }}) + "\n", capture_output=True, text=True, check=True, timeout=5,
        )
        self.assertEqual(reply.stderr, "")
        message = cast(dict[str, object], json.loads(reply.stdout))
        contents = cast(list[dict[str, str]], cast(dict[str, object], message["result"])["contents"])
        self.assertEqual(contents[0]["uri"], codex_footer.URI)
        footer = cast(object, json.loads(contents[0]["text"]))
        self.assertIn("trunk unit for show | ~/other-checkout", self.footer_text(footer))

    def test_an_open_action_has_no_row_in_any_role(self) -> None:
        _ = self.write_staff(OWNER, UNIT, WORKER)
        store = ActionStore(fixture_actions(self.home))
        _ = store.add(title="Restore access", command="github-warmup", machine="mac", cwd="/fixture",
                      requested_by="sdlc", reason="Login", waits="Release", concerns="console", dedupe_key="access")
        for identity in (OWNER.current_session, UNIT.current_session, WORKER.current_session, ""):
            for shell in SHELLS:
                with self.subTest(session=identity, shell=shell):
                    lines = self.command_lines({"session_id": identity}, shell=shell)
                    self.assertFalse(any(ANSI.sub("", line).startswith("For you") for line in lines))

    def python_starts(self) -> int:
        launches = self.home / "python-invocations"
        return len(launches.read_text(encoding="utf-8").splitlines()) if launches.exists() else 0

    def give_rows_age(self, age: float) -> None:
        write_shared_rows(shared_rows(self.home), {str(self.home / ".codex"): "codex1"}, age=age)

    def use_codex(self) -> None:
        """Draw as the Codex footer does. The Claude config home has the label claude1."""
        (self.home / ".claude").mkdir(exist_ok=True)
        _ = (self.home / ".claude/account-label").write_text("claude1\n", encoding="utf-8")
        self.marks["STATUSLINE_CODEX_HOME"] = str(self.home / ".codex")

    def fail_reads(self) -> None:
        _ = (self.home / "python-fixture").write_text(
            '#!/bin/sh\necho Python >> "$HOME/python-invocations"\nexit 1\n', encoding="utf-8")

    def wait_until(self, done: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 20
        while not done():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def claims(self) -> list[Path]:
        return list(shared_rows(self.home).parent.glob("claim-*"))

    def claim_periods(self) -> None:
        """Claim this period and the next one, so that the end of a period does not change the test."""
        period = int(time.time() // assignment.READ_LIMIT_SECONDS)
        for each in (period, period + 1):
            (shared_rows(self.home).parent / f"claim-{each}").touch()

    def test_each_session_finds_its_own_staff_row_without_a_read(self) -> None:
        render = self.cache_shell()
        for session, hint in ((UNIT.id, "cached-branch"), (WORKER.id, "adhoc items"), (OWNER.id, "show showrunner")):
            for shell in SHELLS:
                with self.subTest(session=session, shell=shell):
                    self.give_rows_age(0)
                    shown = ANSI.sub("", render(session, shell))
                    self.assertIn(hint, shown)
                    self.assertNotIn("For you:", shown)
        self.assertEqual(self.python_starts(), 0)

    def test_a_count_change_shows_at_the_next_draw(self) -> None:
        render = self.cache_shell()
        for shell in SHELLS:
            for count, expected in (("3", "Review: 3 adhoc items"), ("1", "Review: 1 adhoc item"), ("0", "worker | ~"),
                                    ("bad", "worker | ~"), ("4", "Review: 4 adhoc items")):
                with self.subTest(shell=shell, count=count):
                    self.give_rows_age(0)
                    _ = (self.home / ".local/state/adhoc_review" / WORKER.id).write_text(count, encoding="utf-8")
                    self.assertEqual(ANSI.sub("", render(WORKER.id, shell)).splitlines()[-1], expected)
        self.assertEqual(self.python_starts(), 0)

    def test_a_staff_change_shows_at_the_next_draw(self) -> None:
        render = self.cache_shell()
        added = replace(UNIT, id=staff.StaffId("5b0e7f7a-7f0c-4a53-9a53-6a4b2c1d0e9f"), name="added",
                        current_session=staff.StaffId("added-session"))
        for shell in SHELLS:
            with self.subTest(shell=shell):
                _ = self.write_staff(OWNER, UNIT, WORKER)
                self.give_rows_age(0)
                self.assertIn("unassigned | ~", ANSI.sub("", render(added.current_session, shell)))
                _ = self.write_staff(OWNER, replace(UNIT, name="renamed"), WORKER, added)
                self.assertIn("added unit for show | ~ | cached-branch",
                              ANSI.sub("", render(added.current_session, shell)))
                self.assertIn("renamed unit for show | ~", ANSI.sub("", render(UNIT.id, shell)))
        self.assertEqual(self.python_starts(), 0)

    def test_a_branch_change_shows_before_the_next_read(self) -> None:
        render = self.cache_shell()
        self.assertIn("cached-branch", render(UNIT.id, "/bin/sh"))
        _ = (self.home / ".git/HEAD").write_text("ref: refs/heads/updated-branch\n", encoding="utf-8")
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.give_rows_age(0)
                self.assertIn("updated-branch", render(UNIT.id, shell))
        self.assertEqual(self.python_starts(), 0)

    def use_pane(self, previous: str, *, hook: staff.StaffRow | None = None) -> None:
        """Draw in a Herdr pane whose last session was PREVIOUS. The program sleep records its calls and does not wait.

        The first call writes the row of HOOK, as the SessionStart hook does while the line waits.
        """
        folder = shared_rows(self.home).parent / "panes"
        folder.mkdir(exist_ok=True)
        _ = (folder / "fixture-w1:p2").write_text(previous + "\n", encoding="utf-8")
        tools = self.home / "tools"
        tools.mkdir(exist_ok=True)
        moved = self.home / "moved-staff.json"
        _ = moved.write_text(staff_text(OWNER, hook) if hook else staff_text(OWNER, UNIT), encoding="utf-8")
        program = tools / "sleep"
        _ = program.write_text('#!/bin/sh\necho sleep >> "$HOME/sleeps"\ncp "$HOME/moved-staff.json" '
                               + '"$HOME/.local/state/staff/staff.json"\n', encoding="utf-8")
        program.chmod(0o700)
        (self.home / "sleeps").unlink(missing_ok=True)
        self.marks.update(HERDR_ENV="1", HERDR_SESSION="fixture", HERDR_PANE_ID="w1:p2",
                          PATH=f"{tools}:{os.environ['PATH']}")

    def sleeps(self) -> int:
        calls = self.home / "sleeps"
        return len(calls.read_text(encoding="utf-8").splitlines()) if calls.exists() else 0

    def test_a_staff_member_waits_for_its_row_after_a_clear(self) -> None:
        render = self.cache_shell()
        cleared = replace(UNIT, current_session=staff.StaffId("cleared-session"))
        for shell in SHELLS:
            with self.subTest(shell=shell):
                _ = self.write_staff(OWNER, UNIT)
                self.use_pane(UNIT.current_session, hook=cleared)
                self.give_rows_age(0)
                self.assertIn("trunk unit for show", render(cleared.current_session, shell))
                self.assertEqual(self.sleeps(), 1)
                self.assertIn("trunk unit for show", render(cleared.current_session, shell))
                self.assertEqual(self.sleeps(), 1)

    def test_a_plain_session_after_a_staff_member_waits_one_time(self) -> None:
        render = self.cache_shell()
        for shell in SHELLS:
            with self.subTest(shell=shell):
                _ = self.write_staff(OWNER, UNIT)
                self.use_pane(UNIT.current_session)
                self.give_rows_age(0)
                self.assertIn("unassigned | ~", ANSI.sub("", render("plain-session", shell)))
                self.assertEqual(self.sleeps(), 5)
                self.assertIn("unassigned | ~", ANSI.sub("", render("plain-session", shell)))
                self.assertEqual(self.sleeps(), 5)

    def test_a_session_with_no_staff_row_draws_at_once(self) -> None:
        render = self.cache_shell()
        for previous in ("", "other-plain-session"):
            for damaged in (False, True):
                for shell in SHELLS:
                    with self.subTest(previous=previous, damaged=damaged, shell=shell):
                        record = self.write_staff(OWNER, UNIT)
                        if damaged:
                            _ = record.write_text('{"schema": 1, "rows": [', encoding="utf-8")
                        self.use_pane(previous)
                        self.give_rows_age(0)
                        for _ in range(2):
                            self.assertIn("unassigned | ~", ANSI.sub("", render("plain-session", shell)))
                        self.assertEqual(self.sleeps(), 0)

    def test_a_pane_file_that_the_shell_cannot_use_never_waits(self) -> None:
        render = self.cache_shell()
        _ = self.write_staff(OWNER, UNIT)
        self.give_rows_age(0)
        pane = shared_rows(self.home).parent / "panes/fixture-w1:p2"
        for mode in (0o400, 0o200):
            for shell in SHELLS:
                with self.subTest(mode=oct(mode), shell=shell):
                    pane.unlink(missing_ok=True)
                    self.use_pane(UNIT.current_session)
                    pane.chmod(mode)
                    for _ in range(2):
                        self.assertIn("unassigned | ~", ANSI.sub("", render("plain-session", shell)))
                    self.assertEqual(self.sleeps(), 0)

    def test_a_damaged_staff_file_never_waits_after_a_staff_member(self) -> None:
        render = self.cache_shell()
        _ = self.write_staff(OWNER, UNIT).write_text('{"schema": 1, "rows": [', encoding="utf-8")
        self.use_pane(UNIT.current_session)
        self.assertIn("unassigned | ~", ANSI.sub("", render("plain-session", "/bin/sh")))
        self.assertEqual(self.sleeps(), 0)

    def draw_state(self, *, age: float = 0.0, last: str = "", due: float = 0.0, codex: str = "",
                   labels: dict[str, str] | None = None) -> str:
        """Give the state that statusline.jq puts on its first line. The rows have the label of one Codex home."""
        now = time.time()
        rows = json.dumps({"at": now - age, "comparison_due": now + due,
                           "codex_accounts": {"/fixture": "codex1"} if labels is None else labels})
        result = subprocess.run(
            ["jq", "-r", "--arg", "pwd", "/tmp", "--arg", "staff", staff_text(OWNER), "--arg", "last", last,
             "--arg", "shared", rows, "-f", str(PROGRAM)],
            input='{"session_id": "new-session"}', capture_output=True, text=True, check=True,
            env={**SHELL_ENVIRONMENT, "PATH": os.environ["PATH"], "STATUSLINE_CODEX_HOME": codex})
        return result.stdout.split("\n", 1)[0].split(" ")[0]

    def test_the_age_of_the_rows_selects_the_state(self) -> None:
        for age, claude_state, codex_state in ((3, "use", "use"), (5.1, "start", "start"), (12, "start", "start"),
                                               (15.1, "start", "wait"), (-60, "start", "wait")):
            with self.subTest(age=age):
                self.assertEqual(self.draw_state(age=age), claude_state)
                self.assertEqual(self.draw_state(age=age, codex="/fixture"), codex_state)
        self.assertEqual(self.draw_state(age=15.1, last="1", codex="/fixture"), "none")

    def test_a_claude_line_starts_a_read_only_when_the_comparison_is_due(self) -> None:
        self.assertEqual(self.draw_state(age=30, due=30), "use")
        self.assertEqual(self.draw_state(age=30, due=-1), "start")
        self.assertEqual(self.draw_state(age=8, due=30, codex="/fixture"), "start")

    def test_a_codex_home_with_no_label_waits_for_a_read(self) -> None:
        self.assertEqual(self.draw_state(codex="/other"), "wait")
        self.assertEqual(self.draw_state(codex="/other", last="1"), "use")

    def test_a_codex_home_with_no_label_starts_no_read_at_each_draw(self) -> None:
        home = f"{self.codex_login('codex1@example.invalid')}/"
        with (patch.dict(os.environ, {"HOME": str(self.home), assignment.CODEX_HOME_VARIABLE: home}),
              patch("scripts.whoami.agent_accounts.codex_home_role_label", side_effect=OSError("damaged notes"))):
            labels = assignment.codex_accounts({})
            self.assertEqual(assignment.codex_accounts(labels), labels)
        self.assertEqual(labels, {home: "", home.rstrip("/"): ""})
        self.assertEqual(self.draw_state(codex=home, labels=labels), "use")

    def test_an_unreadable_codex_login_keeps_its_label(self) -> None:
        self.codex_note("codex1", "codex1@example.invalid")
        self.codex_note("codex2", "codex2@example.invalid")
        home = self.codex_login("codex1@example.invalid")
        outside = self.home / "app/codex"
        _ = shutil.copytree(home, outside)
        environment = {"HOME": str(self.home), "AGENT_NOTES_DIR": str(self.home / "notes")}
        with patch.dict(os.environ, {**environment, assignment.CODEX_HOME_VARIABLE: str(outside)}):
            saved = assignment.codex_accounts({})
        self.assertEqual(saved, {str(home): "codex1", str(outside): "codex1"})
        login = (home / "auth.json").read_text(encoding="utf-8")
        with patch.dict(os.environ, environment):
            _ = (home / "auth.json").write_text(login[:20], encoding="utf-8")
            self.assertEqual(assignment.codex_accounts(saved), saved, "The outside home and the damaged login stay")
            _ = self.codex_login("codex2@example.invalid")
            self.assertEqual(assignment.codex_accounts(saved), {**saved, str(home): "codex2"})
            (home / "auth.json").unlink()
            shutil.rmtree(outside)
            self.assertEqual(assignment.codex_accounts(saved), {str(home): "~/.codex1"})

    def test_an_old_label_shows_while_one_read_makes_new_rows(self) -> None:
        render = self.cache_shell()
        self.use_codex()
        path = shared_rows(self.home)
        hold = self.home / "python-hold"
        for starts, shell in enumerate(SHELLS, 1):
            with self.subTest(shell=shell):
                self.give_rows_age(8)
                old = path.read_text(encoding="utf-8")
                hold.touch()
                self.assertIn("codex1", render(UNIT.id, shell))
                self.assertEqual(path.read_text(encoding="utf-8"), old, "The line waited for the read")
                hold.unlink()
                self.wait_until(lambda: path.read_text(encoding="utf-8") != old and not self.claims())
                self.assertEqual(self.python_starts(), starts)

    def test_a_second_session_starts_no_read_while_the_first_read_runs(self) -> None:
        render = self.cache_shell()
        self.give_rows_age(7)
        self.claim_periods()
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertIn("trunk unit for show", render(UNIT.id, shell))
        self.assertEqual(self.python_starts(), 0)

    def test_a_codex_footer_waits_for_new_rows_when_it_cannot_use_the_saved_rows(self) -> None:
        render = self.cache_shell()
        self.use_codex()
        path = shared_rows(self.home)
        starts = 0
        for reason in ("missing", "damaged", "old", "later"):
            for shell in SHELLS:
                with self.subTest(reason=reason, shell=shell):
                    if reason == "missing":
                        path.unlink()
                    elif reason == "damaged":
                        _ = path.write_text('{"at": ', encoding="utf-8")
                    else:
                        self.give_rows_age(20 if reason == "old" else -60)
                    starts += 1
                    shown = render(UNIT.id, shell)
                    self.assertIn("trunk unit for show", shown)
                    # The fixture home has no Codex login, so the new rows have no label.
                    self.assertNotIn("codex1", shown)
                    self.assertNotIn("claude1", shown)
                    self.assertEqual(self.python_starts(), starts)

    def test_a_codex_footer_ends_with_an_error_after_a_failed_read(self) -> None:
        render = self.cache_shell()
        self.use_codex()
        self.fail_reads()
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.give_rows_age(20)
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    _ = render(UNIT.id, shell)
                self.assertEqual(cast(str, failure.exception.stdout), "")

    def test_a_claude_line_stays_current_after_a_failed_read_and_the_claim_stays(self) -> None:
        render = self.cache_shell()
        self.fail_reads()
        self.give_rows_age(20)
        self.assertIn("trunk unit for show", render(UNIT.id, "/bin/sh"))
        self.wait_until(lambda: self.python_starts() == 1)
        self.assertEqual(len(self.claims()), 1)
        self.claim_periods()
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertIn("trunk unit for show", render(UNIT.id, shell))
        self.assertEqual(self.python_starts(), 1)

    def test_each_config_folder_has_its_own_shared_file(self) -> None:
        render = self.cache_shell()
        self.use_codex()
        before = shared_rows(self.home).read_text(encoding="utf-8")
        other = self.home / "other-config"
        _ = shutil.copytree(self.runtime / "config", other)
        self.marks["CONF_DIR"] = str(other)
        self.assertNotIn("codex1", render(UNIT.id, "/bin/sh"))
        self.assertTrue(shared_rows(self.home, str(other)).is_file())
        self.assertEqual(shared_rows(self.home).read_text(encoding="utf-8"), before)

    def test_adhoc_items_have_pink_text_and_a_bold_number_in_every_role(self) -> None:
        _ = self.write_staff(OWNER, UNIT)
        folder = self.home / ".local/state/adhoc_review"
        folder.mkdir(parents=True)
        for identity in (OWNER.id, UNIT.id, "unassigned-session"):
            for count, words in (("3", "adhoc items"), ("1", "adhoc item")):
                with self.subTest(session=identity, count=count):
                    _ = (folder / identity).write_text(count, encoding="utf-8")
                    self.assertEqual(self.command_lines({"session_id": identity})[-1],
                                     f"Review: \x1b[38;5;211m\x1b[1m{count}\x1b[22m {words}\x1b[0m")

    def test_review_without_a_production_shows_only_its_own_adhoc_count_in_each_shell(self) -> None:
        path = self.home / ".local/state/adhoc_review/review-session"
        path.parent.mkdir(parents=True)
        _ = path.write_text("3", encoding="utf-8")
        for shell in SHELLS:
            with self.subTest(shell=shell):
                lines = self.command_lines({"session_id": "review-session"}, shell=shell)
                self.assertEqual(ANSI.sub("", lines[-1]), "Review: 3 adhoc items")
                for identity in ("other-session", ""):
                    other = self.command_lines({"session_id": identity}, shell=shell)
                    self.assertNotIn("Review:", "\n".join(other))

    def test_a_cleared_session_shows_the_count_kept_under_its_staff_id(self) -> None:
        cleared = replace(UNIT, current_session=staff.StaffId("4f1d2c3b-5a69-4e7f-8d0c-1b2a3c4d5e6f"))
        _ = self.write_staff(OWNER, cleared, WORKER)
        path = self.home / ".local/state/adhoc_review" / UNIT.id
        path.parent.mkdir(parents=True)
        _ = path.write_text("3", encoding="utf-8")
        # An old file under the session id does not replace the count of the staff row.
        _ = path.with_name(cleared.current_session).write_text("67", encoding="utf-8")
        lines = self.command_lines({"session_id": cleared.current_session})
        self.assertEqual(ANSI.sub("", lines[-1]), "Review: 3 adhoc items")


# The counts path imports each of these modules inside the function that uses it, and no render runs those functions.
COUNTS_PATH_UNLOADED = (
    "scripts.direct.phase_table", "scripts.direct.progress_history", "scripts.lib.scratch",
    "scripts.production.producer_map", "scripts.production.production_admission", "scripts.review_links.change_page",
    "scripts.review_links.images", "scripts.review_links.page_question", "scripts.usage.agents_log",
    "scripts.worktree.worktrees",
)


@final
class CountsPathImportTests(unittest.TestCase):
    """A counts refresh loads only the modules that it runs."""

    def test_the_counts_path_leaves_the_deferred_modules_unloaded(self) -> None:
        # review_items loads answer_sources when a render applies the List handoffs.
        command = """import sys
from pathlib import Path
with open(Path(sys.argv[1]) / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
from scripts.statusline import assignment, counts_row
from scripts.review_links import answer_sources
print("\\n".join(name for name in sys.argv[2:] if name in sys.modules))
"""
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run([str(root / "scripts/lib/py"), "-I", "-c", command, str(root), *COUNTS_PATH_UNLOADED],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), [], "a top-level import loads these modules on the counts path again")


class RebuildRowTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"REBUILD_NEEDS_DIR": str(Path(directory) / "needs")})))

    def settings(self) -> rebuild_row.RebuildSettings:
        return rebuild_row.RebuildSettings(Path("/test/nixos"), "main", "natedev", "MacBook-Pro", "mac", 60, 120, 600)

    def answer(self, local: str, mac: str, expected: str = "/nix/store/main-system") -> str:
        def run(command: list[str]) -> str:
            self.assertIn(command[0], ("realpath", "ssh"))
            return local if command[0] == "realpath" else mac
        paths = rebuild_row.ExpectedSystems("a" * 40, (), expected, expected)
        return rebuild_row.row(self.settings(), paths, run)

    def nix_machine(self, command: list[str], commit: str) -> str:
        expression = command[-1]
        self.assertEqual(command[:-1], ["nix", "eval", "--json", "--no-write-lock-file", "--expr"])
        self.assertIn(f"?rev={commit}", expression)
        targets = {
            "natedev": 'nixosConfigurations."natedev"',
            "mac": 'darwinConfigurations."MacBook-Pro"',
        }
        matches = [machine for machine, attribute in targets.items() if attribute in expression]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def test_both_machines_need_a_rebuild(self) -> None:
        self.assertEqual(self.answer("/nix/store/old-linux", "/nix/store/old-darwin"), "rebuild natedev, rebuild mac")

    def test_unreachable_mac_does_not_hide_the_local_item(self) -> None:
        self.assertEqual(self.answer("/nix/store/old-linux", ""), "rebuild natedev")

    def test_a_recent_mac_connect_failure_skips_the_mac_probe(self) -> None:
        commands: list[list[str]] = []

        def run(command: list[str]) -> str:
            commands.append(command)
            return "/nix/store/old-linux"

        down = peer_reach.NotReached("mac", "ssh: connect to host mac port 22: Connection timed out")
        paths = rebuild_row.ExpectedSystems("a" * 40, (), "/nix/store/main-system", "/nix/store/main-system")
        with patch.object(peer_reach, "recent_not_reached", return_value=down):
            self.assertEqual(rebuild_row.row(self.settings(), paths, run), "rebuild natedev")
        self.assertEqual([command[0] for command in commands], ["realpath"])

    def test_comment_only_commit_has_the_same_outpath(self) -> None:
        self.assertEqual(self.answer("/nix/store/unchanged", "/nix/store/unchanged", "/nix/store/unchanged"), "")

    def test_failed_or_invalid_eval_never_reports_a_rebuild(self) -> None:
        for invalid in ("", "error", "/run/current-system", "/nix/store/a\n/nix/store/b"):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.answer("/nix/store/old", "/nix/store/old", invalid), "")

    def test_settings_read_values_at_use(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            default = root / "statusline.conf"
            path = root / "explicit.conf"
            reads = root / "reads"
            text = ("rebuild.repo=/custom/repo\nrebuild.ref=custom\nrebuild.natedev=linux\n"
                    + "rebuild.mac=darwin\nrebuild.ssh=remote\nrebuild.interval=17\nrebuild.eval_timeout=41\nrebuild.eval_retry_seconds=301\n")
            _ = write_config_fixture(default, text.replace("interval=17", "interval=34"))
            _ = write_config_fixture(path, text, template="statusline")
            with patch.dict(os.environ, {"CONF_DIR": str(root)}), conf_reads.record_reads(reads):
                self.assertEqual(rebuild_row.RebuildSettings.read().interval, 34)
                settings = rebuild_row.RebuildSettings.read(path)
                self.assertEqual(settings, rebuild_row.RebuildSettings(Path("/custom/repo"), "custom", "linux", "darwin", "remote", 17, 41, 301))
                _ = write_config_fixture(path, "rebuild.interval=29\nrebuild.eval_timeout=73\nrebuild.eval_retry_seconds=503\n",
                                         template="statusline")
                self.assertEqual(rebuild_row.RebuildSettings.read(path).interval, 29)
                self.assertEqual(rebuild_row.RebuildSettings.read(path).eval_timeout, 73)
                self.assertEqual(rebuild_row.RebuildSettings.read(path).eval_retry_seconds, 503)
            self.assertIn("statusline", reads.read_text().splitlines())
            self.assertIn("explicit", reads.read_text().splitlines())

    def test_cache_stores_the_last_evaluation_and_clears_after_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "statusline.conf"
            cache = Path(directory) / "cache"
            _ = config.write_text("rebuild.repo=/test/nixos\nrebuild.ref=main\nrebuild.natedev=natedev\n"
                                  + f"rebuild.mac=MacBook-Pro\nrebuild.ssh=mac\nrebuild.interval=60\nrebuild.eval_timeout=120\nrebuild.eval_retry_seconds=600\nrebuild.cache={cache}\n", encoding="utf-8")
            commands: list[list[str]] = []
            evaluated: list[str] = []
            expected = {"natedev": "/nix/store/main-linux", "mac": "/nix/store/main-mac"}
            running = {"natedev": "/nix/store/old-linux", "mac": "/nix/store/old-mac"}

            def run(command: list[str], *, timeout: int = 30) -> str:
                commands.append(command)
                self.assertEqual(timeout, 120 if command[0] == "nix" else 30)
                if command[0] == "git":
                    return "a" * 40
                if command[0] == "nix":
                    machine = self.nix_machine(command, "a" * 40)
                    evaluated.append(machine)
                    return json.dumps(expected[machine])
                self.assertIn(command[0], ("realpath", "ssh"))
                return running["natedev" if command[0] == "realpath" else "mac"]

            rebuild_row.write(config, run)
            self.assertEqual(evaluated, ["natedev", "mac"])
            line, due, source, details = cache.read_text(encoding="utf-8").splitlines()
            self.assertEqual(line, "rebuild natedev, rebuild mac")
            self.assertGreater(int(due), time.time())
            self.assertEqual(source, str(config))
            self.assertEqual(rebuild_row.read(config).expected, rebuild_row.ExpectedSystems(
                "a" * 40, ("/test/nixos", "main", "natedev", "MacBook-Pro"), expected["natedev"], expected["mac"]))
            commands.clear()
            rebuild_row.write(config, run)
            self.assertEqual(commands, [])
            running.update(expected)
            _ = cache.write_text("\n0\n" + str(config) + "\n" + details + "\n", encoding="utf-8")
            rebuild_row.write(config, run)
            self.assertEqual(cache.read_text(encoding="utf-8").splitlines()[0], "")
            self.assertEqual(evaluated, ["natedev", "mac"])

    def test_running_system_probe_availability_survives_cache_round_trip(self) -> None:
        for failed in ("natedev", "mac", ""):
            with self.subTest(failed=failed), tempfile.TemporaryDirectory() as directory:
                config = Path(directory) / "statusline.conf"
                cache = Path(directory) / "cache"
                _ = config.write_text("rebuild.repo=/fixture/nixos\nrebuild.ref=main\nrebuild.natedev=natedev\n"
                    + "rebuild.mac=MacBook-Pro\nrebuild.ssh=mac\nrebuild.interval=60\nrebuild.eval_timeout=120\n"
                    + f"rebuild.eval_retry_seconds=600\nrebuild.cache={cache}\n", encoding="utf-8")
                commit = "a" * 40
                expected = {"natedev": "/nix/store/expected-linux", "mac": "/nix/store/expected-mac"}
                evaluated: list[str] = []

                def run(command: list[str], *, timeout: int = 30) -> str:
                    if command[0] == "git":
                        return commit
                    if command[0] == "nix":
                        self.assertEqual(timeout, 120)
                        machine = self.nix_machine(command, commit)
                        evaluated.append(machine)
                        return json.dumps(expected[machine])
                    self.assertIn(command[0], ("realpath", "ssh"))
                    machine = "mac" if command[0] == "ssh" else "natedev"
                    if machine == failed:
                        failure = subprocess.CompletedProcess(command, 255, "", "Fixture probe failure.")
                        with patch.object(subprocess, "run", return_value=failure):
                            return rebuild_row.command_output(command)
                    return expected[machine]

                rebuild_row.write(config, run)
                self.assertEqual(evaluated, ["natedev", "mac"])
                details = cast(dict[str, object], json.loads(cache.read_text().splitlines()[3]))
                self.assertEqual(details.get("running_system_probes"),
                                 {"natedev": failed != "natedev", "mac": failed != "mac"})
                answer = rebuild_row.read(config)
                self.assertEqual(answer.expected, rebuild_row.ExpectedSystems(
                    commit, ("/fixture/nixos", "main", "natedev", "MacBook-Pro"), expected["natedev"], expected["mac"]))
                self.assertEqual(answer.failure, rebuild_row.NoEvaluationFailure())
                for machine in rebuild_row.MACHINES:
                    outcome = (rebuild_row.RunningProbeOutcome.FAILED if machine == failed
                               else rebuild_row.RunningProbeOutcome.SUCCEEDED)
                    self.assertIs(answer.probes.outcome(machine), outcome)
                self.assertEqual(answer.row(), "")

    def test_changes_list_commits_after_each_switch_with_the_session_that_wrote_them(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config, cache, projects = root / "statusline.conf", root / "cache", root / ".claude" / "projects"
            (projects / "-etc-nixos").mkdir(parents=True)
            _ = config.write_text("rebuild.repo=/test/nixos\nrebuild.ref=main\nrebuild.natedev=natedev\n"
                                  + "rebuild.mac=MacBook-Pro\nrebuild.ssh=mac\nrebuild.interval=60\nrebuild.eval_timeout=120\n"
                                  + f"rebuild.eval_retry_seconds=600\nrebuild.cache={cache}\n"
                                  + "rebuild.generations=~/.local/state/rebuild/generations.log\n", encoding="utf-8")
            switched = {"natedev": "a" * 40, "mac": "b" * 40}
            # The running natedev system is the earlier switch, so a later switch to another system is not the base.
            def switch(path: str, generation: int, revision: str) -> str:
                return (f"/nix/store/{path}\nactivated 2026-11-19T13:00:00Z 100\n"
                        f"generation system-{generation}-link 2026-11-19T12:59:59Z 101\n--- generations ---\n"
                        f"2026-11-19T13:00:01Z switch system-{generation}-link {revision} /nix/store/{path}")

            logs = {"natedev": switch("x", 1, switched["natedev"] + "-dirty")
                               + f"\n2026-11-19T13:00:02Z switch system-2-link {'c' * 40} /nix/store/x",
                    "mac": switch("m", 9, switched["mac"])}
            commands: list[list[str]] = []
            mac_reachable = True

            def run(command: list[str], *, timeout: int = 30) -> str:
                commands.append(command)
                if command[0] == "sh":
                    self.assertIn("current=/run/current-system", command[2])
                    self.assertIn('realpath "$current"', command[2])
                    self.assertIn('cat "$running/configuration-revision"', command[2])
                    self.assertIn('tail -n 200 "$HOME"/.local/state/rebuild/generations.log', command[2])
                    return logs["natedev"]
                if command[0] == "ssh":
                    return logs["mac"] if mac_reachable else ""
                if command[0] == "rg":
                    self.assertEqual(timeout, 120)
                    self.assertIn('"type":"remote_session_change","url":"https://claude.ai/code/session_01Abc"', command)
                    return (f"{projects}/-etc-nixos/96b016bf.jsonl\n"
                            + f"{projects}/-etc-nixos/96b016bf/subagents/agent-1.jsonl")
                self.assertEqual(command[:4], ["git", "-C", "/test/nixos", "log"])
                base = command[-1].split("..")[0]
                self.assertIn(base, switched.values())
                return (f"{'d' * 40}\x1f2026-11-15T08:45:08-05:00\x1fmemory: THP defrag defer\x1f"
                        + "https://claude.ai/code/session_01Abc\n"
                        + f"{'e' * 40}\x1f2026-11-15T01:09:21-05:00\x1fby hand\x1f")

            with (patch("scripts.message.session_records.config_dirs", return_value=[root / ".claude"]),
                  patch.dict(os.environ, {"REBUILD_NEEDS_DIR": str(root / "needs")})):
                rebuild_row.write_changes(config, run)
                wrote = [rebuild_row.Change("d" * 40, "2026-11-15T08:45:08-05:00", "memory: THP defrag defer", "96b016bf"),
                         rebuild_row.Change("e" * 40, "2026-11-15T01:09:21-05:00", "by hand", "")]
                self.assertEqual(rebuild_row.read_changes(config), {"natedev": tuple(wrote), "mac": tuple(wrote)})
                self.assertEqual([command[-1] for command in commands if command[0] == "git"],
                                 [f"{'a' * 40}..main", f"{'b' * 40}..main"])
                self.assertEqual(sum(command[0] == "rg" for command in commands), 1)
                # A refresh with the same answers keeps both files and their stamps.
                cache = rebuild_row.cache_path(config)
                kept = [os.stat(path) for path in (rebuild_row.changes_path(cache), rebuild_row.sessions_path(cache))]
                rebuild_row.write_changes(config, run)
                self.assertEqual([(stat.st_ino, stat.st_mtime_ns) for stat in kept],
                                 [((now := os.stat(path)).st_ino, now.st_mtime_ns)
                                  for path in (rebuild_row.changes_path(cache), rebuild_row.sessions_path(cache))])
                commands.clear()
                mac_reachable = False
                switched["natedev"] = "c" * 40
                logs["natedev"] = switch("y", 2, switched["natedev"])
                rebuild_row.write_changes(config, run)
                # The session map is kept, and a Mac that does not answer keeps its last list.
                self.assertFalse(any(command[0] == "rg" for command in commands))
                self.assertEqual(rebuild_row.read_changes(config)["mac"], tuple(wrote))

    def test_read_command_prints_both_one_or_no_machines(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "statusline.conf"
            cache = Path(directory) / "custom-cache"
            _ = config.write_text(f"rebuild.cache={cache}\n", encoding="utf-8")
            for line, machines in (("rebuild natedev, rebuild mac", "natedev\nmac\n"),
                                   ("rebuild mac", "mac\n"), ("", "")):
                with self.subTest(line=line):
                    seed_rebuild_cache(Path(directory), config, line, cache=cache)
                    result = subprocess.run(
                        ["python3", str(PROGRAM.with_name("rebuild_row.py")), "read", "--config", str(config)],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, machines, ""))
                    self.assertEqual(rebuild_row.read(config).row(), line)

    def test_reader_hides_missing_or_invalid_answers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "statusline.conf"
            cache = Path(directory) / "cache"
            _ = config.write_text(f"rebuild.cache={cache}\n", encoding="utf-8")
            self.assertEqual(rebuild_row.read(config),
                             rebuild_row.RebuildAnswer((), True, needs=()))
            for text in ("invalid\n9999999999\n", "rebuild mac\ninvalid\n"):
                with self.subTest(text=text):
                    _ = cache.write_text(text, encoding="utf-8")
                    self.assertEqual(rebuild_row.read(config),
                                     rebuild_row.RebuildAnswer((), True, needs=()))

    def test_stale_cache_keeps_the_answer_for_the_reader_and_command(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "statusline.conf"
            cache = Path(directory) / "cache"
            _ = config.write_text(f"rebuild.cache={cache}\n", encoding="utf-8")
            seed_rebuild_cache(Path(directory), config, "rebuild natedev, rebuild mac", cache=cache)
            _ = cache.write_text(cache.read_text().replace("\n9999999999\n", "\n0\n"), encoding="utf-8")
            answer = rebuild_row.read(config)
            self.assertTrue(answer.refresh_due)
            self.assertEqual(answer.row(), "rebuild natedev, rebuild mac")
            result = subprocess.run(
                ["python3", str(PROGRAM.with_name("rebuild_row.py")), "read", "--config", str(config)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "natedev\nmac\n", ""))

    def test_refresh_evaluates_once_per_commit_and_checks_running_systems_each_time(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "statusline.conf"
            cache = Path(directory) / "cache"
            _ = config.write_text("rebuild.repo=/test/nixos\nrebuild.ref=main\nrebuild.natedev=natedev\n"
                                  + f"rebuild.mac=MacBook-Pro\nrebuild.ssh=mac\nrebuild.interval=60\nrebuild.eval_timeout=47\nrebuild.eval_retry_seconds=600\nrebuild.cache={cache}\n", encoding="utf-8")
            commands: list[list[str]] = []
            evaluated: list[str] = []
            commit = "a" * 40
            running = "/nix/store/old"

            def run(command: list[str], *, timeout: int = 30) -> str:
                commands.append(command)
                self.assertEqual(timeout, 47 if command[0] == "nix" else 30)
                if command[0] == "git":
                    self.assertEqual(command, ["git", "-C", "/test/nixos", "show", "-s", "--format=%H%x00%s",
                                               "--end-of-options", "main^{commit}"])
                    return commit + "\0Update the settings"
                if command[0] == "nix":
                    evaluated.append(self.nix_machine(command, commit))
                    return json.dumps("/nix/store/main")
                return running

            rebuild_row.write(config, run)
            self.assertEqual([command[0] for command in commands], ["git", "nix", "nix", "realpath", "ssh"])
            self.assertEqual(evaluated, ["natedev", "mac"])
            for changed in (False, True):
                with self.subTest(changed=changed):
                    lines = cache.read_text(encoding="utf-8").splitlines()
                    lines[1] = "0"
                    _ = cache.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    commands.clear()
                    evaluated.clear()
                    running = "/nix/store/main"
                    if changed:
                        commit = "b" * 40
                    rebuild_row.write(config, run)
                    self.assertEqual([command[0] for command in commands],
                                     ["git", "nix", "nix", "realpath", "ssh"] if changed else ["git", "realpath", "ssh"])
                    self.assertEqual(evaluated, ["natedev", "mac"] if changed else [])
                    self.assertEqual(rebuild_row.read(config).row(), "")

    def test_failed_eval_waits_for_a_retry_and_a_new_commit_bypasses_the_wait(self) -> None:
        for failure in ("timeout", "error", "empty natedev", "empty mac"):
            for changed in (False, True):
                with self.subTest(failure=failure, changed=changed), tempfile.TemporaryDirectory() as directory:
                    config = Path(directory) / "statusline.conf"
                    cache = Path(directory) / "cache"
                    _ = config.write_text("rebuild.repo=/test/nixos\nrebuild.ref=main\nrebuild.natedev=natedev\n"
                        + "rebuild.mac=MacBook-Pro\nrebuild.ssh=mac\nrebuild.interval=60\nrebuild.eval_timeout=59\n"
                        + f"rebuild.eval_retry_seconds=600\nrebuild.cache={cache}\n", encoding="utf-8")
                    machines = ("natedev", "mac")
                    failed = (failure.removeprefix("empty "),) if failure.startswith("empty ") else machines
                    confirmed = tuple(machine for machine in machines if machine not in failed)
                    evaluated: list[str] = []
                    evaluation_fails = True
                    commit = "a" * 40
                    now = 1000.0

                    def clock() -> float:
                        return now

                    def run(command: list[str], *, timeout: int = 30) -> str:
                        nonlocal now
                        if command[0] == "git":
                            return commit
                        if command[0] != "nix":
                            return "/nix/store/old"
                        machine = self.nix_machine(command, commit)
                        evaluated.append(machine)
                        self.assertEqual(timeout, 59)
                        if not evaluation_fails or machine not in failed:
                            return json.dumps("/nix/store/main")
                        now += timeout
                        if failure.startswith("empty "):
                            return json.dumps("")
                        effect = (subprocess.TimeoutExpired(command, timeout) if failure == "timeout"
                                  else subprocess.CompletedProcess(command, 1, "", "eval failed"))
                        with patch.object(subprocess, "run", side_effect=[effect]) as process:
                            output = rebuild_row.command_output(command, timeout=timeout)
                        self.assertEqual(process.call_args.kwargs["timeout"], 59)
                        return output

                    stale = rebuild_row.ExpectedSystems(
                        commit, ("/test/nixos", "main", "natedev", "MacBook-Pro"), "", "")
                    _ = cache.write_text("\n0\n" + str(config) + "\n" + stale.details() + "\n", encoding="utf-8")
                    rebuild_row.write(config, run, clock=clock)
                    self.assertEqual(evaluated, list(machines))
                    answer = rebuild_row.read(config, clock=clock)
                    self.assertIsInstance(answer.expected, rebuild_row.NoExpectedSystems)
                    failed_at = 1000 + 59 * len(failed)
                    self.assertEqual(answer.failure,
                                     rebuild_row.EvaluationFailure(commit, stale.source, failed_at, confirmed))
                    self.assertEqual(answer.row(), {
                        "empty natedev": "rebuild mac", "empty mac": "rebuild natedev"}.get(failure, ""))
                    # The cache records only the successful paths for this commit.
                    details = cast(dict[str, object], json.loads(cache.read_text().splitlines()[3]))
                    self.assertNotIn("natedev", details)
                    self.assertNotIn("mac", details)
                    self.assertEqual(tuple(answer.evaluated_system_paths), confirmed)
                    for elapsed in (60, 120, 539):
                        now = failed_at + elapsed
                        commit = "" if elapsed == 120 else "a" * 40
                        rebuild_row.write(config, run, clock=clock)
                        delayed = rebuild_row.read(config, clock=clock)
                        self.assertEqual(evaluated, list(machines))
                        self.assertEqual(delayed.row(), answer.row())
                        self.assertEqual(delayed.failure, answer.failure)
                    if changed:
                        commit = "b" * 40
                        now = failed_at + 599
                    else:
                        now = failed_at + 600
                    evaluation_fails = False
                    rebuild_row.write(config, run, clock=clock)
                    expected_evaluations = [*machines, *(machines if changed else failed)]
                    self.assertEqual(evaluated, expected_evaluations)
                    success = rebuild_row.read(config, clock=clock)
                    self.assertEqual(success.expected, rebuild_row.ExpectedSystems(
                        commit, stale.source, "/nix/store/main", "/nix/store/main"))
                    self.assertIsInstance(success.failure, rebuild_row.NoEvaluationFailure)
                    self.assertNotIn("failed_at", cache.read_text())
                    self.assertEqual(success.row(), "rebuild natedev, rebuild mac")
                    now += 60
                    rebuild_row.write(config, run, clock=clock)
                    self.assertEqual(evaluated, expected_evaluations)

    def test_open_needs_show_without_an_evaluation_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "statusline.conf"
            cache = Path(directory) / "cache"
            _ = config.write_text(f"rebuild.cache={cache}\n", encoding="utf-8")
            for machine in ("natedev", "mac"):
                with self.subTest(machine=machine):
                    need.add_need(machine, "a" * 40, "Apply the settings.", "fixture")
                    self.assertEqual(rebuild_row.read(config).row(), "rebuild natedev" if machine == "natedev"
                                     else "rebuild natedev, rebuild mac")
            seed_rebuild_cache(Path(directory), config, "rebuild mac", cache=cache)
            self.assertEqual(rebuild_row.read(config).row(), "rebuild natedev, rebuild mac")
            for path in need.needs_folder().glob("*.json"):
                path.unlink()
            self.assertEqual(rebuild_row.read(config).row(), "rebuild mac")
            for error in (PermissionError("fixture denied"), json.JSONDecodeError("fixture JSON", "", 0),
                          KeyError("created_at"), TypeError("fixture record")):
                with self.subTest(need_error=type(error).__name__), patch.object(need, "read_needs", side_effect=error):
                    answer = rebuild_row.read(config)
                    self.assertEqual(answer.row(), "rebuild mac")

    def test_shell_reads_a_fresh_cache_without_running_the_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            cache = home / "fixture-rebuild-cache"
            runtime = home / "statusline-runtime"
            command = fixture_command(runtime, rebuild_cache=str(cache))
            seed_rebuild_cache(home, runtime / "config/statusline.conf", "rebuild natedev", cache=cache)
            staff_file = home / "staff.json"
            _ = staff_file.write_text(staff_text(), encoding="utf-8")
            built = cache.stat().st_mtime_ns
            for source in ("ready", "actions", "needs"):
                actions = fixture_actions(home)
                if source == "actions":
                    actions = actions.with_name("malformed-actions")
                    actions.mkdir(parents=True)
                    depth = 100_000
                    _ = (actions / "action.json").write_text("[" * depth + "]" * depth, encoding="utf-8")
                    with self.assertRaises(RecursionError):
                        _ = ActionStore(actions).list()
                elif source == "needs":
                    folder = home / ".local/state/rebuild/needs"
                    (folder / "unreadable.json").mkdir(parents=True)
                    with patch.dict(os.environ, {"REBUILD_NEEDS_DIR": str(folder)}):
                        need.add_need("mac", "a" * 40, "Apply settings.", "fixture")
                    _ = ActionStore(actions).add(title="Check the build", command="check", machine="mac",
                                                 cwd="/fixture", requested_by="fixture", reason="Read the result.",
                                                 waits="Build", concerns="fixture", dedupe_key="check")
                for shell in SHELLS:
                    with self.subTest(shell=shell, source=source):
                        # A Codex footer waits for the read when there are no rows.
                        shared_rows(home).unlink(missing_ok=True)
                        result = subprocess.run([shell, "-c", command], input="{}", capture_output=True, text=True,
                                                check=True, env={**SHELL_ENVIRONMENT, "HOME": directory,
                                                                 "FOR_YOU_ACTIONS_DIR": str(actions),
                                                                 "PATH": os.environ["PATH"],
                                                                 "STATUSLINE_CODEX_HOME": str(home / ".codex"),
                                                                 "STAFF_FILE": str(staff_file)}, cwd=home)
                        self.assertEqual(ANSI.sub("", result.stdout).splitlines()[1:], ["~/.codex"])
                        self.assertEqual(result.stderr, "")
                        self.assertEqual(cache.stat().st_mtime_ns, built)



class FooterRefreshTests(unittest.TestCase):
    """L5670: a slow or failed render never holds the Codex reply or removes the last good footer."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.footers: codex_footer.FooterRefresh = codex_footer.FooterRefresh(self.render)
        self.released: Event = Event()
        self.failures: int = 0

    @override
    def setUp(self) -> None:
        self.addCleanup(self.released.set)
        waits = codex_footer.Waits(reply=0.05, first=0.5, retry=0.2)
        _ = self.enterContext(patch.object(codex_footer, "reply_waits", return_value=waits))

    def render(self, state: dict[str, object]) -> dict[str, object]:
        """Give one footer for each thread and usage; a stalled state waits for the test to release it.

        List 5880: the background thread can outlive its test, so it holds this render and never the real one.
        """
        if state.get("stall"):
            _ = self.released.wait(10)
        if self.failures:
            self.failures -= 1
            raise codex_footer.RenderFailed(1)
        thread = cast(dict[str, object], state["thread"])
        return {"type": "text", "children": [f"{thread['id']} {state.get('usage')}"]}

    @staticmethod
    def state(thread: str, usage: int, *, stall: bool = False) -> dict[str, object]:
        return {"thread": {"id": thread}, "usage": usage, "stall": stall}

    def timed_read(self, state: dict[str, object]) -> tuple[object, float]:
        start = time.monotonic()
        tree = self.footers.read(state)
        return cast(list[object], tree["children"])[0], time.monotonic() - start

    def eventually(self, state: dict[str, object], shown: str) -> None:
        """Read again, as Codex does, until the footer shows the new text."""
        deadline = time.monotonic() + 5
        while self.timed_read(state)[0] != shown:
            self.assertLess(time.monotonic(), deadline, shown)

    def test_a_stalled_render_gives_the_last_good_footer_at_once_and_recovers(self) -> None:
        self.assertEqual(self.timed_read(self.state("one", 1))[0], "one 1")
        shown, seconds = self.timed_read(self.state("one", 2, stall=True))
        self.assertEqual(shown, "one 1")
        self.assertLess(seconds, 0.4)
        self.released.set()
        self.eventually(self.state("one", 2), "one 2")

    def test_a_cold_start_waits_for_the_first_footer_only_up_to_the_first_wait(self) -> None:
        self.assertEqual(self.timed_read(self.state("one", 1))[0], "one 1")
        cold = codex_footer.FooterRefresh(self.render)
        with patch.object(self, "footers", cold):
            shown, seconds = self.timed_read(self.state("two", 1, stall=True))
            self.assertEqual(shown, "Status line unavailable")
            self.assertLess(seconds, 1)
            self.released.set()
            self.eventually(self.state("two", 1), "two 1")

    def test_a_failed_render_keeps_the_last_good_footer_and_retries_after_the_delay(self) -> None:
        self.assertEqual(self.timed_read(self.state("one", 1))[0], "one 1")
        self.failures = 1
        self.assertEqual(self.timed_read(self.state("one", 2))[0], "one 1")
        self.eventually(self.state("one", 2), "one 2")

    def test_a_footer_older_than_its_minute_ends_its_first_row_with_a_gray_age(self) -> None:
        row: dict[str, object] = {"type": "text", "props": {"preserveWhitespace": True}, "children": ["code-on"]}
        tree: dict[str, object] = {"type": "col", "props": {"gap": 0}, "children": [row, "second row"]}
        self.assertIs(codex_footer.aged(tree, 59), tree)
        mark = {"type": "text", "props": {"color": codex_footer.AGE_COLOR}, "children": [" | 3 min old"]}
        self.assertEqual(codex_footer.aged(tree, 200), {"type": "col", "props": {"gap": 0}, "children": [
            {"type": "text", "props": {"preserveWhitespace": True}, "children": ["code-on", mark]}, "second row"]})
        self.assertEqual(row["children"], ["code-on"])
        self.assertEqual(codex_footer.age_text(2 * 3600 + 5), "2 h old")
        # A stalled render gives the old footer with its age.
        reader = codex_footer.footer_reader(codex_footer.footer_payload(self.state("one", 1)))
        self.footers.good = (reader, tree, time.monotonic() - 200)
        self.footers.retry_at = time.monotonic() + 10
        self.assertEqual(self.footers.read(self.state("one", 2, stall=True)), codex_footer.aged(tree, 200))

    def test_a_new_thread_never_shows_the_footer_of_the_previous_thread(self) -> None:
        self.assertEqual(self.timed_read(self.state("one", 1))[0], "one 1")
        shown, _ = self.timed_read(self.state("two", 1, stall=True))
        self.assertEqual(shown, "Status line unavailable")
        self.released.set()
        self.eventually(self.state("two", 1), "two 1")



class StatusLineRunTests(unittest.TestCase):
    """List 2924: the provider runs statusline.sh without the subprocess module."""

    def run_shell(self, script: str, timeout: int = 5) -> codex_footer.Finished:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = (folder / "statusline.sh").write_text(script, encoding="utf-8")
        with (patch.object(codex_footer, "STATUSLINE", str(folder)),
              patch.object(codex_footer, "render_timeout", return_value=timeout)):
            return codex_footer.run_status_line(str(folder), {"PATH": os.environ["PATH"]}, "payload")

    def test_the_shell_reads_the_payload_in_the_folder(self) -> None:
        result = self.run_shell('read -r line; echo "$line $(basename "$PWD")"; echo note >&2; exit 3')
        self.assertEqual(result.returncode, 3)
        self.assertRegex(result.stdout, r"^payload tmp\w+\n$")

    def test_a_shell_past_its_time_limit_stops(self) -> None:
        start = time.monotonic()
        with self.assertRaises(codex_footer.RenderFailed):
            _ = self.run_shell("exec sleep 30", timeout=1)
        self.assertLess(time.monotonic() - start, 5)


if __name__ == "__main__":
    _ = unittest.main()
