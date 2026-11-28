"""Tests for statusline.sh and statusline.jq: the role, the usage line, its reset times, and their zone."""
from __future__ import annotations

from scripts.console_text.test_support import accepting_console_text
from scripts.lib.checkout_test_support import copy_runtime
from scripts.lint.memory_test_support import write_config_fixture

import fcntl
import json
import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from pathlib import Path
from collections.abc import Callable, Iterator
from typing import ClassVar, NotRequired, TextIO, TypedDict, cast, final, override
from unittest.mock import ANY, Mock, patch
from zoneinfo import ZoneInfo

from scripts.accounts import accounts, new_account
from scripts.direct import recorder_state
from scripts.for_you.action import ActionStore
from scripts.hooks import showrunner_footer
from scripts.lib import conf, file_lock
from scripts.lib.py_floor_test_support import seed_interpreter_cache
from scripts.lib.shell_test_support import fixture_zsh_environment
from scripts.production import footer_counts, investigation, session_labels, staff
from scripts.production.issues import ALL_FIELDS, Issue
from scripts.rebuild import need
from scripts.hooks import review_hold_delivery
from scripts.message import review_hold
from scripts.review_links import for_you, new_item_dialog
from scripts.agents import remote
from scripts.review_links.test_for_you import comparison_cache_details, manifest_record_path, write_comparison_fixture
from scripts.statusline import adhoc_items, assignment, counts_row, rebuild_row
from scripts.herdr.missing_binary import MISSING_HERDR_BIN

PROGRAM = Path(__file__).with_name("statusline.jq")
CONSOLE_HOST_SHELL = "export STATUSLINE_SYSTEM=Linux; "
USER_ZONE = ZoneInfo("America/New_York")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
SHELL_ENVIRONMENT = fixture_zsh_environment()
SHELLS = ("/bin/sh", "zsh") if shutil.which("zsh") else ("/bin/sh",)
# Where NixOS's glibc finds zone files; Claude Code's environment carries it.
ZONE_FILES = {"TZDIR": os.environ["TZDIR"]} if "TZDIR" in os.environ else {}


def fixture_actions(home: Path) -> Path:
    """Return the private action store for one test."""
    return home / ".local/state/for-you/actions"


def fixture_account_label(label: str, configuration: Path) -> str:
    """Read the expected account color from the private file."""
    key = f"account.{label}"
    colors = conf.read(configuration).values()
    if key not in colors:
        return label
    color = colors[key]
    if re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        rgb = ";".join(str(int(color[index:index + 2], 16)) for index in (1, 3, 5))
        return f"\x1b[38;2;{rgb}m{label}\x1b[0m"
    codes = {name: str(30 + index) for index, name in enumerate(
        ("black", "red", "green", "yellow", "blue", "magenta", "cyan", "white"))}
    codes.update({f"bright-{name}": str(90 + index) for index, name in enumerate(
        ("black", "red", "green", "yellow", "blue", "magenta", "cyan", "white"))})
    codes.update({"orange": "38;5;208", "purple": "38;5;141", "pink": "38;5;211",
                  "teal": "38;5;30", "brown": "38;5;137", "mauve": "38;5;139"})
    return f"\x1b[{codes[colors[key]]}m{label}\x1b[0m"


def fixture_colors(path: Path) -> Path:
    """Write the colors and thresholds that these tests assert."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(
        "role.showrunner=purple\nrole.unit-director=yellow\nrole.worker=#ff04a3\n"
        + "role.producer=#90fe42\nrole.astra-designer=mauve\nrole.astra-reviewer=bright-green\n"
        + "account.claude1=#53d5fd\naccount.claude2=#cd54f2\naccount.claude3=#ffc800\n"
        + "account.claude4=#ff8700\naccount.claude5=#19d772\naccount.codex1=#ff1261\naccount.codex2=#4bf331\n"
        + "counts.questions=bright-red\ncounts.proposals=purple\ncounts.adhoc_items=pink\n"
        + "counts.changes=bright-cyan\ncounts.efficiency=bright-green\n"
        + "level.ok=bright-green\nlevel.warn=bright-yellow\nlevel.alarm=bright-red\n"
        + "tokens.warn=80\ntokens.alarm=90\nleft.warn=10\nleft.alarm=5\n", encoding="utf-8")
    return path


def fixture_rebuild_settings(cache: str) -> str:
    return (
        f"rebuild.cache={cache}\nrebuild.repo=/etc/nixos\nrebuild.ref=main\n"
        + "rebuild.natedev=natedev\nrebuild.mac=MacBook-Pro\nrebuild.ssh=mac\n"
        + "rebuild.interval=60\nrebuild.eval_timeout=120\nrebuild.eval_retry_seconds=600\n"
        + "rebuild.cwd.natedev=/etc/nixos\nrebuild.cwd.mac=~/nixos\n"
        + "rebuild.generations=~/.local/state/rebuild/generations.log\n")


def fixture_command(root: Path, *, rebuild_cache: str = "~/.local/state/showrunner/rebuilds") -> str:
    """Use private settings for the shell and its assignment process."""
    folder = root / "scripts/statusline"
    folder.mkdir(parents=True, exist_ok=True)
    configuration = fixture_colors(root / "config/statusline.conf")
    with configuration.open("a", encoding="utf-8") as settings:
        _ = settings.write("# whole: 1..\ncounts.retry_seconds=7\n" + fixture_rebuild_settings(rebuild_cache))
    _ = configuration.with_name("user_zone.conf").write_text(f"zone={USER_ZONE.key}\n", encoding="utf-8")
    for name in ("statusline.sh", "statusline.jq", "assignment.py", "rebuild_row.py"):
        _ = shutil.copyfile(PROGRAM.parent / name, folder / name)
    for source in PROGRAM.parent.iterdir():
        target = folder / source.name
        if source.suffix == ".py" and not target.exists():
            target.symlink_to(source)
    for source in PROGRAM.parent.parent.iterdir():
        target = folder.parent / source.name
        if source.name != "statusline" and not target.exists():
            target.symlink_to(source, target_is_directory=source.is_dir())
    return f'statusline="{folder}"; . "$statusline/statusline.sh"'


def status_lines(*inputs: object, labels: Path | None = None, account: str = "claude1",
                 colors: Path | str = "",
                 counts: str = "", rebuild: str = "", adhoc: str = "", staff_text: str = "", **marks: str) -> list[str]:
    """Run statusline.jq once over every input and return its output lines.

    `colors` is a file path or temporary config text; empty text omits the argument.
    """
    record = assignment.staff_record(staff_text)
    label, role = assignment.assignment(record, str(cast(dict[str, object], inputs[0]).get("session_id", "")) if isinstance(inputs[0], dict) else "")
    branch = assignment.current_branch(cast(dict[str, object], inputs[0]), "/tmp") if role == "unit-director" else ""
    stdin = "\n".join(json.dumps(each) for each in inputs)
    stored = [] if labels is None else ["--slurpfile", "labels", str(labels)]
    parent = ["--arg", "assignment", label, "--arg", "role", role, "--arg", "counts", counts,
              "--arg", "rebuild", rebuild, "--arg", "adhoc", adhoc, "--arg", "branch", branch,
              "--arg", "for_you", marks.pop("for_you", "")]
    with tempfile.TemporaryDirectory() as directory:
        configured: list[str] = []
        if colors:
            path = colors if isinstance(colors, Path) else Path(directory) / "statusline.conf"
            if isinstance(colors, str):
                _ = path.write_text(colors, encoding="utf-8")
            configured = ["--rawfile", "colors", str(path)]
        result = subprocess.run(
            ["jq", "-r", "--arg", "pwd", "/tmp", "--arg", "account", account,
             *stored, *parent, *configured, "-f", str(PROGRAM)],
            input=stdin, capture_output=True, text=True, check=True,
            env={**SHELL_ENVIRONMENT, "PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "TZ": USER_ZONE.key, **ZONE_FILES, **marks},
        )
    return result.stdout.splitlines()


def seed_rebuild_cache(home: Path, configuration: Path, row: str = "", *, cache: Path | None = None) -> None:
    """Keep shell tests on temporary answers without calling Nix or SSH."""
    seed_interpreter_cache(home / ".cache")
    cache = cache if cache is not None else home / ".local/state/showrunner/rebuilds"
    cache.parent.mkdir(parents=True, exist_ok=True)
    expected = rebuild_row.ExpectedSystems("a" * 40, ("/etc/nixos", "main", "natedev", "MacBook-Pro"),
                                           "/nix/store/fixture-linux", "/nix/store/fixture-mac")
    observed = {machine: f"/nix/store/older-{machine}" if f"rebuild {machine}" in row else expected.path_for(machine)
                for machine in rebuild_row.MACHINES}
    metadata = comparison_cache_details(expected, observed, rebuild_row.RunningSystemProbes(True, True))
    write_comparison_fixture(cache, row, metadata, source=str(configuration))



OWNER = staff.StaffRow(staff.StaffId("9c5e3298-b8da-5d9d-9a8f-1a023259fefd"), "showrunner", "show", staff.StaffRoot(), current_session=staff.StaffId("9c5e3298-b8da-5d9d-9a8f-1a023259fefd"))
UNIT = staff.StaffRow(staff.StaffId("d9962532-4f02-5126-b86a-08c69f70031c"), "unit", "trunk", staff.ReportsTo(OWNER.id), current_session=staff.StaffId("d9962532-4f02-5126-b86a-08c69f70031c"), unit_type=staff.UnitDetails("direct"))
WORKER = staff.StaffRow(staff.StaffId("d78dc003-79c1-56d5-a006-8568ea72bd81"), "worker", "impl", staff.ReportsTo(UNIT.id), current_session=staff.StaffId("d78dc003-79c1-56d5-a006-8568ea72bd81"))
PRODUCER = staff.StaffRow(staff.StaffId("01a18dbb-0000-7000-8000-00000000c0de"), "producer", "morty", staff.StaffRoot(), current_session=staff.StaffId("c27e8199-0000-4000-8000-0000000c1a0d"))


def staff_text(*rows: staff.StaffRow) -> str:
    """The staff writer's own row serialization, shared by jq and shell tests."""
    return json.dumps({"schema": 1, "rows": [row.to_json() for row in rows]})


class ContextWindow(TypedDict, total=False):
    total_input_tokens: int
    context_window_size: int


class ContextInput(TypedDict):
    context_window: ContextWindow


class ShowrunnerRecord(TypedDict):
    sessionId: str
    name: NotRequired[str]


class ConfiguredShellTests(unittest.TestCase):
    """Share a private shell runtime across each test class."""
    runtime: ClassVar[Path] = Path()
    shell_command: ClassVar[str] = ""

    @classmethod
    @override
    def setUpClass(cls) -> None:
        cls.runtime = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.shell_command = CONSOLE_HOST_SHELL + fixture_command(cls.runtime)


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

    def test_direct_jq_colors_the_entire_staff_assignment(self) -> None:
        line = status_lines({"session_id": UNIT.id}, colors=self.colors, staff_text=staff_text(OWNER, UNIT))[0]
        self.assertEqual(line.split(" | ")[0], "\x1b[33mtrunk unit for show\x1b[0m")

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
            (folder / ".git").mkdir(parents=True)
            _ = (folder / ".git/HEAD").write_text("ref: refs/heads/cables\n", encoding="utf-8")
            lines = status_lines({**payload, "session_id": UNIT.id, "workspace": {"current_dir": str(folder)}},
                                 staff_text=staff_text(
                                     staff.StaffRow(OWNER.id, "showrunner", "hana", staff.StaffRoot(), current_session=OWNER.id),
                                     staff.StaffRow(UNIT.id, "unit", "cables", staff.ReportsTo(OWNER.id), current_session=UNIT.id, unit_type=staff.UnitDetails("direct"))), STAFF_ID=UNIT.id)
            self.assertEqual(lines[0], "cables unit for hana | ~/rust/hana_catalyst_cables | cables")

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

    def test_fixture_account_colors_and_unknown_label(self) -> None:
        for account, code in (
            ("claude1", "38;2;83;213;253"), ("claude2", "38;2;205;84;242"),
            ("claude3", "38;2;255;200;0"), ("claude4", "38;2;255;135;0"),
            ("codex1", "38;2;255;18;97"), ("codex2", "38;2;75;243;49"),
            ("claude5", "38;2;25;215;114"),
        ):
            with self.subTest(account=account):
                self.assertEqual(status_lines({}, account=account, colors=self.colors)[1].split(" | ")[0],
                                 f"\x1b[{code}m{account}\x1b[0m")
        self.assertEqual(status_lines({}, account="claude99", colors=self.colors)[1].split(" | ")[0], "claude99")

    def test_unassigned_stays_uncolored_without_its_role_color(self) -> None:
        line = status_lines({}, colors="role.showrunner=purple\n")[0]
        self.assertEqual(line.split(" | ")[0], "unassigned")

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

    def test_named_extended_colors_render_their_256_color_codes(self) -> None:
        for color, code in (("orange", 208), ("purple", 141), ("pink", 211), ("teal", 30), ("brown", 137),
                            ("mauve", 139)):
            with self.subTest(color=color):
                field = status_lines({}, colors=f"account.claude1={color}\n")[1].split(" | ")[0]
                self.assertEqual(field, f"\x1b[38;5;{code}mclaude1\x1b[0m")

    def test_fixture_roles_and_accounts_use_hues_and_accounts_have_distinct_colors(self) -> None:
        overrides: list[str] = []
        for index, key in enumerate(conf.read(self.colors).values()):
            if key.startswith(("account.", "role.")):
                overrides.append(f"{key}=#{index + 1:02x}8050")
        _ = self.colors.write_text("\n".join(overrides) + "\n", encoding="utf-8")
        accounts: list[str] = []
        for key, value in conf.read(self.colors).values().items():
            if not key.startswith(("account.", "role.")):
                continue
            color = value.lower()
            with self.subTest(key=key):
                self.assertNotIn(color, ("white", "bright-white", "black", "bright-black"))
                if color.startswith("#"):
                    self.assertRegex(color, r"^#[0-9a-f]{6}$")
                    channels = tuple(int(color[index:index + 2], 16) for index in (1, 3, 5))
                    self.assertGreater(max(channels), min(channels))
            if key.strip().startswith("account."):
                accounts.append(color)
        self.assertEqual(len(set(accounts)), len(accounts))

    def test_every_new_account_palette_color_is_renderable_by_the_status_line(self) -> None:
        for color in new_account.STATUSLINE_PALETTE:
            with self.subTest(color=color):
                field = status_lines({}, colors=f"account.claude1={color}\n")[1].split(" | ")[0]
                self.assertRegex(field, r"^\x1b\[[0-9;]+mclaude1\x1b\[0m$")

    def test_fixture_color_values_are_renderable(self) -> None:
        for key, value in conf.read(self.colors).values().items():
            if not key.startswith(("role.", "account.", "level.", "counts.")) or key == "counts.retry_seconds":
                continue
            with self.subTest(key=key):
                field = status_lines({}, colors=f"account.claude1={value}\n")[1].split(" | ")[0]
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

    def test_colors_wrap_only_the_fields_and_preserve_both_plain_lines(self) -> None:
        reset = int(datetime(2026, 12, 3, 12, tzinfo=timezone.utc).timestamp())
        payload = {**limits({"used_percentage": 91, "resets_at": reset}, {"used_percentage": 95, "resets_at": reset}),
                   "session_id": OWNER.id, "workspace": {"current_dir": "/tmp/project"},
                   "model": {"display_name": "Opus"}, "effort": {"level": "high"},
                   "context_window": ContextWindow(total_input_tokens=80_000, context_window_size=100_000)}
        plain = status_lines(payload, staff_text=staff_text(OWNER), STAFF_ID=OWNER.id)
        colored = status_lines(payload, staff_text=staff_text(OWNER), STAFF_ID=OWNER.id, colors=self.colors)
        self.assertEqual([ANSI.sub("", line) for line in colored], plain)
        self.assertEqual(colored, [
            "\x1b[38;5;141mshow showrunner\x1b[0m | /tmp/project",
            "\x1b[38;2;83;213;253mclaude1\x1b[0m | Opus high | \x1b[93m80,000\x1b[0m | 5-hour \x1b[93m9% left\x1b[0m until 07:00 EST | weekly \x1b[91m5% left\x1b[0m until Thu 07:00 EST",
        ])

    def test_the_counts_row_colors_each_part_by_its_type_and_keeps_the_number_bold(self) -> None:
        row = "sid Review: 1 question, 2 changes, 130 efficiency, 2 proposals"
        line = status_lines({"session_id": "sid"}, colors=self.colors, counts=row)[-1]
        self.assertEqual(line, "Review: \x1b[91m\x1b[1m1\x1b[22m question\x1b[0m, "
                         + "\x1b[96m\x1b[1m2\x1b[22m changes\x1b[0m, "
                         + "\x1b[92m\x1b[1m130\x1b[22m efficiency\x1b[0m, "
                         + "\x1b[38;5;141m\x1b[1m2\x1b[22m proposals\x1b[0m")

    def test_a_counts_type_without_a_color_key_keeps_only_its_bold_number(self) -> None:
        row = "sid Review: 2 questions, 1 change, 1 proposal"
        line = status_lines({"session_id": "sid"}, colors="counts.questions=bright-red\n", counts=row)[-1]
        self.assertEqual(line, "Review: \x1b[91m\x1b[1m2\x1b[22m questions\x1b[0m, "
                         + "\x1b[1m1\x1b[22m change, \x1b[1m1\x1b[22m proposal")

    def test_adhoc_items_come_first_with_pink_text_and_a_bold_number_in_every_role(self) -> None:
        for identity in (OWNER.id, UNIT.id, "unassigned-session"):
            for text in ("3 adhoc items", "1 adhoc item"):
                with self.subTest(session=identity, adhoc=text):
                    line = status_lines(
                        {"session_id": identity}, colors=self.colors, adhoc=text,
                        counts=f"{identity} Review: 1 question, 2 changes, 130 efficiency",
                        staff_text=staff_text(OWNER, UNIT),
                    )[-1]
                    count, words = text.split(" ", 1)
                    self.assertEqual(line, f"Review: \x1b[38;5;211m\x1b[1m{count}\x1b[22m {words}\x1b[0m, "
                                     + "\x1b[91m\x1b[1m1\x1b[22m question\x1b[0m, "
                                     + "\x1b[96m\x1b[1m2\x1b[22m changes\x1b[0m, "
                                     + "\x1b[92m\x1b[1m130\x1b[22m efficiency\x1b[0m")


    def test_fixture_color_config_parses(self) -> None:
        self.assertTrue(conf.read(self.colors).values())

    def test_account_palette_has_distinct_hues(self) -> None:
        eligible = [color for color in new_account.STATUSLINE_PALETTE
                    if color not in new_account.STATUSLINE_EXCLUDED_COLORS]
        colors = [accounts.account_color(color) for color in eligible]
        self.assertTrue(all(isinstance(color, accounts.AccountColor) for color in colors))
        visible = [color.css for color in colors if isinstance(color, accounts.AccountColor)]
        self.assertEqual(len(visible), len(set(visible)))
        self.assertTrue({"white", "bright-white", "black", "bright-black"}.issubset(new_account.STATUSLINE_EXCLUDED_COLORS))
        for color in eligible:
            self.assertNotIn(color, ("white", "bright-white", "black", "bright-black"))


class ForYouStatusTests(unittest.TestCase):
    def test_global_count_uses_the_shared_reader_and_refuses_incomplete_sources(self) -> None:
        row = for_you.ForYouRow("action/fixture", "action", "Restore access", "github-warmup", "mac",
                                "/fixture", "sdlc", "Login", "Release", "", "open", "manual", "")
        for rows, failures, expected in (((row,), (), "1"), ((), (), "0"),
                                          ((row,), (for_you.UnavailableSource("fixture", "Failed."),), "unavailable")):
            with self.subTest(expected=expected), patch.object(for_you, "read", return_value=for_you.ForYouSnapshot(rows, failures)) as read:
                self.assertEqual(for_you.global_action_count(), expected)
                self.assertEqual(read.call_count, 1)
        with patch.object(for_you, "read", side_effect=OSError("Fixture read failed.")):
            self.assertEqual(for_you.global_action_count(), "unavailable")

    def test_mac_default_uses_the_console_peers_tailscale_address(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _ = write_config_fixture(root / "console.conf", "for_you.host=fixture-console\n")
            _ = write_config_fixture(root / "review_links.conf", "server_port=8765\n")
            response = Mock(status=200, read=Mock(return_value=b'{"available":true,"count":3}'))
            connection = Mock(getresponse=Mock(return_value=response))
            with (patch.dict(os.environ, {"CONF_DIR": directory}, clear=True),
                  patch.object(subprocess, "check_output", return_value="100.64.0.42\n") as address,
                  patch.object(for_you, "HTTPConnection", return_value=connection) as connect):
                self.assertEqual(for_you.console_action_count(), "3")
                connect.assert_called_once_with("100.64.0.42", 8765, timeout=2)
                address.assert_called_once_with(
                    ["tailscale", "ip", "-4", "fixture-console"], text=True, stderr=subprocess.DEVNULL, timeout=2)

    def test_mac_shell_reads_the_console_count_without_local_actions(self) -> None:
        requests: list[str] = []
        payload: dict[str, object] = {"available": True, "count": 3, "other_count": 2,
                                      "rebuild_machines": ["mac"],
                                      "rebuild_reasons": {"mac": "Update the editor +2"}}

        class ConsoleHost(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                requests.append(self.path)
                self.send_response(200)
                self.end_headers()
                reply = dict(payload)
                if self.path == "/console/for-you.json":
                    reply["entries"] = [{"command": "x" * 70000}]
                _ = self.wfile.write(json.dumps(reply).encode())

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            tools = home / "bin"
            tools.mkdir()
            git = tools / "git"
            _ = git.write_text("#!/bin/sh\nexit 1\n")
            git.chmod(0o755)
            tailscale = tools / "tailscale"
            _ = tailscale.write_text(
                '#!/bin/sh\n[ "$*" = "ip -4 fixture-console" ] || exit 1\necho 127.0.0.1\n')
            tailscale.chmod(0o755)
            config = home / "config"
            command = fixture_command(home)
            seed_rebuild_cache(home, config / "statusline.conf")
            _ = write_config_fixture(config / "console.conf", "for_you.host=fixture-console\n")
            with ThreadingHTTPServer(("127.0.0.1", 0), ConsoleHost) as server:
                _ = write_config_fixture(config / "review_links.conf", f"server_port={server.server_port}\n")
                env = {**SHELL_ENVIRONMENT, "HOME": directory, "CONF_DIR": str(config), "STATUSLINE_SYSTEM": "Darwin",
                       "FOR_YOU_ACTIONS_DIR": str(fixture_actions(home)),
                       "PATH": str(tools) + os.pathsep + os.environ["PATH"]}
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    result = subprocess.run(["/bin/sh", "-c", command], input="{}", capture_output=True,
                                            text=True, check=True, env=env, cwd=home)
                    del payload["rebuild_reasons"]
                    legacy = subprocess.run(["/bin/sh", "-c", command], input="{}", capture_output=True,
                                            text=True, check=True, env=env, cwd=home)
                finally:
                    server.shutdown()
                    thread.join()
            unavailable = subprocess.run(["/bin/sh", "-c", command], input="{}", capture_output=True,
                                         text=True, check=True, env=env, cwd=home)
            self.assertEqual(ANSI.sub("", result.stdout).splitlines()[-1],
                             "For you: rebuild mac: Update the editor +2, 2 actions", result.stderr)
            self.assertEqual(ANSI.sub("", legacy.stdout).splitlines()[-1],
                             "For you: rebuild mac: reason not read, 2 actions", legacy.stderr)
            self.assertEqual(requests, ["/console/for-you.json?view=count"] * 2)
            self.assertEqual(unavailable.stdout.splitlines()[-1], "For you: Unavailable")
            self.assertFalse((home / ".local/state/for-you").exists())

    def test_mac_refreshes_a_cache_that_expires_during_the_console_request(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "statusline.conf"
            cache = root / "rebuild-cache"
            _ = config.write_text(f"rebuild.cache={cache}\n", encoding="utf-8")
            seed_rebuild_cache(root, config, cache=cache)
            saved = cache.read_text(encoding="utf-8")

            def read_console_actions() -> for_you.StatusLineActions:
                _ = cache.write_text(saved.replace("\n9999999999\n", "\n0\n"), encoding="utf-8")
                return for_you.StatusLineActions(other_count=3)

            with (patch.dict(os.environ, {"HOME": directory, "STAFF_FILE": os.devnull,
                                         "SHOWRUNNER_STATE_DIR": str(root / "showrunner-state"),
                                         "STATUSLINE_SYSTEM": "Darwin",
                                         "REBUILD_NEEDS_DIR": str(root / "needs")}),
                  patch.object(sys, "argv", ["assignment.py", "-r"]),
                  patch.object(sys, "stdin", io.StringIO("{}")),
                  patch.object(rebuild_row, "DEFAULT_CONFIG", config),
                  patch.object(for_you, "console_status_line_actions", side_effect=read_console_actions) as request,
                  patch.object(subprocess, "Popen") as refresh,
                  patch.object(os, "execvp") as render):
                assignment.main()
            request.assert_called_once_with()
            refresh.assert_called_once()
            self.assertEqual(refresh.call_args.args[0][-3:], ["refresh", "--config", str(config)])
            render.assert_called_once()
            arguments = cast(list[str], render.call_args.args[1])
            self.assertEqual(arguments[arguments.index("for_you") + 1], "3")

    def test_linux_rejects_a_cache_that_expires_during_the_action_store_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "statusline.conf"
            cache = root / "rebuild-cache"
            _ = config.write_text(fixture_rebuild_settings(str(cache)), encoding="utf-8")
            environment = {"HOME": directory, "STAFF_FILE": os.devnull, "STATUSLINE_SYSTEM": "Linux",
                           "REBUILD_NEEDS_DIR": str(root / "needs"), "FOR_YOU_ACTIONS_DIR": str(fixture_actions(root))}
            for expire, expected in ((False, "0"), (True, "unavailable")):
                seed_rebuild_cache(root, config, cache=cache)

                def actions(*, watch: Callable[[Path], None] | None = None) -> tuple[()]:
                    if watch is not None:
                        watch(fixture_actions(root))
                    if expire:
                        lines = cache.read_text(encoding="utf-8").splitlines()
                        lines[1] = "0"
                        _ = cache.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    return ()

                with (self.subTest(expire=expire), patch.dict(os.environ, environment, clear=True),
                      patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())),
                      patch.object(sys, "argv", ["assignment.py", "-r"]),
                      patch.object(sys, "stdin", io.StringIO("{}")),
                      patch.object(rebuild_row, "DEFAULT_CONFIG", config),
                      patch.object(ActionStore, "list", side_effect=actions) as read,
                      patch.object(need, "read_needs", wraps=need.read_needs) as needs,
                      patch.object(subprocess, "Popen") as refresh,
                      patch.object(os, "execvp") as render):
                    assignment.main()
                read.assert_called_once_with(watch=ANY)
                needs.assert_called_once_with([], watch=ANY)
                self.assertEqual(refresh.call_count, int(expire))
                render.assert_called_once()
                arguments = cast(list[str], render.call_args.args[1])
                self.assertEqual(arguments[arguments.index("for_you") + 1], expected)

    def test_action_summary_reuses_fresh_reads_and_checks_their_sources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = home / "statusline.conf"
            _ = config.write_text(fixture_rebuild_settings("~/.local/state/showrunner/rebuilds"))
            seed_rebuild_cache(home, config)
            store = ActionStore(fixture_actions(home))
            action = store.add(title="Restore access", command="echo ok", machine="mac", cwd="/fixture",
                               requested_by="show", reason="Login", waits="Release", concerns="Console", dedupe_key="login")
            environment = {"HOME": directory, "FOR_YOU_ACTIONS_DIR": str(store.folder)}
            with (patch.dict(os.environ, environment, clear=True),
                  patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())),
                  patch.object(rebuild_row, "DEFAULT_CONFIG", config)):
                need.add_need("mac", "a" * 40, "Fixture need", "Fixture")
                folder = need.needs_folder()
                iterdir = Path.iterdir
                with patch.object(Path, "iterdir", autospec=True, side_effect=iterdir) as scan:
                    first = assignment.read_actions(remote=False)
                for source in (store.folder, folder, folder / "done"):
                    self.assertEqual(sum(call.args == (source,) for call in scan.call_args_list), 1)
                self.assertEqual(first.value.other_count, "1")
                self.assertTrue(first.sources.complete)
                record, = store.folder.glob("*.json")
                pending, = folder.glob("*.json")
                self.assertEqual(first.sources.stamps[record], assignment.file_stamp(record))
                self.assertEqual(first.sources.stamps[pending], assignment.file_stamp(pending))
                damaged = folder / "bad.json"
                _ = damaged.write_text("{", encoding="utf-8")
                partial = assignment.read_actions(remote=False)
                self.assertEqual((partial.value.other_count, partial.value.waiting_rebuilds),
                                 ("1+", "rebuild mac: Fixture need"))
                self.assertFalse(partial.sources.complete)
                damaged.unlink()
                _ = store.mark_done(action.key, evidence="Login restored.")
                self.assertNotEqual(first.sources.stamps[record], assignment.file_stamp(record))
                self.assertEqual(assignment.read_actions(remote=False).value.other_count, "0")

                def failed_scan(path: Path) -> Iterator[Path]:
                    if path == folder:
                        raise PermissionError("Rebuild source failed.")
                    return iterdir(path)

                with patch.object(Path, "iterdir", autospec=True, side_effect=failed_scan):
                    failed = assignment.read_actions(remote=False)
                self.assertEqual(failed.value.other_count, "unavailable")
                self.assertFalse(failed.sources.complete)

    def test_linux_checks_the_rebuild_deadline_with_a_busy_summary_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = home / "statusline.conf"
            _ = config.write_text(fixture_rebuild_settings("~/.local/state/showrunner/rebuilds"))
            seed_rebuild_cache(home, config)
            state = home / ".local/state/showrunner"
            environment = {"HOME": directory, "STAFF_FILE": os.devnull, "STATUSLINE_SYSTEM": "Linux"}
            read = for_you.read_for_status_line
            with (file_lock.exclusive(state / "statusline-summary-v4.lock"),
                  patch.dict(os.environ, environment, clear=True),
                  patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())),
                  patch.object(sys, "argv", ["assignment.py", "-r"]),
                  patch.object(sys, "stdin", io.StringIO("{}")),
                  patch.object(rebuild_row, "DEFAULT_CONFIG", config),
                  patch.object(time, "time", return_value=0) as clock,
                  patch.object(subprocess, "Popen") as refresh,
                  patch.object(os, "execvp") as render):
                def read_actions(path: Path, *, include_reasons: bool = False,
                                 watch: need.SourceWatch | None = None) -> for_you.ForYouSnapshot:
                    self.assertIsNotNone(watch)
                    snapshot = read(path, include_reasons=include_reasons, watch=watch)
                    self.assertFalse(snapshot.comparison_refresh_due)
                    clock.return_value = 9999999999
                    return snapshot

                with patch.object(for_you, "read_for_status_line", side_effect=read_actions):
                    assignment.main()
            arguments = cast(list[str], render.call_args.args[1])
            self.assertEqual(arguments[arguments.index("for_you") + 1], "unavailable")
            refresh.assert_called_once()
            self.assertEqual(refresh.call_args.args[0][-3:], ["refresh", "--config", str(config)])

    def test_summary_checks_config_changes_during_cache_path_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config, old, new = (home / name for name in ("statusline.conf", "old", "new"))
            record = home / "staff.json"
            _ = record.write_text(staff_text(OWNER), encoding="utf-8")
            _ = config.write_text(fixture_rebuild_settings(str(old)), encoding="utf-8")
            seed_rebuild_cache(home, config, cache=old)
            cache_path = rebuild_row.cache_path

            def move_cache(path: Path) -> Path:
                current = cache_path(path)
                if current == old:
                    _ = config.write_text(fixture_rebuild_settings(str(new)), encoding="utf-8")
                    seed_rebuild_cache(home, config, cache=new)
                return current

            with (patch.dict(os.environ, {"HOME": directory, "STAFF_FILE": str(record),
                                         "FOR_YOU_ACTIONS_DIR": str(fixture_actions(home))}, clear=True),
                  patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((OWNER,))),
                  patch.object(rebuild_row, "DEFAULT_CONFIG", config),
                  patch.object(rebuild_row, "cache_path", side_effect=move_cache)):
                first = assignment.read_actions(remote=False)
                self.assertTrue(first.value.refresh_due)
                self.assertEqual(first.value.other_count, "unavailable")
                self.assertNotEqual(first.sources.stamps[config], assignment.file_stamp(config))
                self.assertEqual(assignment.read_actions(remote=False).value.other_count, "0")
                _ = new.write_text("\n0\n", encoding="utf-8")
                self.assertTrue(assignment.read_actions(remote=False).value.refresh_due)

    def test_summary_does_not_publish_without_a_comparison_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config, cache, record = (home / name for name in ("statusline.conf", "comparison", "staff.json"))
            _ = config.write_text(fixture_rebuild_settings(str(cache)), encoding="utf-8")
            _ = record.write_text(staff_text(OWNER), encoding="utf-8")
            seed_rebuild_cache(home, config, cache=cache)
            state = home / ".local/state/showrunner"
            cache_path = rebuild_row.cache_path
            failed = False

            def read_comparison_path(path: Path) -> Path:
                nonlocal failed
                if not failed:
                    failed = True
                    raise OSError("Temporary read failure")
                return cache_path(path)

            with (patch.dict(os.environ, {"HOME": directory, "STAFF_FILE": str(record),
                                         "FOR_YOU_ACTIONS_DIR": str(fixture_actions(home))}, clear=True),
                  patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((OWNER,))),
                  patch.object(rebuild_row, "DEFAULT_CONFIG", config),
                  patch.object(rebuild_row, "cache_path", side_effect=read_comparison_path)):
                target = state / "session-fields"
                first = assignment.read_actions(remote=False)
                self.assertFalse(first.sources.complete)
                assignment.publish_render(target, "fixture", {"for_you": first.value.other_count}, first.sources)
                self.assertFalse(target.exists())
                second = assignment.read_actions(remote=False)
                self.assertEqual(second.value.other_count, "0")
                self.assertTrue(second.sources.complete)
                self.assertEqual(second.sources.deadline, 9999999999)
                _ = cache.write_text("\n0\n", encoding="utf-8")
                self.assertTrue(assignment.read_actions(remote=False).value.refresh_due)

    def test_invalid_cached_summary_uses_the_current_sources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = home / "statusline.conf"
            record = home / "staff.json"
            _ = config.write_text(fixture_rebuild_settings("~/.local/state/showrunner/rebuilds"), encoding="utf-8")
            _ = record.write_text(staff_text(OWNER), encoding="utf-8")
            seed_rebuild_cache(home, config)
            state = home / ".local/state/showrunner"
            old = state / "statusline-summary-v4"
            _ = old.write_text('{"other_actions":"9"}\n9999999999\n', encoding="utf-8")
            with (patch.dict(os.environ, {"HOME": directory, "STAFF_FILE": str(record),
                                         "FOR_YOU_ACTIONS_DIR": str(fixture_actions(home))}, clear=True),
                  patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((OWNER,))),
                  patch.object(rebuild_row, "DEFAULT_CONFIG", config),
                  patch.object(sys, "stdin", io.StringIO("{}")),
                  patch.object(subprocess, "Popen"),
                  patch.object(os, "execvp") as render):
                assignment.render_status(remote=False)
            arguments = cast(list[str], render.call_args.args[1])
            self.assertEqual(arguments[arguments.index("for_you") + 1], "0")
            self.assertEqual(old.read_text(encoding="utf-8"), '{"other_actions":"9"}\n9999999999\n')

    def render_for_you_fixture(self, home: Path, config: Path, record: Path) -> tuple[str, str]:
        with (patch.dict(os.environ, {"HOME": str(home), "STAFF_FILE": str(record),
                                     "STATUSLINE_RENDER_KEY": "fixture"}, clear=True),
              patch.object(sys, "argv", ["assignment.py", "-r"]),
              patch.object(sys, "stdin", io.StringIO("{}")),
              patch.object(rebuild_row, "DEFAULT_CONFIG", config),
              patch.object(os, "execvp") as render):
            assignment.render_status(remote=False)
        arguments = cast(list[str], render.call_args.args[1])
        return arguments[arguments.index("for_you") + 1], arguments[arguments.index("rebuild") + 1]

    def test_linux_only_caches_recorder_absence_that_the_watcher_saw(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config, record = home / "statusline.conf", home / "staff.json"
            _ = config.write_text(fixture_rebuild_settings("~/.local/state/showrunner/rebuilds"))
            _ = record.write_text(staff_text(replace(OWNER, run=staff.OpenRun(home))))
            state = home / recorder_state.STATE_FILENAME
            cache = home / ".local/state/showrunner/counts/statusline-render-v2/s-"
            seed_rebuild_cache(home, config)
            with patch.dict(os.environ, {"HOME": directory}, clear=True):
                need.add_need("mac", "a" * 40, "Rebuild", OWNER.id)
            self.assertEqual(self.render_for_you_fixture(home, config, record), ("0", "rebuild mac: Rebuild"))
            cache.unlink()
            _ = state.write_text('{"open_phases":[]}', encoding="utf-8")
            stamp = assignment.file_stamp(state)
            read_text = Path.read_text

            def missing_state(path: Path, *args: str, **kwargs: str) -> str:
                if path == state:
                    raise FileNotFoundError(str(path))
                return read_text(path, *args, **kwargs)

            with patch.object(Path, "read_text", autospec=True, side_effect=missing_state):
                self.assertEqual(self.render_for_you_fixture(home, config, record), ("unavailable", "rebuild mac: Rebuild"))
            self.assertEqual(assignment.file_stamp(state), stamp)
            self.assertFalse(cache.exists())

    def test_linux_keeps_other_rebuilds_and_actions_when_a_pending_need_moves(self) -> None:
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
                self.assertEqual(self.render_for_you_fixture(home, config, record),
                                 ("1", "rebuild natedev: Rebuild, rebuild mac: " + rebuild_row.CHANGES_NOT_READ))
            cache = home / ".local/state/showrunner/counts/statusline-render-v2/s-"
            self.assertFalse(cache.exists())

    def test_linux_does_not_publish_when_the_unit_review_refresh_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config, record = home / "statusline.conf", home / "staff.json"
            _ = config.write_text(fixture_rebuild_settings("~/.local/state/showrunner/rebuilds"))
            _ = record.write_text(staff_text(OWNER, UNIT))
            seed_rebuild_cache(home, config)
            state = home / ".local/state/showrunner"
            with (patch.dict(os.environ, {"HOME": directory, "STAFF_FILE": str(record),
                                         "STATUSLINE_RENDER_KEY": "fixture"}, clear=True),
                  patch.object(sys, "argv", ["assignment.py", "--arg", "pwd", directory]),
                  patch.object(sys, "stdin", io.StringIO(json.dumps({"session_id": UNIT.id}))),
                  patch.object(rebuild_row, "DEFAULT_CONFIG", config),
                  patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((OWNER, UNIT))),
                  patch.object(counts_row, "write_unit", side_effect=RuntimeError("Review source failed")) as refresh,
                  patch.object(os, "execvp")):
                assignment.render_status(remote=False)
            refresh.assert_called_once_with(UNIT.id)
            self.assertEqual(list(state.glob(f"counts/statusline-render-v*/s-{UNIT.id}")), [])

    def test_linux_renders_when_the_action_folder_has_an_unknown_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = home / "statusline.conf"
            record = home / "staff.json"
            _ = record.write_text(staff_text(OWNER), encoding="utf-8")
            _ = config.write_text(fixture_rebuild_settings("~/.local/state/showrunner/rebuilds"), encoding="utf-8")
            seed_rebuild_cache(home, config)
            environment = {"HOME": directory, "STAFF_FILE": str(record), "STATUSLINE_SYSTEM": "Linux",
                           "FOR_YOU_ACTIONS_DIR": "~fixture-unknown-statusline-user/actions"}

            with (patch.dict(os.environ, environment, clear=True),
                  patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((OWNER,))),
                  patch.object(rebuild_row, "DEFAULT_CONFIG", config),
                  patch.object(sys, "argv", ["assignment.py", "-r"]),
                  patch.object(sys, "stdin", io.StringIO(json.dumps({"session_id": OWNER.current_session}))),
                  patch.object(os, "execvp") as render):
                assignment.main()
            render.assert_called_once()
            args = cast(list[str], render.call_args.args[1])
            self.assertEqual(args[args.index("assignment") + 1], "show showrunner")
            self.assertEqual(args[args.index("for_you") + 1], "unavailable")

    def test_review_and_for_you_show_separate_rows_with_both_rebuilds(self) -> None:
        rebuilds = rebuild_row.rebuild_names(("natedev", "mac", "natedev"))
        lines = status_lines({"session_id": "sid"}, counts="sid Review: 1 question, 2 changes, 1 investigation",
                             adhoc="3 adhoc items", for_you="0", rebuild=rebuilds)
        plain = [ANSI.sub("", line) for line in lines]
        self.assertIn("Review: 3 adhoc items, 1 question, 2 changes, 1 investigation", plain)
        self.assertIn("For you: rebuild natedev, rebuild mac", plain)

    def test_rebuild_and_other_action_share_the_for_you_row(self) -> None:
        lines = status_lines({}, for_you="1", rebuild="rebuild natedev")
        self.assertIn("For you: rebuild natedev, \x1b[1m1\x1b[22m action", lines)
        partial = status_lines({}, for_you="1+", rebuild="rebuild natedev")
        self.assertIn("For you: rebuild natedev, \x1b[1m1+\x1b[22m actions", partial)

    def test_global_actions_do_not_depend_on_the_session(self) -> None:
        for identity in ("", "sid", "another-session"):
            with self.subTest(session=identity):
                self.assertIn("For you: 1 action", [ANSI.sub("", line) for line in status_lines({"session_id": identity}, for_you="1")])

    def test_unavailable_action_count_does_not_claim_zero(self) -> None:
        self.assertIn("For you: Unavailable", status_lines({}, for_you="unavailable"))
        self.assertFalse(any(line.startswith("For you:") for line in status_lines({}, for_you="0")))


class AdhocItemsTests(unittest.TestCase):
    def test_command_writes_the_session_count_and_zero_removes_it(self) -> None:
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
                    if remaining:
                        self.assertEqual(path.read_text(encoding="utf-8"), str(remaining))
                    else:
                        self.assertFalse(path.exists())

    def test_zero_prints_one_list_in_sent_order_and_removes_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config"
            config.mkdir()
            _ = write_config_fixture(config / "send.conf", "review_hold=on\nreview_hold_idle_minutes=30")
            env = {"HOME": directory, "CONF_DIR": str(config), "USER_ZONE": "America/New_York",
                   "CLAUDE_CODE_SESSION_ID": "review-session"}
            first = datetime(2026, 11, 19, 17, 5, tzinfo=timezone.utc).timestamp()
            with patch.dict(os.environ, env):
                review_hold.set_count("review-session", 3, first, self.fail,
                    record_keys=review_hold_delivery.record_keys)
                for item in (review_hold.ReviewMessage("Pat · build", first + 60, "Second report.", "codex:pat"),
                             review_hold.ReviewMessage("Lee · test", first, "First report.\nMore detail.", "session:lee")):
                    with review_hold.route("review-session", item, urgent=False,
                             record_keys=review_hold_delivery.record_keys) as result:
                        assert isinstance(result, review_hold.OpenReview)
                        result.keep(item)
                command = [sys.executable, str(Path(adhoc_items.__file__)), "0"]
                result = subprocess.run(command, text=True, capture_output=True, check=True)
                held_file = Path(directory) / ".local/state/adhoc_review/.holds/review-session.held.md"
                header, entries = held_file.read_text(encoding="utf-8").split("\n\n", 1)
                self.assertRegex(header, r"^Released at \d\d:\d\d:\d\d E[SD]T$")
                self.assertEqual(result.stdout, review_hold.held_notice(2, held_file, header) + "\n")
                self.assertEqual(entries,
                    "1. Lee · test\n   Sent: 12:05 EST\n   Sender native id: session:lee\n   First report.\n   More detail.\n\n"
                    + "2. Pat · build\n   Sent: 12:06 EST\n   Sender native id: codex:pat\n   Second report.\n")
                self.assertEqual(result.stderr, "")
                again = subprocess.run(command, text=True, capture_output=True, check=True)
                self.assertEqual(again.stdout + again.stderr, "")

    def test_session_start_recovers_the_saved_list_once_as_hook_context(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config"
            config.mkdir()
            _ = write_config_fixture(config / "send.conf", "review_hold=on\nreview_hold_idle_minutes=30")
            with patch.dict(os.environ, {"HOME": directory, "CONF_DIR": str(config), "USER_ZONE": "UTC"}):
                repo = Path(adhoc_items.__file__).parents[2]
                settings = cast(dict[str, object], json.loads((repo / "settings.json").read_text()))
                hooks = cast(dict[str, list[dict[str, object]]], settings["hooks"])
                group = next(item for item in hooks["SessionStart"] if item["matcher"] == "startup|resume|clear|compact")
                registered = cast(list[dict[str, str]], group["hooks"])
                self.assertTrue(any(command["command"].endswith('/session-start-review-hold.py"')
                                    for command in registered))
                at = datetime(2026, 11, 19, 16, 20, tzinfo=timezone.utc).timestamp()
                review_hold.set_count("review-session", 3, at, self.fail,
                    record_keys=review_hold_delivery.record_keys)
                message = review_hold.ReviewMessage("Drew", at, "A saved report.")
                with review_hold.route("review-session", message, urgent=False,
                         record_keys=review_hold_delivery.record_keys) as result:
                    assert isinstance(result, review_hold.OpenReview)
                    result.keep(message)
                command = [sys.executable, str(repo / "scripts/hooks/session-start-review-hold.py")]
                held_file = Path(directory) / ".local/state/adhoc_review/.holds/review-session.held.md"
                payload = json.dumps({"session_id": "review-session", "source": "resume",
                                      "hook_event_name": "SessionStart"})
                reply = subprocess.run(command, input=payload, text=True, capture_output=True, check=True)
                header = held_file.read_text(encoding="utf-8").splitlines()[0]
                self.assertRegex(header, r"^Released at \d\d:\d\d:\d\d UTC$")
                self.assertEqual(cast(object, json.loads(reply.stdout)), {"hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": review_hold.held_notice(1, held_file, header),
                }})
                self.assertIn("1. Drew\n   Sent: 16:20 UTC\n   Sender native id: unavailable\n   A saved report.\n",
                              held_file.read_text(encoding="utf-8"))
                self.assertEqual(reply.stderr, "")
                again = subprocess.run(command, input=payload, text=True, capture_output=True, check=True)
                self.assertEqual(again.stdout + again.stderr, "")

    def test_row_omits_invalid_or_nonpositive_counts_and_an_empty_session(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HOME": directory}):
            path = Path(directory) / ".local/state/adhoc_review/review-session"
            path.parent.mkdir(parents=True)
            for contents in ("not a number", "1.5", "1_0", "0", "-1", ""):
                with self.subTest(contents=contents):
                    _ = path.write_text(contents, encoding="utf-8")
                    self.assertEqual(adhoc_items.row("review-session"), "")
            self.assertEqual(adhoc_items.row(""), "")


def limits(five_hour: dict[str, float | None], seven_day: dict[str, float | None]) -> dict[str, object]:
    return {"rate_limits": {"five_hour": five_hour, "seven_day": seven_day}}


def user_time(epoch: int, fmt: str) -> str:
    return datetime.fromtimestamp(epoch, USER_ZONE).strftime(fmt)


class UsageLineTests(unittest.TestCase):
    def test_reset_times_in_each_season(self) -> None:
        edt = int(datetime(2026, 10, 13, 18, 0, tzinfo=timezone.utc).timestamp())
        est = int(datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc).timestamp())
        lines = status_lines(limits({"used_percentage": 95, "resets_at": edt}, {"used_percentage": 60, "resets_at": est}))
        self.assertEqual(lines[1], "claude1 | 5-hour 5% left until 14:00 EDT | weekly 40% left until Thu 07:00 EST")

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
class RoleTests(ConfiguredShellTests):
    """The first field, as statusline.sh and statusline.jq read it from the session."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.home = Path()

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def timer(self, instance: str, target: str) -> None:
        """A notifier instance whose conf opens with TARGET, as notifier.sh writes it."""
        directory = self.home / ".local/state/notifier" / instance
        directory.mkdir(parents=True)
        _ = (directory / "conf").write_text(f"TARGET={target}\nEVERY=600\n", encoding="utf-8")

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
                with self.subTest(home_identity=content, shell=shell):
                    self.assertNotIn("claude2", ANSI.sub("", "\n".join(self.command_lines({}, shell=shell))))
        home_json.unlink()
        home_json.mkdir()
        for shell in SHELLS:
            with self.subTest(home_identity="directory", shell=shell):
                self.assertNotIn("claude2", ANSI.sub("", "\n".join(self.command_lines({}, shell=shell))))

    @staticmethod
    def seed_empty_counts(record: Path, state: Path) -> None:
        """Keep a fresh empty counts cache for each staff row, so the shell starts no counts_row.py.

        These tests check the assignment line; CountsRowTests checks the counts row and its cache.
        A unit cache names its source, as statusline.sh requires; a showrunner cache names none.
        """
        try:
            rows = assignment.staff_record(record.read_text(encoding="utf-8")).rows
        except OSError:
            return
        folder = state / "counts"
        folder.mkdir(parents=True, exist_ok=True)
        for row in rows:
            source = f"source=unit:{row.id}\n" if row.kind == "unit" else ""
            _ = (folder / row.id).write_text(
                f"\n9999999999\n{source}{assignment.REVIEW_COUNTS_VERSION}\n", encoding="utf-8")

    def first_line(self, session_id: str = "aaaa-1111", **marks: str) -> str:
        return ANSI.sub("", self.command_lines({"session_id": session_id}, **marks)[0])

    def command_lines(self, payload: object, *, command: str = "", shell: str = "/bin/sh", **marks: str) -> list[str]:
        """Run the statusLine command as Claude Code does, with only `marks` beside a bare environment."""
        seed_rebuild_cache(self.home, self.runtime / "config/statusline.conf")
        self.seed_empty_counts(Path(marks.get("STAFF_FILE", self.home / ".local/state/staff/staff.json")),
                               Path(marks.get("SHOWRUNNER_STATE_DIR", self.home / ".local/state/showrunner")))
        read_log = {"CONF_READ_LOG": os.environ["CONF_READ_LOG"]} if "CONF_READ_LOG" in os.environ else {}
        env = {**SHELL_ENVIRONMENT, "PATH": os.environ["PATH"], "HOME": str(self.home),
               "FOR_YOU_ACTIONS_DIR": str(fixture_actions(self.home)),
               "USER_ZONE_CONF": str(self.runtime / "config/user_zone.conf"), **read_log, **marks}
        command = command or self.shell_command
        result = subprocess.run(
            [shell, "-c", command], input=json.dumps(payload), capture_output=True, text=True,
            check=True, env=env, cwd=self.home,
        )
        return result.stdout.splitlines()

    def test_global_action_count_reaches_the_shell_in_each_role(self) -> None:
        _ = self.write_staff(OWNER, UNIT, WORKER)
        store = ActionStore(fixture_actions(self.home))
        _ = store.add(title="Restore access", command="github-warmup", machine="mac", cwd="/fixture",
                      requested_by="sdlc", reason="Login", waits="Release", concerns="console", dedupe_key="access")
        for identity in (OWNER.current_session, UNIT.current_session, WORKER.current_session, ""):
            for shell in SHELLS:
                with self.subTest(session=identity, shell=shell):
                    lines = self.command_lines({"session_id": identity}, shell=shell)
                    self.assertIn("For you: 1 action", [ANSI.sub("", line) for line in lines])

    def cache_shell(self, current_dir: Path | None = None) -> Callable[[str, str], str]:
        record = self.write_staff(OWNER, UNIT, WORKER)
        state = self.home / ".local/state/showrunner"
        self.seed_empty_counts(record, state)
        _ = (state / "counts" / UNIT.id).write_text(
            f"Review: 2 questions\n9999999999\nsource=unit:{UNIT.id}\n{assignment.REVIEW_COUNTS_VERSION}\n",
            encoding="utf-8")
        self.timer(f"showrunner-{OWNER.id}", f"session:{OWNER.current_session}")
        _ = (state / "counts" / OWNER.id).write_text(
            f"Review: 3 proposals\n9999999999\n{assignment.REVIEW_COUNTS_VERSION}\n", encoding="utf-8")
        seed_rebuild_cache(self.home, self.runtime / "config/statusline.conf", "rebuild mac")
        (self.home / ".git").mkdir()
        _ = (self.home / ".git/HEAD").write_text("ref: refs/heads/cached-branch\n", encoding="utf-8")
        adhoc = self.home / ".local/state/adhoc_review"
        adhoc.mkdir(parents=True)
        _ = (adhoc / WORKER.id).write_text("2", encoding="utf-8")
        launcher = self.home / "python-fixture"
        _ = launcher.write_text(
            f'#!/bin/sh\nprintf "Python\\n" >> "$HOME/python-invocations"\nexec {shlex.quote(sys.executable)} "$@"\n',
            encoding="utf-8")
        launcher.chmod(0o700)
        seed_interpreter_cache(self.home / ".cache", launcher)
        environment = {**SHELL_ENVIRONMENT, "PATH": os.environ["PATH"], "HOME": str(self.home),
                       "FOR_YOU_ACTIONS_DIR": str(fixture_actions(self.home))}

        def render(session_id: str, shell: str) -> str:
            payload = {"session_id": session_id}
            if current_dir is not None:
                payload["cwd"] = str(current_dir)
            result = subprocess.run([shell, "-c", self.shell_command],
                                    input=json.dumps(payload, indent=2), capture_output=True,
                                    text=True, check=True, env=environment, cwd=self.home)
            self.assertEqual(result.stderr, "")
            return result.stdout

        return render

    def test_shell_reuses_each_role_without_starting_python(self) -> None:
        render = self.cache_shell()
        with patch.dict(os.environ, {"HOME": str(self.home)}, clear=True):
            need.add_need("natedev", "a" * 40, "Fixture need", "Fixture")
        launches = self.home / "python-invocations"
        for index, (session, hint) in enumerate(
                ((UNIT.id, "cached-branch"), (WORKER.id, "adhoc items"), (OWNER.id, "proposals")), 1):
            expected = render(session, "/bin/sh")
            self.assertIn(hint, ANSI.sub("", expected))
            self.assertIn("For you: rebuild natedev: Fixture need, rebuild mac: " + rebuild_row.CHANGES_NOT_READ,
                          ANSI.sub("", expected))
            for shell in SHELLS:
                with self.subTest(session=session, shell=shell):
                    self.assertEqual(render(session, shell), expected)
                    self.assertEqual(len(launches.read_text(encoding="utf-8").splitlines()), index)

    def test_shell_reuses_a_render_with_seven_thousand_sources_in_under_two_seconds(self) -> None:
        render = self.cache_shell()
        expected = render(UNIT.id, "/bin/sh")
        cache = self.saved_render()
        key, _, _, fields, *_ = cache.read_text(encoding="utf-8").splitlines()
        sources = assignment.RenderSources()
        sources.deadline = int(time.time()) + 60
        sources.watch(self.runtime / "scripts/statusline/assignment.py")
        for index in range(6999):
            source = self.home / f"source '{index}\\file"
            if index % 2 == 0:
                source.touch()
            sources.watch(source)
        assignment.publish_render(cache, key, cast(dict[str, str], json.loads(fields)), sources)
        lines = cache.read_text(encoding="utf-8").splitlines()
        self.assertEqual((lines[2], len(lines) - 4), ("7000", 7000))
        for shell in SHELLS:
            with self.subTest(shell=shell):
                start = time.monotonic()
                output = render(UNIT.id, shell)
                self.assertLess(time.monotonic() - start, 2)
                self.assertEqual(output, expected)
                self.assertEqual((self.home / "python-invocations").read_text(encoding="utf-8"), "Python\n")

    def saved_render(self) -> Path:
        cache, = (self.home / ".local/state/showrunner/counts").glob(f"statusline-render-v*/s-{UNIT.id}")
        return cache

    def test_shell_rejects_an_incomplete_source_record(self) -> None:
        render = self.cache_shell()
        expected = render(UNIT.id, "/bin/sh")
        cache = self.saved_render()
        valid = cache.read_text(encoding="utf-8").splitlines(keepends=True)
        for index, bad in enumerate((
                valid + [str(self.home / "partial-source")], [*valid[:-1], valid[-1].rstrip("\n")],
                valid + ["\n"], valid[:-1], [*valid[:2], "0\n", valid[3]]), 2):
            _ = cache.write_text("".join(bad), encoding="utf-8")
            self.assertEqual(render(UNIT.id, "/bin/sh"), expected)
            self.assertEqual(len((self.home / "python-invocations").read_text().splitlines()), index)

    def test_shell_rejects_a_missing_source_that_now_exists(self) -> None:
        render = self.cache_shell()
        expected = render(UNIT.id, "/bin/sh")
        cache = self.saved_render()
        lines = cache.read_text(encoding="utf-8").splitlines()
        appeared = self.home / "new source"
        lines.append(f"{appeared}\tmissing")
        lines[2] = str(len(lines) - 4)
        _ = cache.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertEqual(render(UNIT.id, "/bin/sh"), expected)
        appeared.touch()
        self.assertEqual(render(UNIT.id, "/bin/sh"), expected)
        self.assertEqual((self.home / "python-invocations").read_text(encoding="utf-8"), "Python\nPython\n")

    def test_shell_rejects_invalid_render_fields_and_deadlines(self) -> None:
        render = self.cache_shell()
        expected = render(UNIT.id, "/bin/sh")
        cache = self.saved_render()
        valid = cache.read_text(encoding="utf-8").splitlines()
        for index, defect in enumerate(("count", "nul", "deadline", "missing deadline"), 2):
            with self.subTest(defect=defect):
                lines = valid.copy()
                if defect == "deadline":
                    lines[1] = "+9999999999"
                elif defect == "missing deadline":
                    lines[1] = ""
                else:
                    field, value = ("for_you", "1\n") if defect == "count" else ("branch", "other\0branch")
                    fields = cast(dict[str, str], json.loads(lines[3]))
                    fields[field] = value
                    lines[3] = json.dumps(fields)
                _ = cache.write_text("\n".join(lines) + "\n", encoding="utf-8")
                self.assertEqual(render(UNIT.id, "/bin/sh"), expected)
                self.assertEqual(len((self.home / "python-invocations").read_text().splitlines()), index)
        fields = cast(dict[str, str], json.loads(valid[3]))
        fields["branch"] = "invalid\0branch"
        sources = assignment.RenderSources()
        sources.watch(cache)
        sources.deadline = 9999999999
        target = cache.with_name("nul")
        assignment.publish_render(target, "fixture", fields, sources)
        self.assertFalse(target.exists())

    def test_shell_rejects_a_saved_partial_action_count(self) -> None:
        render = self.cache_shell()
        expected = render(UNIT.id, "/bin/sh")
        cache = self.saved_render()
        lines = cache.read_text(encoding="utf-8").splitlines()
        fields = cast(dict[str, str], json.loads(lines[3]))
        count = fields["for_you"]
        fields["for_you"] = "1+"
        lines[3] = json.dumps(fields)
        _ = cache.write_text("\n".join(lines) + "\n", encoding="utf-8")

        self.assertEqual(render(UNIT.id, "/bin/sh"), expected)
        launches = self.home / "python-invocations"
        self.assertEqual(len(launches.read_text(encoding="utf-8").splitlines()), 2)
        refreshed = cast(dict[str, str], json.loads(cache.read_text(encoding="utf-8").splitlines()[3]))
        self.assertEqual(refreshed["for_you"], count)

    def test_shell_invalidates_the_cache_when_a_reader_changes(self) -> None:
        render = self.cache_shell()
        expected = render(UNIT.id, "/bin/sh")
        reader = self.runtime / "scripts/statusline/rebuild_row.py"
        original = reader.read_bytes()
        try:
            _ = reader.write_bytes(original + b"\n# Fixture change.\n")
            self.assertEqual(render(UNIT.id, "/bin/sh"), expected)
            self.assertEqual(len((self.home / "python-invocations").read_text().splitlines()), 2)
        finally:
            _ = reader.write_bytes(original)

    def test_shell_uses_python_when_the_saved_render_cannot_be_reused(self) -> None:
        render = self.cache_shell()
        state = self.home / ".local/state/showrunner"
        launches = self.home / "python-invocations"
        expected = render(UNIT.id, "/bin/sh")
        cache = self.saved_render()
        for index, reason in enumerate(
                ("missing", "deadline", "invalid", "comparison", "actions", "review", "branch", "adhoc"), 2):
            with self.subTest(reason=reason):
                lines = cache.read_text(encoding="utf-8").splitlines()
                if reason == "missing":
                    cache.unlink()
                elif reason in ("deadline", "invalid"):
                    if reason == "deadline":
                        lines[1] = "1"
                    else:
                        lines[3] = "null"
                    _ = cache.write_text("\n".join(lines) + "\n", encoding="utf-8")
                elif reason == "comparison":
                    comparison = state / "rebuilds"
                    _ = comparison.write_bytes(comparison.read_bytes())
                elif reason == "actions":
                    _ = ActionStore(fixture_actions(self.home)).add(
                        title="Restore access", command="echo ok", machine="mac", cwd="/fixture",
                        requested_by="sdlc", reason="Login", waits="Release", concerns="console", dedupe_key="access")
                elif reason == "review":
                    _ = (state / "counts" / UNIT.id).write_text(
                        f"Review: 5 proposals\n9999999999\nsource=unit:{UNIT.id}\n{assignment.REVIEW_COUNTS_VERSION}\n",
                        encoding="utf-8")
                elif reason == "branch":
                    _ = (self.home / ".git/HEAD").write_text("ref: refs/heads/updated-branch\n", encoding="utf-8")
                else:
                    _ = (self.home / ".local/state/adhoc_review" / UNIT.id).write_text("1", encoding="utf-8")
                actual = render(UNIT.id, "/bin/sh")
                if reason in ("missing", "deadline", "invalid", "comparison"):
                    self.assertEqual(actual, expected)
                else:
                    hints = {"actions": "1 action", "review": "5 proposals",
                             "branch": "updated-branch", "adhoc": "1 adhoc item"}
                    self.assertIn(hints[reason], ANSI.sub("", actual))
                    expected = actual
                self.assertEqual(render(UNIT.id, "/bin/sh"), expected)
                self.assertEqual(len(launches.read_text(encoding="utf-8").splitlines()), index)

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

    def test_shell_rejects_a_cached_branch_when_a_parent_git_link_appears(self) -> None:
        parent = self.home / "parent"
        folder = parent / "project"
        folder.mkdir(parents=True)
        render = self.cache_shell(folder)
        before = render(UNIT.id, "/bin/sh")
        self.assertIn("cached-branch", before)
        launches = self.home / "python-invocations"
        self.assertEqual(render(UNIT.id, "/bin/sh"), before)
        self.assertEqual(len(launches.read_text(encoding="utf-8").splitlines()), 1)
        (parent / ".git").symlink_to("missing")
        self.assertNotIn("cached-branch", render(UNIT.id, "/bin/sh"))
        self.assertEqual(len(launches.read_text(encoding="utf-8").splitlines()), 2)

    def test_shell_sends_the_original_payload_for_a_session_id_with_a_newline(self) -> None:
        _ = self.cache_shell()
        launcher = self.home / "python-fixture"
        _ = launcher.write_text('#!/bin/sh\n[ -z "$STATUSLINE_RENDER_KEY" ] || exit 1\nexec cat\n', encoding="utf-8")
        payload = json.dumps({"session_id": UNIT.id + "\n", "cwd": str(self.home)}, indent=2) + "\n\n"
        environment = {**SHELL_ENVIRONMENT, "PATH": os.environ["PATH"], "HOME": str(self.home)}
        result = subprocess.run(["/bin/sh", "-c", self.shell_command], input=payload, capture_output=True,
                                text=True, check=True, env=environment, cwd=self.home)
        self.assertEqual(result.stdout, payload)

    def test_reset_times_take_the_zone_from_the_setting_and_its_label(self) -> None:
        reset = int(datetime(2026, 12, 3, 12, tzinfo=timezone.utc).timestamp())
        payload = limits({"used_percentage": 95, "resets_at": reset}, {"used_percentage": 60})
        conf = self.home / "override-zone.conf"
        _ = conf.write_text("# the user's zone\nzone=America/Curacao\n", encoding="utf-8")
        reads = self.home / "config-reads"
        for shell in (*SHELLS, shutil.which("dash")):
            with self.subTest(shell=shell or "dash unavailable"):
                if shell is None:
                    self.skipTest("dash is not on PATH")
                _ = reads.write_text("")
                line = self.command_lines(payload, shell=shell, USER_ZONE_CONF=str(conf), CONF_READ_LOG=str(reads))[1]
                self.assertIn("5-hour \x1b[91m5% left\x1b[0m until 08:00 AST", line)
                self.assertIn("statusline", reads.read_text().splitlines())
                self.assertIn(conf.stem, reads.read_text().splitlines())
                pinned = self.command_lines(payload, shell=shell, USER_ZONE_CONF=str(conf),
                                            USER_ZONE="Europe/Paris")[1]
                self.assertIn("until 13:00 CET", pinned)

    def showrunner_record(self, pid: int, name: str | None, *, session_id: str = "parent-id") -> None:
        directory = self.home / ".claude/sessions"
        directory.mkdir(parents=True, exist_ok=True)
        record = ShowrunnerRecord(sessionId=session_id)
        if name is not None:
            record["name"] = name
        path = directory / f"{pid}.json"
        _ = path.write_text(json.dumps(record, separators=(",", ":")) + "\n", encoding="utf-8")

    def write_staff(self, *rows: staff.StaffRow) -> Path:
        path = self.home / ".local/state/staff/staff.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(staff_text(*rows), encoding="utf-8")
        return path

    def test_the_unit_label_is_its_staff_name_and_never_its_plan(self) -> None:
        runner = replace(OWNER, name="production", current_session=staff.StaffId("0c373d45-68b5-4292-85bb-2223c0ffe5b5"))
        unit = replace(UNIT, current_session=staff.StaffId("59a78f32-fccb-4988-ae0a-a740b45a9859"),
                       worktree=staff.PresentWorktree(remote.local_machine(), self.home))
        _ = (self.home / ".unit.toml").write_text('plan = "docs/plans/roles.md"\nresponsibilities = []\n')
        (self.home / ".git").mkdir()
        _ = (self.home / ".git/HEAD").write_text("ref: refs/heads/feature/roles\n", encoding="utf-8")
        _ = self.write_staff(runner, unit)
        self.assertEqual(assignment.assignment(staff.StaffSnapshot((runner, unit)), runner.current_session),
                         ("production showrunner", "showrunner"))
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertEqual(self.first_line(runner.current_session, shell=shell), "production showrunner | ~")
                self.assertEqual(self.first_line(unit.current_session, shell=shell),
                                 "trunk unit for production | ~ | feature/roles")

    def test_unit_branch_follows_the_repository_files(self) -> None:
        _ = self.write_staff(OWNER, UNIT)
        cases = (
            ("checkout", "checkout", "ref: refs/heads/feature/status-line\n", "", "feature/status-line"),
            ("relative worktree", "relative", "ref: refs/heads/worktree-relative\n", "", "worktree-relative"),
            ("absolute worktree", "absolute", "ref: refs/heads/worktree-absolute\n", "", "worktree-absolute"),
            ("subfolder", "checkout", "ref: refs/heads/main\n", "src/nested", "main"),
            ("symbolic link", "symlink", "ref: refs/heads/linked-folder\n", "src/nested", "linked-folder"),
            ("detached", "checkout", "0123456789abcdef0123456789abcdef01234567\n", "", "detached 0123456"),
            ("no repository", "none", "", "", ""),
            ("missing HEAD", "missing", "", "", ""),
            ("unreadable HEAD", "unreadable", "", "", ""),
            ("missing gitdir", "relative", "", "", ""),
        )
        for name, layout, head, subfolder, branch in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory(dir=self.home) as directory:
                folder = Path(directory) / "project"
                folder.mkdir()
                gitdir = folder / ".git"
                if layout in ("relative", "absolute"):
                    gitdir = Path(directory) / "metadata"
                    target = "../metadata" if layout == "relative" else str(gitdir)
                    _ = (folder / ".git").write_text(f"gitdir: {target}\n", encoding="utf-8")
                if layout != "none" and not (layout == "relative" and not head):
                    gitdir.mkdir()
                    if head:
                        _ = (gitdir / "HEAD").write_text(head, encoding="utf-8")
                    elif layout == "unreadable":
                        (gitdir / "HEAD").mkdir()
                current = folder / subfolder
                current.mkdir(parents=True, exist_ok=True)
                if layout == "symlink":
                    link = Path(directory) / "session"
                    link.symlink_to(current, target_is_directory=True)
                    current = link
                path = "~/" + str(current.relative_to(self.home))
                expected = f"trunk unit for show | {path}" + (f" | {branch}" if branch else "")
                for shell in SHELLS:
                    with self.subTest(shell=shell):
                        line = self.command_lines({"session_id": UNIT.id, "workspace": {"current_dir": str(current)}}, shell=shell)[0]
                        self.assertEqual(ANSI.sub("", line), expected)

    def test_unit_branch_uses_the_displayed_folder(self) -> None:
        _ = self.write_staff(OWNER, UNIT)
        (self.home / ".git").mkdir()
        _ = (self.home / ".git/HEAD").write_text("ref: refs/heads/process-folder\n", encoding="utf-8")
        for name in ("workspace", "cwd"):
            folder = self.home / name
            (folder / ".git").mkdir(parents=True)
            _ = (folder / ".git/HEAD").write_text(f"ref: refs/heads/{name}-folder\n", encoding="utf-8")
        cases: tuple[tuple[dict[str, object], str, str], ...] = (
            ({"workspace": {"current_dir": str(self.home / "workspace")}, "cwd": str(self.home / "cwd")}, "~/workspace", "workspace-folder"),
            ({"cwd": str(self.home / "cwd")}, "~/cwd", "cwd-folder"),
            ({}, "~", "process-folder"),
            ({"workspace": {"current_dir": ""}, "cwd": str(self.home / "cwd")}, "~", "process-folder"),
        )
        for payload, path, branch in cases:
            for shell in SHELLS:
                with self.subTest(payload=payload, shell=shell):
                    line = self.command_lines({**payload, "session_id": UNIT.id}, shell=shell)[0]
                    self.assertEqual(ANSI.sub("", line), f"trunk unit for show | {path} | {branch}")

    def test_other_roles_omit_the_repository_branch(self) -> None:
        _ = self.write_staff(OWNER, UNIT, WORKER, PRODUCER)
        (self.home / ".git").mkdir()
        _ = (self.home / ".git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        for session_id, label in ((OWNER.id, "show showrunner"), (WORKER.id, "worker"),
                                  (PRODUCER.current_session, "morty the producer"), ("unknown", "unassigned")):
            for shell in SHELLS:
                with self.subTest(session_id=session_id, shell=shell):
                    self.assertEqual(self.first_line(session_id, shell=shell), f"{label} | ~")

    def test_staff_assignment_survives_a_restart_without_any_environment_labels(self) -> None:
        _ = self.write_staff(OWNER, UNIT)
        self.showrunner_record(os.getpid(), "trunk", session_id="own-id")
        for shell in SHELLS:
            with self.subTest(shell=shell):
                line = self.command_lines({"session_id": UNIT.id}, shell=shell)[0]
                self.assertEqual(line.split(" | ")[0], "\x1b[33mtrunk unit for show\x1b[0m")
                self.assertEqual(self.command_lines({"session_id": "other-id"}, shell=shell)[0].split(" | ")[0],
                                 "unassigned")

    def test_current_staff_parent_and_name_are_read_each_refresh(self) -> None:
        for name in ("initial", "renamed"):
            _ = self.write_staff(staff.StaffRow(OWNER.id, "showrunner", name, staff.StaffRoot(), current_session=OWNER.id), UNIT)
            for shell in SHELLS:
                with self.subTest(name=name, shell=shell):
                    self.assertEqual(ANSI.sub("", self.command_lines({"session_id": UNIT.id}, shell=shell)[0]),
                                     f"trunk unit for {name} | ~")

    def test_staff_identity_wins_over_stale_environment_and_the_registry_name(self) -> None:
        _ = self.write_staff(OWNER, UNIT, WORKER)
        self.showrunner_record(os.getpid(), "show", session_id="own-id")
        for shell in SHELLS:
            with self.subTest(shell=shell):
                line = self.command_lines({"session_id": WORKER.id}, shell=shell, STAFF_ID=OWNER.id,
                                          SHOWRUNNER_UNIT="wrong", UNIT_TEAM_ROLE="director")[0]
                self.assertEqual(ANSI.sub("", line), "worker | ~")
                self.assertEqual(self.command_lines({"session_id": OWNER.id}, shell=shell, STAFF_ID=WORKER.id,
                                                    SHOWRUNNER_UNIT="wrong")[0].split(" | ")[0],
                                 "\x1b[38;5;141mshow showrunner\x1b[0m")

    def test_unknown_staff_identity_never_adopts_a_same_named_row(self) -> None:
        _ = self.write_staff(OWNER, UNIT)
        self.showrunner_record(os.getpid(), "trunk", session_id="own-id")
        self.assertTrue(self.command_lines({"session_id": "own-id"}, STAFF_ID="s99999999999")[0]
                        .startswith("unassigned | "))

    def test_missing_damaged_and_wrong_schema_staff_render_without_environment_fallback(self) -> None:
        for text in ("", "{", "[]", '{"schema":3,"rows":[]}', '{"schema":1,"rows":[42]}',
                     json.dumps({"schema": 2, "rows": [{**UNIT.to_json(), "worktree": "bad"}]}),
                     json.dumps({"schema": 2, "rows": [{**OWNER.to_json(), "doc": {"state": "live"}}]})):
            path = self.write_staff()
            _ = path.write_text(text, encoding="utf-8")
            for shell in SHELLS:
                with self.subTest(text=text, shell=shell):
                    lines = self.command_lines({"model": {"display_name": "Opus"}}, shell=shell,
                                               SHOWRUNNER_UNIT="stale", UNIT_TEAM_ROLE="impl")
                    self.assertEqual(lines, ["unassigned | ~", "Opus", "For you: Unavailable"])
        path.unlink()
        self.assertEqual(self.first_line(SHOWRUNNER_UNIT="stale"), "unassigned | ~")

    def test_missing_parent_keeps_the_unit_role_without_inventing_a_parent_name(self) -> None:
        _ = self.write_staff(UNIT)
        self.assertEqual(ANSI.sub("", self.command_lines({"session_id": UNIT.id})[0]), "trunk unit | ~")

    def test_staff_file_override_is_the_same_as_the_python_reader(self) -> None:
        path = self.write_staff(OWNER, UNIT)
        moved = self.home / "moved-staff.json"
        _ = path.rename(moved)
        self.assertEqual(ANSI.sub("", self.command_lines({"session_id": UNIT.id}, STAFF_FILE=str(moved))[0]),
                         "trunk unit for show | ~")

    def test_jq_and_queue_reader_agree_on_identity_unique_names_and_ambiguity(self) -> None:
        other = staff.StaffRow(staff.StaffId("9ac86c12-2241-576a-ba84-431dc42bb778"), "showrunner", "other", staff.StaffRoot(), current_session=staff.StaffId("9ac86c12-2241-576a-ba84-431dc42bb778"))
        duplicate = staff.StaffRow(staff.StaffId("589d5100-ff94-52e9-a854-d37bc466fdd3"), "unit", "trunk", staff.ReportsTo(other.id), current_session=staff.StaffId("589d5100-ff94-52e9-a854-d37bc466fdd3"), unit_type=staff.UnitDetails("direct"))
        rows = (OWNER, UNIT, WORKER)
        for members in (rows, (*rows, other, duplicate)):
            _ = self.write_staff(*members)
            reader = session_labels.StaffLabels(staff.StaffSnapshot(members))
            for identity, name in (("", "trunk"), ("", "trunk-unit"), ("", "trunk_unit"),
                                   ("", "show"), ("", "missing"), ("", "bad name"),
                                   (UNIT.id, "show"), (OWNER.id, "trunk"), (WORKER.id, "trunk"),
                                   ("s99999999999", "trunk")):
                with self.subTest(identity=identity, name=name, duplicate=len(members) == 5):
                    environment = {"STAFF_ID": identity} if identity else {}
                    resolved = reader.environment(environment, identity)
                    row = reader.record.by_id(staff.StaffId(resolved.get("CLAUDE_CODE_SESSION_ID", "")))
                    self.showrunner_record(os.getpid(), name, session_id="own-id")
                    role = ANSI.sub("", self.command_lines({"session_id": identity}, **environment)[0]).split(" | ")[0]
                    if row is None:
                        self.assertEqual(role, "unassigned")
                    elif row.kind == "worker":
                        self.assertEqual(role, "worker")
                    elif row.kind == "showrunner":
                        self.assertEqual(role, f"{row.name} showrunner")
                    else:
                        parent = reader.record.by_id(row.parent.id) if isinstance(row.parent, staff.ReportsTo) else None
                        self.assertIsNotNone(parent)
                        assert parent is not None
                        self.assertEqual(role, f"trunk unit for {parent.name}")

    def test_python_and_jq_share_timer_folder_and_name_precedence(self) -> None:
        machine = remote.local_machine()
        doc = self.home / "runner's production.md"
        runner = replace(OWNER, name="hana", doc=staff.LiveDoc(machine, doc))
        folder = str(self.home / "geometry material")
        Path(folder).mkdir()
        _ = (Path(folder) / ".unit.toml").write_text('plan = "docs/plans/material.md"\nresponsibilities = []\n')
        unit = replace(UNIT, name="geometry-material", worktree=staff.PresentWorktree(machine, Path(folder)))
        other = staff.StaffRow(staff.StaffId("589d5100-ff94-52e9-a854-d37bc466fdd3"), "showrunner", "other", staff.StaffRoot(), current_session=staff.StaffId("589d5100-ff94-52e9-a854-d37bc466fdd3"))
        duplicate = replace(unit, id=staff.StaffId("9ac86c12-2241-576a-ba84-431dc42bb778"), parent=staff.ReportsTo(other.id))
        instance = self.home / f".local/state/notifier/showrunner-{runner.id}"
        instance.mkdir(parents=True)
        _ = doc.write_text("# Production\n")
        _ = (instance / "conf").write_text(
            f"TARGET=session:{runner.id}\nCHECK=zsh /scripts/production_check.sh {runner.id}\n")
        cases: list[tuple[str, tuple[staff.StaffRow, ...], dict[str, str], str, str, str, str]] = [
            ("folder gives no identity", (runner, unit, other), {}, "own-id", "other", folder, ""),
            ("timer gives no identity", (runner, unit, other), {}, "runner-id", "other", folder, ""),
            ("native unit before folder and name", (runner, unit, other), {}, unit.id, "other", "/elsewhere", unit.id),
            ("native worker ignores inherited identity", (runner, unit, other, WORKER), {"STAFF_ID": runner.id}, WORKER.id, "hana", folder, WORKER.id),
            ("runtime before timer", (runner, unit, other), {"STAFF_ID": other.id}, runner.id, "", folder, runner.id),
            ("unknown identity", (runner, unit, other), {"STAFF_ID": "s99999999999"}, "runner-id", "hana", folder, ""),
            ("duplicate folders", (runner, unit, other, duplicate), {}, "own-id", "organon", folder, ""),
            ("duplicate falls to name", (runner, unit, other, duplicate), {}, "own-id", "other", folder, ""),
            ("remote folder ignored", (runner, replace(unit, worktree=staff.PresentWorktree("elsewhere", Path(folder))), other),
             {}, "own-id", "other", folder, ""),
            ("removed folder ignored", (runner, replace(unit, worktree=staff.RemovedWorktree(machine, Path(folder))), other),
             {}, "own-id", "organon", folder, ""),
            ("unfilled folder ignored", (runner, replace(unit, worktree=staff.WorktreeUnfilled()), other),
             {}, "own-id", "organon", folder, ""),
            ("descendant is not equal", (runner, unit, other), {}, "own-id", "organon", folder + "/child", ""),
            ("prefix is not equal", (runner, unit, other), {}, "own-id", "organon", folder + "-other", ""),
            ("empty cwd", (runner, unit, other), {}, "own-id", "organon", "", ""),
            ("name fallback", (runner, unit, other), {}, "own-id", "geometry-material_unit", "/elsewhere", ""),
            ("retained name fallback", (runner, unit, other), {"SHOWRUNNER_UNIT_ID": "geometry-material-unit"},
             "own-id", "organon", "/elsewhere", ""),
        ]
        for label, rows, environment, session_id, name, cwd, expected in cases:
            with self.subTest(case=label):
                path = self.write_staff(*rows)
                # Exercise the schema emitted by staff's current writer.
                _ = path.write_text(json.dumps({"schema": 2, "rows": [row.to_json() for row in rows]}))
                reader = session_labels.StaffLabels(staff.StaffSnapshot(rows))
                resolved = reader.environment(environment, session_id)
                row = reader.record.by_id(staff.StaffId(resolved.get("CLAUDE_CODE_SESSION_ID", "")))
                self.assertEqual(row.id if row is not None else "", expected)
                self.showrunner_record(os.getpid(), name, session_id=session_id)
                role = ("worker" if row is not None and row.kind == "worker"
                        else "geometry-material unit for hana" if row is not None and row.kind == "unit"
                        else f"{row.name} showrunner" if row is not None else "unassigned")
                for shell in SHELLS:
                    rendered = self.command_lines({"session_id": session_id, "cwd": cwd}, shell=shell, **environment)
                    self.assertEqual(ANSI.sub("", rendered[0]).split(" | ")[0], role)

    @unittest.skipUnless(shutil.which("zsh"), "zsh is not installed")
    def test_zsh_settings_command_renders_both_lines_without_any_notifier_directory(self) -> None:
        self.assertFalse((self.home / ".local/state/notifier").exists())
        payload = {**limits({"used_percentage": 38}, {"used_percentage": 60}),
                   "workspace": {"current_dir": "/tmp/project"},
                   "model": {"display_name": "Opus"}}

        lines = self.command_lines(payload, shell="zsh")

        self.assertEqual(lines, [
            "unassigned | /tmp/project",
            "Opus | weekly \x1b[92m40% left\x1b[0m",
            "For you: Unavailable",
        ])
        self.assertFalse((self.home / ".local/state/notifier").exists())

    def test_settings_command_finds_fixture_colors_relative_to_the_script_folder(self) -> None:
        config = self.home / "account"
        config.mkdir()
        _ = (config / "account-label").write_text("claude4\n", encoding="utf-8")
        folder = self.home / "project"
        (folder / ".git").mkdir(parents=True)
        _ = (folder / ".git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        payload = {**limits({"used_percentage": 95}, {"used_percentage": 89}),
                   "workspace": {"current_dir": str(folder)},
                   "model": {"display_name": "Opus"},
                   "context_window": ContextWindow(total_input_tokens=90_000, context_window_size=100_000)}
        _ = self.write_staff(OWNER, UNIT)
        self.assertEqual(self.command_lines({**payload, "session_id": UNIT.id}, CLAUDE_CONFIG_DIR=str(config)), [
            "\x1b[33mtrunk unit for show\x1b[0m | ~/project | main",
            "\x1b[38;2;255;135;0mclaude4\x1b[0m | Opus | \x1b[91m90,000\x1b[0m | 5-hour \x1b[91m5% left\x1b[0m | weekly \x1b[92m11% left\x1b[0m",
        ])

    def test_settings_command_with_a_missing_config_keeps_plain_text(self) -> None:
        scripts = self.home / "scripts/statusline"
        scripts.mkdir(parents=True)
        for name in ("statusline.sh", "statusline.jq", "assignment.py"):
            _ = (scripts / name).write_text((PROGRAM.parent / name).read_text(encoding="utf-8"), encoding="utf-8")
        copy_runtime(self.home, configuration=False)
        command = CONSOLE_HOST_SHELL + f'statusline="{scripts}"; . "$statusline/statusline.sh"'
        payload = {**limits({"used_percentage": 95}, {"used_percentage": 90}),
                   "context_window": ContextWindow(total_input_tokens=90_000, context_window_size=100_000)}
        _ = self.write_staff(OWNER, UNIT, WORKER)
        self.assertEqual(self.command_lines({**payload, "session_id": WORKER.id}, command=command), [
            "worker | ~",
            "90,000 | 5-hour 5% left | weekly 10% left",
        ])

    def role(self, session_id: str = "aaaa-1111", **marks: str) -> str:
        return self.first_line(session_id, **marks).split(" | ")[0]

    def test_a_session_with_no_mark_is_unassigned(self) -> None:
        self.assertEqual(self.role(), "unassigned")

    def test_notifier_timers_and_inherited_environment_do_not_assign_a_session(self) -> None:
        self.timer(f"showrunner-{OWNER.id}", f"session:{OWNER.id}")
        self.assertEqual(self.role(SHOWRUNNER_UNIT="show", UNIT_TEAM_ROLE="impl"), "unassigned")

    def test_the_account_label_follows_the_role(self) -> None:
        config = self.home / "config"
        config.mkdir()
        _ = (config / "account-label").write_text("claude4\n", encoding="utf-8")
        lines = [ANSI.sub("", line) for line in self.command_lines({"session_id": "aaaa-1111"},
                                                                    CLAUDE_CONFIG_DIR=str(config))]
        self.assertEqual(lines[0].split(" | ")[0], "unassigned")
        self.assertEqual(lines[1], "claude4")



class OutstandingItem(TypedDict):
    since: str
    text: str
    after: NotRequired[str]


@final
class CountsRowTests(ConfiguredShellTests):
    """The third line: the `Review: …` counts row of a session a production targets, kept in a cache."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.home = Path()
        self.ledger = Path()
        self.cache = Path()
        self.configuration = Path()

    @override
    def setUp(self) -> None:
        self.enterContext(accepting_console_text())
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.configuration = self.home / "counts-config"
        self.configure_review_sources(self.configuration)
        _ = (self.configuration / "statusline.conf").write_text(
            "# whole: 1..\ncounts.retry_seconds=7\n", encoding="utf-8")
        environment = {"CONF_DIR": str(self.configuration), "USER_ZONE": USER_ZONE.key}
        _ = cast(object, self.enterContext(patch.dict(os.environ, environment)))
        seed_rebuild_cache(self.home, self.runtime / "config/statusline.conf")
        doc = self.home / "docs/plans/show-production.md"
        doc.parent.mkdir(parents=True)
        self.ledger = self.home / "ledger.md"
        _ = doc.write_text("# show\n\n> **Status: PRODUCTION — running**\n"
                           + f"- **Improvement queue:** {self.ledger}\n", encoding="utf-8")
        instance = self.home / f".local/state/notifier/showrunner-{OWNER.id}"
        instance.mkdir(parents=True)
        _ = (instance / "conf").write_text(f"TARGET=session:{OWNER.id}\nCHECK=zsh /x/production_check.sh {OWNER.id}\n",
                                           encoding="utf-8")
        self.cache = self.home / f".local/state/showrunner/counts/{OWNER.id}"
        path = self.home / ".local/state/staff/staff.json"
        path.parent.mkdir(parents=True)
        _ = path.write_text(staff_text(replace(OWNER, doc=staff.LiveDoc(remote.local_machine(), doc))), encoding="utf-8")

    def configure_review_sources(self, configuration: Path) -> None:
        lists, links = (self.home / name for name in ("fixture-lists", "fixture-links"))
        lists.mkdir(exist_ok=True)
        links.mkdir(exist_ok=True)
        _ = write_config_fixture(configuration / "change_review.conf",
                                 f"lists_directory={lists}\nreview_links_directory={links}\n")

    def questions(self, *items: OutstandingItem) -> None:
        folder = self.home / ".local/state/showrunner" / OWNER.id / "questions"
        folder.mkdir(parents=True, exist_ok=True)
        paths: set[Path] = set()
        for index, item in enumerate(items):
            path = folder / f"question-fixture-{index}.md"
            paths.add(path)
            fields = item | {"question": item["text"]+"?", "asked_by": OWNER.id}
            _ = path.write_text("---\nrecord_type: question\nstatus: open\n"
                + f"production_id: {OWNER.id}\nasked_by: {OWNER.id}\n"
                + f"registration: {json.dumps(fields)}\n---\n", encoding="utf-8")
        for path in folder.glob("question-fixture-*.md"):
            if path not in paths:
                path.unlink()

    def lines(self, session_id: str = OWNER.id, shell: str = "/bin/sh", *, color: bool = False) -> list[str]:
        env = {**SHELL_ENVIRONMENT, "PATH": os.environ["PATH"], "HOME": str(self.home), "STAFF_ID": OWNER.id, "HERDR_BIN": MISSING_HERDR_BIN,
               "FOR_YOU_ACTIONS_DIR": str(fixture_actions(self.home)),
               "STAFF_FILE": str(self.home / ".local/state/staff/staff.json"), "CONF_DIR": str(self.configuration),
               "USER_ZONE_CONF": str(self.runtime / "config/user_zone.conf")}
        result = subprocess.run([shell, "-c", self.shell_command], input=json.dumps({"session_id": session_id}),
                                capture_output=True, text=True, check=True, env=env, cwd=self.home)
        lines = result.stdout.splitlines()
        return lines if color else [ANSI.sub("", line) for line in lines]

    def test_the_session_a_production_targets_shows_its_counts_under_the_other_rows(self) -> None:
        _ = self.ledger.write_text("- 2026-10-16 Idea (idea.md) — proposed\n", encoding="utf-8")
        self.questions({"since": "2026-10-16T19:00", "text": "Vault promotion"})
        for shell in SHELLS:
            with self.subTest(shell=shell):
                lines = self.lines(shell=shell)
                self.assertTrue(lines[0].startswith("show showrunner | "), lines)
                self.assertEqual(lines[-1], "Review: 1 question, 1 proposal")
                self.assertNotIn("project", lines[-1])
                self.assertNotIn("Review: 1 question, 1 proposal", self.lines("bbbb-2222", shell=shell))
                instance = self.home / f".local/state/notifier/showrunner-{OWNER.id}"
                record = self.home / ".local/state/staff/staff.json"
                saved_record = record.read_text(encoding="utf-8")
                for kind, enabled in (("showrunner", 0), ("unit", 0)):
                    with self.subTest(kind=kind, enabled=enabled):
                        _ = (instance / "state").write_text(f"ENABLED={enabled}\n", encoding="utf-8")
                        row = replace(OWNER, kind=kind,
                                      unit_type=staff.UnitDetails("direct") if kind == "unit" else staff.NotUnit(),
                                      doc=staff.LiveDoc(remote.local_machine(),
                                      self.home / "docs/plans/show-production.md"))
                        _ = record.write_text(staff_text(row), encoding="utf-8")
                        # Keep the retained counts newer than the changed staff file.
                        os.utime(self.cache)
                        if kind == "showrunner":
                            self.assertEqual(self.lines(shell=shell)[-1], "Review: 1 question, 1 proposal")
                        else:
                            self.assertFalse(any(line.startswith("Review:") for line in self.lines(shell=shell)))
                _ = record.write_text(saved_record, encoding="utf-8")

    def test_an_unanswered_question_from_nate_uses_the_regular_question_count(self) -> None:
        self.questions({"since": "2026-10-16T19:00", "text": "Check the layout"})
        path = self.home / ".local/state/showrunner" / OWNER.id / "questions/question-fixture-0.md"
        origin = new_item_dialog.ReviewSubmission(
            f'r1-{"a" * 32}-question-{OWNER.id}', "b" * 64, new_item_dialog.NoEvidence(), ())
        header, _, saved = path.read_text().partition("registration: ")
        registration, _, body = saved.partition("\n")
        fields = cast(dict[str, object], json.loads(registration))
        fields["review_id"] = "Q1"
        fields["review_submission"] = new_item_dialog.stored_submission(origin)
        prompt = "Can you check the layout?"
        fields["followup"] = {"text": prompt, "sent": fields["since"]}
        _ = path.write_text(f"{header}registration: {json.dumps(fields)}\n{body}")

        self.assertEqual(self.lines(color=True)[-1], "Review: \x1b[91m\x1b[1m1\x1b[22m question\x1b[0m")
        self.assertEqual(self.cache.read_text().splitlines()[:2], ["Review: 1 question", ""])
        self.assertNotIn("Review: 1 question", self.lines("another-session"))

    def test_the_footer_replaces_a_legacy_count_for_an_answered_question(self) -> None:
        self.questions({"since": "2026-10-16T19:00", "text": "Check the layout"})
        path = self.cache.parent.parent / OWNER.id / "questions" / "question-fixture-0.md"
        origin = new_item_dialog.ReviewSubmission(
            f'r1-{"a" * 32}-question-{OWNER.id}', "b" * 64, new_item_dialog.NoEvidence(), ())
        header, _, saved = path.read_text().partition("registration: ")
        registration, _, body = saved.partition("\n")
        fields = cast(dict[str, object], json.loads(registration))
        fields.update(review_id="Q691", review_submission=new_item_dialog.stored_submission(origin),
                      followups=[{"followup": "Check the layout", "reply": "The layout fits."}])
        _ = path.write_text(f"{header}registration: {json.dumps(fields)}\n{body}")
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        _ = self.cache.write_text(f"Review: 1 question\n9999999999\n{path}\n")

        self.assertFalse(any(line.startswith("Review:") for line in self.lines()))
        line, due, *sources = self.cache.read_text().splitlines()
        self.assertEqual((line, due), ("", ""))
        self.assertEqual(sources[-1], assignment.REVIEW_COUNTS_VERSION)

    def test_each_count_in_the_row_is_bold_inside_its_fixture_color(self) -> None:
        _ = self.ledger.write_text("- 2026-10-16 Idea (idea.md) — proposed\n", encoding="utf-8")
        self.questions(*(OutstandingItem(since="2026-10-16T19:00", text=f"Q{n}") for n in range(12)))
        self.assertEqual(self.lines(color=True)[-1],
                         "Review: \x1b[91m\x1b[1m12\x1b[22m questions\x1b[0m, "
                         + "\x1b[38;5;141m\x1b[1m1\x1b[22m proposal\x1b[0m")

    def test_a_producer_session_counts_its_own_questions_without_a_timer(self) -> None:
        producer = staff.StaffRow(staff.StaffId("dd65ec85-c812-4a59-bfa1-2a8c31b8f510"), "producer", "dwight",
                                  staff.StaffRoot(), current_session=staff.StaffId("9616a9a0-bb22-486c-89fd-514d3d7e0804"))
        record = self.home / ".local/state/staff/staff.json"
        _ = record.write_text(staff_text(producer))
        folder = self.home / ".local/state/showrunner" / producer.id / "questions"
        folder.mkdir(parents=True)
        question = folder / "question-project.md"
        item = {"since": "2000-01-01T08:00", "text": "Choose the next project", "question": "Which project comes next?",
                "asked_by": producer.id}
        _ = question.write_text("---\nrecord_type: question\nstatus: open\n"
                                 + f"production_id: {producer.id}\nasked_by: {producer.id}\n"
                                 + f"registration: {json.dumps(item)}\n---\n")
        cache = self.cache.with_name(producer.id)
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertEqual(self.lines(producer.current_session, shell=shell)[-1], "Review: 1 question")
                line, due, *sources = cache.read_text().splitlines()
                self.assertEqual((line, due), ("Review: 1 question", ""))
                self.assertIn(str(question), sources)
                built = cache.stat().st_mtime_ns
                self.assertEqual(self.lines(producer.current_session, shell=shell)[-1], line)
                self.assertEqual(cache.stat().st_mtime_ns, built)
                self.assertFalse(any(line.startswith("Review:") for line in self.lines(producer.id, shell=shell)))
        _ = question.write_text(question.read_text().replace("status: open", "status: closed"))
        self.assertFalse(any(line.startswith("Review:") for line in self.lines(producer.current_session)))

    def file_investigation(self, owner: staff.StaffRow, *, answered: bool = False,
                           read: bool = False) -> investigation.Investigation:
        """File a record in this test's private state folder."""
        with patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.home / ".local/state/showrunner")}):
            item = investigation.file(owner.id, "Find the cause", "What caused this?", waiting_why='The owner must complete the investigation.')
            if answered or read:
                item = investigation.answer(owner.id, item.id, "The cause is known.")
            if read:
                item = investigation.mark_read(owner.id, item.id)
            return item

    def test_investigations_count_the_showrunner_and_its_units_only(self) -> None:
        doc = self.home / "docs/plans/show-production.md"
        child = replace(OWNER, id=staff.StaffId("8895d721-c144-467b-a5c6-3de002566337"), name="child",
                        parent=staff.ReportsTo(OWNER.id), current_session=staff.StaffId("8895d721-c144-467b-a5c6-3de002566337"))
        child_unit = replace(UNIT, id=staff.StaffId("41ea8ccc-37c1-4bb2-9fde-cddaf15d8fb7"), name="child-unit",
                             parent=staff.ReportsTo(child.id), current_session=staff.StaffId("41ea8ccc-37c1-4bb2-9fde-cddaf15d8fb7"))
        _ = (self.home / ".local/state/staff/staff.json").write_text(staff_text(
            replace(OWNER, doc=staff.LiveDoc(remote.local_machine(), doc)), UNIT, PRODUCER, child, child_unit, WORKER))
        _ = self.file_investigation(OWNER, answered=True)
        _ = self.file_investigation(UNIT, answered=True)
        _ = self.file_investigation(UNIT, read=True)
        for excluded in (PRODUCER, child, child_unit, WORKER):
            _ = self.file_investigation(excluded, answered=True)
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertEqual(self.lines(shell=shell)[-1], "Review: 2 investigations")
                self.assertEqual(self.lines(UNIT.current_session, shell=shell)[-1], "Review: 1 investigation")
                self.assertEqual(self.lines(PRODUCER.current_session, shell=shell)[-1], "Review: 1 investigation")
        sources = self.cache.read_text().splitlines()[2:]
        state = self.home / ".local/state/showrunner"
        self.assertIn(str(state / OWNER.id / "investigations"), sources)
        self.assertIn(str(state / UNIT.id / "investigations"), sources)
        self.assertNotIn(str(state / child.id / "investigations"), sources)

    def test_investigation_cache_refreshes_for_new_records_and_read_answers(self) -> None:
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertFalse(any(line.startswith("Review:") for line in self.lines(shell=shell)))
                item = self.file_investigation(OWNER)
                self.assertFalse(any(line.startswith("Review:") for line in self.lines(shell=shell)))
                built = self.cache.stat().st_mtime_ns
                self.assertFalse(any(line.startswith("Review:") for line in self.lines(shell=shell)))
                self.assertEqual(self.cache.stat().st_mtime_ns, built)
                other = self.file_investigation(OWNER, answered=True)
                self.assertEqual(self.lines(shell=shell)[-1], "Review: 1 investigation")
                with patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.home / ".local/state/showrunner")}):
                    _ = investigation.answer(OWNER.id, item.id, "The cause is known.")
                    _ = investigation.mark_read(OWNER.id, item.id)
                    self.assertEqual(self.lines(shell=shell)[-1], "Review: 1 investigation")
                    _ = investigation.mark_read(OWNER.id, other.id)
                self.assertFalse(any(line.startswith("Review:") for line in self.lines(shell=shell)))

    def test_investigation_counts_follow_questions_in_the_line(self) -> None:
        self.assertEqual(footer_counts.counts_line(footer_counts.FooterCounts(questions=1, investigations=2, changes=3)),
                         "Review: 1 question, 2 investigations, 3 changes")
        self.assertEqual(footer_counts.total([footer_counts.FooterCounts(investigations=1),
                                             footer_counts.FooterCounts(investigations=2)]).investigations, 3)

    def test_a_showrunner_without_a_document_counts_and_watches_its_investigations(self) -> None:
        _ = (self.home / ".local/state/staff/staff.json").write_text(staff_text(OWNER, UNIT))
        _ = self.file_investigation(UNIT, answered=True)
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertFalse(any(line.startswith("Review:") for line in self.lines(shell=shell)))
                item = self.file_investigation(OWNER, answered=True)
                self.assertEqual(self.lines(shell=shell)[-1], "Review: 1 investigation")
                path = self.home / ".local/state/showrunner" / OWNER.id / "investigations"
                sources = self.cache.read_text().splitlines()[2:]
                self.assertIn(str(path), sources)
                self.assertIn(str(path / f"{item.id}.md"), sources)
                (path / f"{item.id}.md").unlink()


    def test_a_unit_session_shows_its_source_counts_and_refreshes_only_its_cache(self) -> None:
        unit = replace(UNIT, current_session=staff.StaffId("73073af3-56ea-48e9-8548-a39963c92e53"))
        other = replace(UNIT, id=staff.StaffId("c5214833-d70b-4058-983f-c851b92d0350"), name="other",
                        current_session=staff.StaffId("0ccfca18-c7d4-434b-9ea6-27c0bf484f10"))
        doc = self.home / "docs/plans/show-production.md"
        folder = self.home / "issues"
        folder.mkdir()
        listing = self.home / "change-review - show.md"
        _ = listing.write_text(
            "## To review\n\n| # | Change | How to check | Producer |\n"
            + "| --- | --- | --- | --- |\n"
            + f"| C1 | Own | Read | {unit.id} |\n| C2 | Other | Read | {other.id} |\n"
            + "| C3 | Legacy | Read | |\n")
        efficiency = self.home / "efficiency.md"
        _ = efficiency.write_text(
            f"- 2026-11-12 config: Own [by: {unit.id}] — proposed\n"
            + f"- 2026-11-12 config: Other [by: {other.id}] — deferred\n"
            + "- 2026-11-12 config: Legacy — proposed\n")
        _ = self.ledger.write_text("- 2026-11-12 Legacy plan — proposed\n")
        _ = doc.write_text(doc.read_text() + f"- **Change review:** {listing}\n"
                           + f"- **Proposals:** {folder}\n- **Efficiency ledger:** {efficiency}\n")
        record = self.home / ".local/state/staff/staff.json"
        for source in (unit, other):
            fields = {"since": "2000-01-01T08:00", "text": source.name, "question": "Choose the route?",
                      "asked_by": source.id}
            _ = (folder / f"question-{source.id}.md").write_text(
                "---\nrecord_type: question\nstatus: open\n"
                + f"production_id: {OWNER.id}\nasked_by: {source.id}\n"
                + f"registration: {json.dumps(fields)}\n---\n")
            _ = (folder / f"proposal-{source.id}.md").write_text(
                f"---\nstatus: open\ntags: [proposal]\nproposed_by: {source.id}\n---\n")
        reminder = self.home / ".local/state/showrunner/outstanding" / f"{OWNER.id}.json"
        reminder.parent.mkdir(parents=True, exist_ok=True)
        _ = reminder.write_text(json.dumps([{"since": "2000-01-01T08:00", "text": "Legacy reminder"}]))
        own_cache = self.cache.with_name(unit.id)
        other_cache = self.cache.with_name(other.id)
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        for cache in (self.cache, other_cache):
            _ = cache.write_text(f"Review: 99 proposals\n\n{record}\n{doc}\n")
            os.utime(cache, ns=(1, 1))
        explicit_session = unit.to_json()
        default_session = explicit_session.copy()
        del default_session["current_session"]
        for unit_fields, session_id, previous_session in (
                (explicit_session, unit.current_session, unit.id),
                (default_session, unit.id, unit.current_session)):
            _ = record.write_text(json.dumps({"schema": 1, "rows": [
                replace(OWNER, doc=staff.LiveDoc(remote.local_machine(), doc)).to_json(),
                unit_fields, other.to_json(), WORKER.to_json()]}))
            for shell in SHELLS:
                with self.subTest(session_id=session_id, shell=shell):
                    before = {cache: cache.stat().st_mtime_ns for cache in (self.cache, other_cache)}
                    self.assertEqual(self.lines(session_id, shell=shell)[-1],
                                     "Review: 1 question, 1 change, 1 efficiency, 1 proposal")
                    self.assertEqual({cache: cache.stat().st_mtime_ns for cache in before}, before)
                    line, due, *sources = own_cache.read_text().splitlines()
                    self.assertEqual((line, due), ("Review: 1 question, 1 change, 1 efficiency, 1 proposal", ""))
                    for path in (record, doc, listing, efficiency, folder / f"question-{unit.id}.md"):
                        self.assertIn(str(path), sources)
                    built = own_cache.stat().st_mtime_ns
                    self.assertEqual(self.lines(session_id, shell=shell)[-1], line)
                    self.assertEqual(own_cache.stat().st_mtime_ns, built)
                    self.assertFalse(any(line.startswith("Review:") for line in self.lines(previous_session, shell=shell)))
                    self.assertFalse(any(line.startswith("Review:") for line in self.lines(WORKER.current_session, shell=shell)))
                    _ = efficiency.write_text(efficiency.read_text()
                                              + f"- 2026-11-12 config: More [by: {unit.id}] — proposed\n")
                    self.assertEqual(self.lines(session_id, shell=shell)[-1],
                                     "Review: 1 question, 1 change, 2 efficiency, 1 proposal")
                    self.assertEqual(self.lines(shell=shell)[-1],
                                     "Review: 2 questions, 3 changes, 3 efficiency, 3 proposals")
                    _ = efficiency.write_text(efficiency.read_text().split("- 2026-11-12 config: More")[0])

    def test_the_row_counts_efficiency_and_refreshes_when_the_ledger_changes(self) -> None:
        ledger = self.home / "efficiency.md"
        doc = self.home / "docs/plans/show-production.md"
        _ = doc.write_text(doc.read_text(encoding="utf-8") + f"- **Efficiency ledger:** {ledger}\n",
                           encoding="utf-8")
        _ = self.ledger.write_text("- 2026-10-19 Faster tests (tests.md) — proposed\n", encoding="utf-8")
        self.questions({"since": "2026-10-19T04:00", "text": "Review the study"})
        for shell in SHELLS:
            with self.subTest(shell=shell):
                _ = ledger.write_text("- 2026-10-19 config: First — proposed\n"
                                      + "- 2026-10-19 messages: Second — deferred\n"
                                      + "- 2026-10-19 rust: Done — accepted, applied\n", encoding="utf-8")
                self.assertEqual(self.lines(shell=shell)[-1],
                                 "Review: 1 question, 1 efficiency, 1 proposal")
                _ = ledger.write_text("- 2026-10-19 config: First — accepted, applied\n"
                                      + "- 2026-10-19 messages: Second — deferred\n", encoding="utf-8")
                self.assertEqual(self.lines(shell=shell)[-1],
                                 "Review: 1 question, 1 proposal")

    def test_nothing_counted_shows_no_row(self) -> None:
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(self.cache.read_text(encoding="utf-8").splitlines()[:2], ["", ""])

    def test_assignment_refreshes_counts_in_its_process_and_reuses_the_cache(self) -> None:
        from scripts.agents import pane_record

        self.questions({"since": "2026-10-16T19:00", "text": "A"})
        environment = {"HOME": str(self.home),
                       "FOR_YOU_ACTIONS_DIR": str(fixture_actions(self.home)),
                       "REBUILD_NEEDS_DIR": str(self.home / ".local/state/rebuild/needs"),
                       "STATUSLINE_SYSTEM": "Linux",
                       "CONF_DIR": str(self.configuration), "XDG_CONFIG_HOME": str(self.home / ".config"),
                       "USER_ZONE": USER_ZONE.key,
                       "STAFF_FILE": str(self.home / ".local/state/staff/staff.json"),
                       "NOTIFIER_STATE_DIR": str(self.home / ".local/state/notifier"),
                       "SHOWRUNNER_STATE_DIR": str(self.home / ".local/state/showrunner")}
        with patch.dict(os.environ, environment), \
                patch.object(rebuild_row, "DEFAULT_CONFIG", self.runtime / "config/statusline.conf"), \
                patch.object(pane_record, "RECORD_DIR", self.home / "pane-records"), \
                patch.object(counts_row, "write", wraps=counts_row.write) as refresh, \
                patch.object(os, "execvp") as render, \
                patch.object(subprocess, "Popen") as child:
            for reading in ("first", "cached"):
                with self.subTest(reading=reading), \
                        patch.object(sys, "stdin", io.StringIO(json.dumps({"session_id": OWNER.current_session}))), \
                        patch.object(sys, "argv", ["assignment.py", "--arg", "pwd", str(self.home)]), \
                        patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened:
                    assignment.main()
                    arguments = cast(list[str], render.call_args.args[1])
                    position = arguments.index("counts")
                    self.assertEqual(arguments[position + 1], f"{OWNER.current_session} Review: 1 question\n")
                    self.assertEqual(refresh.call_count, 1)
                    child.assert_not_called()
                    if reading == "cached":
                        self.assertEqual(sum(call.args[0] == self.cache for call in opened.call_args_list), 1)
                    for path in self.cache.read_text(encoding="utf-8").splitlines()[2:-1]:
                        self.assertTrue(Path(path).is_relative_to(self.home), path)

            for damage, due in (("text", "damaged"), ("too many digits", "9" * 5000)):
                _ = self.cache.write_text(
                    f"Review: 99 questions\n{due}\n{assignment.REVIEW_COUNTS_VERSION}\n", encoding="utf-8")
                before = refresh.call_count
                with self.subTest(deadline=damage), \
                        patch.object(sys, "stdin", io.StringIO(json.dumps({"session_id": OWNER.current_session}))), \
                        patch.object(sys, "argv", ["assignment.py", "--arg", "pwd", str(self.home)]):
                    render.reset_mock()
                    assignment.main()
                    render.assert_called_once()
                    arguments = cast(list[str], render.call_args.args[1])
                    self.assertEqual(arguments[arguments.index("counts") + 1],
                                     f"{OWNER.current_session} Review: 1 question\n")
                    self.assertEqual(refresh.call_count, before + 1)
                    child.assert_not_called()

            _ = Path(environment["STAFF_FILE"]).write_text(staff_text(OWNER, UNIT), encoding="utf-8")
            for owner, writer, expected in (
                    (UNIT, "write_unit", ""),
                    (OWNER, "write", f"{OWNER.current_session} Review: 99 questions\n")):
                cache = self.cache.with_name(owner.id)
                _ = cache.write_text(
                    f"Review: 99 questions\n0\n{assignment.REVIEW_COUNTS_VERSION}\n", encoding="utf-8")
                with self.subTest(failed_refresh=owner.kind), \
                        patch.object(counts_row, writer, side_effect=staff.StaffRefused("fixture refusal")), \
                        patch.object(sys, "stdin", io.StringIO(json.dumps({"session_id": owner.current_session}))), \
                        patch.object(sys, "argv", ["assignment.py", "--arg", "pwd", str(self.home)]):
                    render.reset_mock()
                    assignment.main()
                    render.assert_called_once()
                    arguments = cast(list[str], render.call_args.args[1])
                    self.assertEqual(arguments[arguments.index("counts") + 1], expected)
                    child.assert_not_called()

    def test_failed_reads_retry_and_restore_the_full_row(self) -> None:
        _ = self.ledger.write_text("- 2026-10-16 Idea (idea.md) — proposed\n", encoding="utf-8")
        self.questions({"since": "2026-10-16T19:00", "text": "A"})
        config = self.home / "config"
        config.mkdir()
        _ = (config / "statusline.conf").write_text("# whole: 1..\ncounts.retry_seconds=7\n", encoding="utf-8")
        instance = self.home / f".local/state/notifier/showrunner-{OWNER.id}"
        record = self.home / ".local/state/staff/staff.json"
        saved = record.read_text(encoding="utf-8")
        environment = {"HOME": str(self.home), "STAFF_FILE": str(record), "CONF_DIR": str(config),
                       "SHOWRUNNER_STATE_DIR": str(self.cache.parent.parent)}
        failures = (OSError("unreadable row"), ValueError("invalid row"),
                    showrunner_footer.FooterError("unreadable footer"), None)
        for failure in failures:
            with self.subTest(failure=type(failure).__name__ if failure else "unreadable staff"):
                # The next shell render occurs after the retry without a wait.
                now = int(time.time()) - 100
                with patch.dict(os.environ, environment), ExitStack() as mocks:
                    if failure is None:
                        _ = record.write_text("{", encoding="utf-8")
                    else:
                        _ = mocks.enter_context(patch.object(counts_row, "row", side_effect=failure))
                    _ = mocks.enter_context(patch.object(time, "time", return_value=now))
                    cache = counts_row.write(instance)
                built = cache.stat().st_mtime_ns
                _ = record.write_text(saved, encoding="utf-8")
                os.utime(record, ns=(built - 1, built - 1))
                line, due, *sources = cache.read_text(encoding="utf-8").splitlines()
                self.assertEqual(line, "")
                self.assertEqual(due, str(now + 7))
                self.assertEqual(sources[:-1], [str(instance / "conf"), str(record)])
                self.assertEqual(self.lines()[-1], "Review: 1 question, 1 proposal")
                self.assertEqual(cache.read_text(encoding="utf-8").splitlines()[:2],
                                 ["Review: 1 question, 1 proposal", ""])

    def test_failed_proposal_and_question_files_retry_and_remain_watched(self) -> None:
        folder = self.home / "issues"
        folder.mkdir()
        doc = self.home / "docs/plans/show-production.md"
        document = doc.read_text()
        question_folder = self.cache.parent.parent / OWNER.id / "questions"
        question_folder.mkdir(parents=True)
        config = self.home / "config"
        self.configure_review_sources(config)
        _ = (config / "statusline.conf").write_text("# whole: 1..\ncounts.retry_seconds=7\n")
        instance = self.home / f".local/state/notifier/showrunner-{OWNER.id}"
        environment = {"HOME": str(self.home), "STAFF_FILE": str(self.home / ".local/state/staff/staff.json"),
                       "CONF_DIR": str(config), "SHOWRUNNER_STATE_DIR": str(self.cache.parent.parent)}
        proposal = f"---\nstatus: open\ntags: [proposal]\nproposed_by: {OWNER.id}\n---\n# Proposal\n"
        fields = {"since": "2000-01-01T08:00", "text": "Choose", "question": "Which?", "asked_by": OWNER.id}
        question = (f"---\nrecord_type: question\nstatus: open\nproduction_id: {OWNER.id}\n"
                    + f"asked_by: {OWNER.id}\nregistration: {json.dumps(fields)}\n---\n# Choose\n")
        open_path = Path.open
        for failure in ("unreadable proposal", "invalid proposal encoding", "unreadable question",
                        "invalid question encoding", "malformed question", "invalid registration",
                        # A proposal file is read once for its frontmatter; the late read is its body.
                        "late unreadable proposal", "late unreadable question",
                        "invalid proposal urgency", "invalid proposal date"):
            with self.subTest(failure=failure):
                for previous in (*folder.glob("*.md"), *question_folder.glob("*.md")):
                    previous.unlink()
                is_question = "question" in failure or failure == "invalid registration"
                _ = doc.write_text(document if is_question else document + f"- **Proposals:** {folder}\n")
                store = question_folder if is_question else folder
                path = store / ("question-choice.md" if is_question else "proposal.md")
                saved = question if is_question else proposal
                _ = path.write_text(saved)
                if "encoding" in failure:
                    _ = path.write_bytes(b"\xff")
                elif failure == "malformed question":
                    _ = path.write_text("---\nrecord_type: question\n")
                elif failure == "invalid registration":
                    _ = path.write_text(saved.replace(json.dumps(fields), "{"))
                elif failure == "invalid proposal urgency":
                    _ = path.write_text(saved.replace("status: open", "status: open\nreview_urgency: invalid"))
                elif failure == "invalid proposal date":
                    _ = path.write_text(saved.replace("status: open", "status: open\ndate_created: invalid"))

                reads = 0

                def read(path_to_read: Path, mode: str = "r", buffering: int = -1, encoding: str | None = None,
                         errors: str | None = None, newline: str | None = None) -> TextIO:
                    nonlocal reads
                    if path_to_read == path:
                        reads += 1
                        if failure.startswith("unreadable") or (failure.startswith("late unreadable") and reads > 1):
                            raise PermissionError(f"{path}: unreadable")
                    return cast(TextIO, open_path(path_to_read, mode, buffering, encoding, errors, newline))

                now = int(time.time()) - 100
                with patch.dict(os.environ, environment), patch.object(Path, "open", read), \
                        patch.object(time, "time", return_value=now):
                    cache = counts_row.write(instance)
                line, due, *sources = cache.read_text().splitlines()
                self.assertEqual((line, due), ("", str(now + 7)))
                self.assertIn(str(path), sources)
                self.assertIn(str(doc), sources)
                self.assertIn(str(store), sources)
                _ = path.write_text(saved)
                self.assertEqual(self.lines()[-1], "Review: 1 question" if is_question else "Review: 1 proposal")
                self.assertEqual(cache.read_text().splitlines()[1], "")
                path.unlink()

    def test_a_refresh_reads_each_proposal_file_once(self) -> None:
        from scripts.production import issues

        folder = self.home / "issues"
        folder.mkdir()
        doc = self.home / "docs/plans/show-production.md"
        _ = doc.write_text(doc.read_text() + f"- **Proposals:** {folder}\n")
        for name in ("first", "second"):
            _ = (folder / f"{name}.md").write_text(
                f"---\nstatus: open\ntags: [proposal]\nproposed_by: {OWNER.id}\n---\n# {name}\n")
        instance = self.home / f".local/state/notifier/showrunner-{OWNER.id}"
        environment = {"HOME": str(self.home), "STAFF_FILE": str(self.home / ".local/state/staff/staff.json"),
                       "SHOWRUNNER_STATE_DIR": str(self.cache.parent.parent)}
        frontmatter = issues.frontmatter
        reads: list[Path] = []

        def read(path: Path, *, sources: list[Path] | None = None, keys: frozenset[str] = ALL_FIELDS,
                 select: Callable[[Issue], bool] | None = None) -> dict[str, list[str]]:
            reads.append(path)
            return frontmatter(path, sources=sources, keys=keys, select=select)

        with patch.dict(os.environ, environment), patch.object(issues, "frontmatter", read):
            cache = counts_row.write(instance)
        self.assertEqual(cache.read_text().splitlines()[0], "Review: 2 proposals")
        self.assertEqual(sorted(reads), [folder / "first.md", folder / "second.md"])

    def test_failed_change_lists_retry_and_remain_watched(self) -> None:
        listing = self.home / f"change-review - {OWNER.name}.md"
        saved = "## To review\n\n| # | Change | Urgency |\n| --- | --- | --- |\n| C1 | First | normal |\n"
        doc = self.home / "docs/plans/show-production.md"
        _ = doc.write_text(doc.read_text() + f"- **Change review:** {listing}\n")
        config = self.home / "config"
        self.configure_review_sources(config)
        _ = (config / "statusline.conf").write_text("# whole: 1..\ncounts.retry_seconds=7\n")
        instance = self.home / f".local/state/notifier/showrunner-{OWNER.id}"
        environment = {"HOME": str(self.home), "STAFF_FILE": str(self.home / ".local/state/staff/staff.json"),
                       "CONF_DIR": str(config), "SHOWRUNNER_STATE_DIR": str(self.cache.parent.parent)}
        open_path = Path.open
        for failure in ("unreadable", "invalid encoding", "malformed table", "invalid urgency", "invalid merge date"):
            with self.subTest(failure=failure):
                _ = listing.write_text(saved)
                if failure == "invalid encoding":
                    _ = listing.write_bytes(b"\xff")
                elif failure == "malformed table":
                    _ = listing.write_text("# Missing table\n")
                elif failure == "invalid urgency":
                    _ = listing.write_text(saved.replace("normal", "invalid"))
                elif failure == "invalid merge date":
                    _ = listing.write_text(saved.replace("Urgency |", "Urgency | Merged |")
                                           .replace("--- | --- | --- |", "--- | --- | --- | --- |")
                                           .replace("normal |", "normal | invalid |"))

                def read(path: Path, mode: str = "r", buffering: int = -1, encoding: str | None = None,
                         errors: str | None = None, newline: str | None = None) -> TextIO:
                    if path == listing and failure == "unreadable":
                        raise PermissionError(f"{path}: unreadable")
                    return cast(TextIO, open_path(path, mode, buffering, encoding, errors, newline))

                now = int(time.time()) - 100
                with patch.dict(os.environ, environment), patch.object(Path, "open", read), \
                        patch.object(time, "time", return_value=now):
                    cache = counts_row.write(instance)
                line, due, *sources = cache.read_text().splitlines()
                self.assertEqual((line, due), ("", str(now + 7)))
                self.assertIn(str(listing), sources)
                self.assertIn(str(doc), sources)
                _ = listing.write_text(saved)
                self.assertEqual(self.lines()[-1], "Review: 1 change")
                self.assertEqual(cache.read_text().splitlines()[1], "")

    def test_failed_change_routing_reads_retry_and_remain_watched(self) -> None:
        from scripts.production import change_routing

        doc = self.home / "docs/plans/show-production.md"
        document = doc.read_text()
        config = self.home / "config"
        self.configure_review_sources(config)
        _ = (config / "statusline.conf").write_text("# whole: 1..\ncounts.retry_seconds=7\n")
        links = self.home / "links"
        links.mkdir()
        instance = self.home / f".local/state/notifier/showrunner-{OWNER.id}"
        environment = {"HOME": str(self.home), "STAFF_FILE": str(self.home / ".local/state/staff/staff.json"),
                       "CONF_DIR": str(config), "SHOWRUNNER_STATE_DIR": str(self.cache.parent.parent),
                       "REVIEW_LINKS_ROOT": str(links)}
        read_text = Path.read_text
        list_owner = change_routing.StaffRouting.list_owner
        for failure in ("validation", "question", "legacy document", "invalid delivery JSON"):
            with self.subTest(failure=failure):
                legacy = failure == "legacy document"
                listing = self.home / ("legacy.md" if legacy else f"change-review - {OWNER.name}.md")
                _ = listing.write_text("## To review\n\n| # | Change |\n| --- | --- |\n| C1 | First |\n")
                _ = doc.write_text(document + f"- **Change review:** {listing}\n")
                delivery = change_routing.delivery_path(links, listing, "C1")
                fields = ({"question": {"question_id": "q1", "text": "Why?"}} if failure == "question"
                          else {"validation": {"state": "sent", "attempt": "a1"}})
                if not legacy:
                    _ = delivery.write_text("{" if failure == "invalid delivery JSON" else json.dumps(fields))
                failed = doc if legacy else delivery
                routing = False

                def owner(router: change_routing.StaffRouting, path: Path) -> str:
                    nonlocal routing
                    routing = True
                    try:
                        return list_owner(router, path)
                    finally:
                        routing = False

                def read(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
                    if path == failed and failure != "invalid delivery JSON" and (not legacy or routing):
                        raise PermissionError(f"{path}: unreadable")
                    return read_text(path, encoding=encoding, errors=errors)

                now = int(time.time()) - 100
                with patch.dict(os.environ, environment), patch.object(Path, "read_text", read), \
                        patch.object(change_routing.StaffRouting, "list_owner", owner), \
                        patch.object(time, "time", return_value=now):
                    cache = counts_row.write(instance)
                line, due, *sources = cache.read_text().splitlines()
                self.assertEqual((line, due), ("", str(now + 7)))
                self.assertIn(str(failed), sources)
                if not legacy:
                    delivery.unlink()
                self.assertEqual(self.lines()[-1], "Review: 1 change")
                self.assertEqual(cache.read_text().splitlines()[1], "")
                listing.unlink()

    def test_failed_source_folders_retry_and_missing_folders_are_optional(self) -> None:
        doc = self.home / "docs/plans/show-production.md"
        document = doc.read_text()
        config = self.home / "config"
        self.configure_review_sources(config)
        _ = (config / "statusline.conf").write_text("# whole: 1..\ncounts.retry_seconds=7\n")
        lists, links, proposals = (self.home / name for name in ("lists", "links", "proposals"))
        questions = self.cache.parent.parent / OWNER.id / "questions"
        folders = (lists, links, proposals, questions)
        for folder in folders:
            folder.mkdir(parents=True)
        instance = self.home / f".local/state/notifier/showrunner-{OWNER.id}"
        environment = {"HOME": str(self.home), "STAFF_FILE": str(self.home / ".local/state/staff/staff.json"),
                       "CONF_DIR": str(config), "SHOWRUNNER_STATE_DIR": str(self.cache.parent.parent),
                       "REVIEW_LINKS_ROOT": str(links), "CHANGE_REVIEW_DIR": str(lists)}
        iterdir = Path.iterdir
        for folder in folders:
            with self.subTest(folder=folder.name):
                # The proposals field also selects the canonical question folder.
                _ = doc.write_text(document + (f"- **Proposals:** {proposals}\n" if folder == proposals else ""))

                def paths(path: Path):
                    if path == folder:
                        raise PermissionError(str(path))
                    return iterdir(path)

                now = int(time.time()) - 100
                with patch.dict(os.environ, environment), patch.object(Path, "iterdir", paths), \
                        patch.object(time, "time", return_value=now):
                    cache = counts_row.write(instance)
                line, due, *sources = cache.read_text().splitlines()
                self.assertEqual((line, due), ("", str(now + 7)))
                self.assertIn(str(folder), sources)
                folder.rmdir()
                with patch.dict(os.environ, environment):
                    cache = counts_row.write(instance)
                self.assertEqual(cache.read_text().splitlines()[:2], ["", ""])
                folder.mkdir(parents=True)

    def test_unreadable_routing_config_retries_and_keeps_the_config_source(self) -> None:
        config = self.home / "config"
        self.configure_review_sources(config)
        _ = (config / "statusline.conf").write_text("# whole: 1..\ncounts.retry_seconds=7\n")
        settings = config / "change_review.conf"
        instance = self.home / f".local/state/notifier/showrunner-{OWNER.id}"
        environment = {"HOME": str(self.home), "STAFF_FILE": str(self.home / ".local/state/staff/staff.json"),
                       "CONF_DIR": str(config), "SHOWRUNNER_STATE_DIR": str(self.cache.parent.parent),
                       "CHANGE_REVIEW_DIR": "", "REVIEW_LINKS_ROOT": ""}
        read_text = Path.read_text

        def read(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            if path == settings:
                raise PermissionError(str(path))
            return read_text(path, encoding=encoding, errors=errors)

        now = int(time.time()) - 100
        with patch.dict(os.environ, environment), patch.object(Path, "read_text", read), \
                patch.object(time, "time", return_value=now):
            cache = counts_row.write(instance)
        line, due, *sources = cache.read_text().splitlines()
        self.assertEqual((line, due), ("", str(now + 7)))
        self.assertIn(str(settings), sources)
        with patch.dict(os.environ, environment):
            cache = counts_row.write(instance)
        self.assertEqual(cache.read_text().splitlines()[:2], ["", ""])

    def test_later_config_failure_does_not_count_a_committed_list_directory(self) -> None:
        config = self.home / "config"
        self.configure_review_sources(config)
        _ = (config / "statusline.conf").write_text("# whole: 1..\ncounts.retry_seconds=7\n")
        live, committed, links = (self.home / name for name in ("live", "committed", "links"))
        for folder in (live, committed, links):
            folder.mkdir()
        settings = config / "change_review.conf"
        text = f"lists_directory={committed}\nreview_links_directory={links}\n"
        _ = settings.write_text(text)
        for arguments in (("init", "--quiet"), ("add", settings.name), ("commit", "--quiet", "-m", "Save fixture settings")):
            _ = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Test",
                                "-c", "user.email=test@example.invalid", *arguments],
                               cwd=config, capture_output=True, text=True, check=True)
        _ = settings.write_text(text.replace(str(committed), str(live)))
        listing = live / f"change-review - {OWNER.name}.md"
        stale = committed / listing.name
        table = "## To review\n\n| # | Change |\n| --- | --- |\n| C1 | First |\n"
        _ = listing.write_text(table)
        _ = stale.write_text(table.replace("C1", "C2"))
        doc = self.home / "docs/plans/show-production.md"
        document = doc.read_text()
        instance = self.home / f".local/state/notifier/showrunner-{OWNER.id}"
        environment = {"HOME": str(self.home), "STAFF_FILE": str(self.home / ".local/state/staff/staff.json"),
                       "CONF_DIR": str(config), "SHOWRUNNER_STATE_DIR": str(self.cache.parent.parent),
                       "CHANGE_REVIEW_DIR": "", "REVIEW_LINKS_ROOT": ""}
        read_text = Path.read_text
        now = int(time.time()) - 100
        for field, failed_read in ((str(listing), 4), ("", 1)):
            with self.subTest(field=field, failed_read=failed_read):
                _ = doc.write_text(document + f"- **Change review:** {field}\n")
                reads = 0

                def read(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
                    nonlocal reads
                    if path == settings:
                        reads += 1
                        if reads == failed_read:
                            raise PermissionError(str(path))
                    return read_text(path, encoding=encoding, errors=errors)

                with patch.dict(os.environ, environment), patch.object(Path, "read_text", read), \
                        patch.object(time, "time", return_value=now):
                    cache = counts_row.write(instance)
                line, due, *sources = cache.read_text().splitlines()
                self.assertGreaterEqual(reads, failed_read)
                self.assertEqual((line, due), ("", str(now + 7)))
                self.assertIn(str(settings), sources)
                self.assertIn(str(doc), sources)
                if field:
                    self.assertIn(str(listing), sources)
                self.assertNotIn(str(stale), sources)
                with patch.dict(os.environ, environment):
                    cache = counts_row.write(instance)
                self.assertEqual(cache.read_text().splitlines()[:2], ["Review: 1 change", ""])

    def test_unreadable_ledgers_retry_while_footer_readers_keep_available_counts(self) -> None:
        from scripts.production import footer_counts

        efficiency = self.home / "efficiency.md"
        doc = self.home / "docs/plans/show-production.md"
        _ = doc.write_text(doc.read_text() + f"- **Efficiency ledger:** {efficiency}\n")
        _ = self.ledger.write_text("- 2026-10-19 Faster tests (idea.md) — proposed\n")
        _ = efficiency.write_text("- 2026-10-19 Tests — proposed\n")
        detail = self.home / "idea.md"
        _ = detail.write_text("Written 2026-10-19 by writer.\n")
        instance = self.home / f".local/state/notifier/showrunner-{OWNER.id}"
        environment = {"HOME": str(self.home), "STAFF_FILE": str(self.home / ".local/state/staff/staff.json"),
                       "SHOWRUNNER_STATE_DIR": str(self.cache.parent.parent)}
        read_text = Path.read_text
        for path in (self.ledger, efficiency, detail):
            with self.subTest(path=path.name):
                def read(path_to_read: Path, encoding: str | None = None, errors: str | None = None) -> str:
                    if path_to_read == path:
                        raise PermissionError(f"{path}: unreadable")
                    return read_text(path_to_read, encoding=encoding, errors=errors)

                with patch.dict(os.environ, environment), patch.object(Path, "read_text", read):
                    cache = counts_row.write(instance)
                    counts = footer_counts.read_counts(doc)
                line, due, *sources = cache.read_text().splitlines()
                self.assertEqual(line, "")
                self.assertTrue(due.isdigit())
                self.assertIn(str(path), sources)
                expected = (0, 1) if path == self.ledger else (1, 0) if path == efficiency else (1, 1)
                self.assertEqual((counts.proposals, counts.efficiency), expected)

    def test_unusable_retry_config_writes_a_cache_and_refreshes_after_a_config_fix(self) -> None:
        self.questions({"since": "2026-10-16T19:00", "text": "A"})
        config = self.home / "config"
        config.mkdir()
        settings = config / "statusline.conf"
        instance = self.home / f".local/state/notifier/showrunner-{OWNER.id}"
        record = self.home / ".local/state/staff/staff.json"
        saved = record.read_text(encoding="utf-8")
        doc = self.home / "docs/plans/show-production.md"
        saved_doc = doc.read_text(encoding="utf-8")
        environment = {"HOME": str(self.home), "STAFF_FILE": str(record), "CONF_DIR": str(config),
                       "SHOWRUNNER_STATE_DIR": str(self.cache.parent.parent)}
        for failure in ("exception", "unreadable staff", "staff repair", "doc repair"):
            with self.subTest(failure=failure):
                _ = settings.write_text("# whole: 1..\ncounts.retry_seconds=invalid\n", encoding="utf-8")
                try:
                    with patch.dict(os.environ, environment), ExitStack() as mocks:
                        if failure == "exception":
                            _ = mocks.enter_context(patch.object(counts_row, "row", side_effect=OSError("unreadable row")))
                        elif failure == "doc repair":
                            _ = doc.write_bytes(b"\xff")
                        else:
                            _ = record.write_text("{", encoding="utf-8")
                        cache = counts_row.write(instance)
                finally:
                    _ = record.write_text(saved, encoding="utf-8")
                built = cache.stat().st_mtime_ns
                os.utime(record, ns=(built - 1, built - 1))
                line, due, *sources = cache.read_text(encoding="utf-8").splitlines()
                self.assertEqual((line, due), ("", ""))
                self.assertIn(str(settings), sources)
                self.assertIn(str(record), sources)
                self.assertFalse(any(line.startswith("Review:") for line in self.lines()))
                self.assertEqual(cache.stat().st_mtime_ns, built)
                if failure == "staff repair":
                    os.utime(record, ns=(built + 10**9, built + 10**9))
                elif failure == "doc repair":
                    _ = doc.write_text(saved_doc, encoding="utf-8")
                    os.utime(doc, ns=(built + 10**9, built + 10**9))
                else:
                    _ = settings.write_text("# whole: 1..\ncounts.retry_seconds=7\n", encoding="utf-8")
                    os.utime(settings, ns=(built + 10**9, built + 10**9))
                self.assertEqual(self.lines()[-1], "Review: 1 question")

    def test_inactive_productions_watch_sources_without_a_retry(self) -> None:
        config = self.home / "config"
        config.mkdir()
        _ = (config / "statusline.conf").write_text("# whole: 1..\ncounts.retry_seconds=7\n", encoding="utf-8")
        instance = self.home / f".local/state/notifier/showrunner-{OWNER.id}"
        record = self.home / ".local/state/staff/staff.json"
        doc = self.home / "docs/plans/show-production.md"
        missing = doc.parent / "missing/production.md"
        _ = doc.write_text("> **Status: PRODUCTION — wrapped**\n", encoding="utf-8")
        states = (("wrapped", staff.WrappedDoc(remote.local_machine(), doc), doc),
                  ("wrapped missing doc", staff.WrappedDoc(remote.local_machine(), missing), doc.parent),
                  ("no doc", staff.DocUnfilled(), None),
                  ("wrapped status", staff.LiveDoc(remote.local_machine(), doc), doc))
        environment = {"HOME": str(self.home), "STAFF_FILE": str(record), "CONF_DIR": str(config),
                       "SHOWRUNNER_STATE_DIR": str(self.cache.parent.parent)}
        self.cache.parent.mkdir()
        read_started = 10**18
        source_time = read_started - 10**9
        for name, location, watched in states:
            with self.subTest(state=name):
                _ = record.write_text(staff_text(replace(OWNER, doc=location)), encoding="utf-8")
                expected = {instance / "conf", record, self.cache.parent.parent}
                if watched is not None:
                    expected.add(watched)
                # Put the first shell render after the count read, even on a coarse clock.
                for path in expected:
                    os.utime(path, ns=(source_time, source_time))
                with patch.dict(os.environ, environment), patch.object(time, "time_ns", return_value=read_started):
                    cache = counts_row.write(instance)
                line, due, *sources = cache.read_text(encoding="utf-8").splitlines()
                self.assertEqual((line, due), ("", ""))
                self.assertEqual(set(sources[:-1]), {str(path) for path in expected})
                built = cache.stat().st_mtime_ns
                watched_mtimes = {path: path.stat().st_mtime_ns for path in expected}
                self.assertFalse(any(line.startswith("Review:") for line in self.lines()))
                self.assertEqual(cache.stat().st_mtime_ns, built)
                self.assertEqual({path: path.stat().st_mtime_ns for path in expected}, watched_mtimes)

    def test_the_cache_is_rebuilt_only_when_a_file_it_was_read_from_changes(self) -> None:
        self.questions({"since": "2026-10-16T19:00", "text": "A"})
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertEqual(self.lines(shell=shell)[-1], "Review: 1 question")
                built = self.cache.stat().st_mtime_ns
                self.assertEqual(self.lines(shell=shell)[-1], "Review: 1 question")
                self.assertEqual(self.cache.stat().st_mtime_ns, built)
                self.questions({"since": "2026-10-16T19:00", "text": "A"}, {"since": "2026-10-16T19:00", "text": "B"})
                self.assertEqual(self.lines(shell=shell)[-1], "Review: 2 questions")
                # The ledger did not exist, so its folder stands in until it appears.
                _ = self.ledger.write_text("- 2026-10-16 Idea (idea.md) — proposed\n", encoding="utf-8")
                self.assertEqual(self.lines(shell=shell)[-1], "Review: 2 questions, 1 proposal")
                self.ledger.unlink()
                self.questions({"since": "2026-10-16T19:00", "text": "A"})

    def test_a_deferred_question_joins_the_row_when_its_time_comes(self) -> None:
        later = datetime.now(USER_ZONE) + timedelta(hours=1)
        outstanding = self.home / ".local/state/showrunner" / OWNER.id / "questions/question-fixture-0.md"
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.questions({"since": "2026-10-16T19:00", "text": "A", "after": later.strftime("%Y-%m-%dT%H:%M")})
                self.assertEqual(len(self.lines(shell=shell)), 1)
                row, due, *read_from = self.cache.read_text(encoding="utf-8").splitlines()
                self.assertEqual((row, int(due)), ("", int(later.replace(second=0, microsecond=0).timestamp())))
                # The hour has passed: the item's time and the cache's due second move back, each file kept older.
                built = self.cache.stat().st_mtime_ns
                self.questions({"since": "2026-10-16T19:00", "text": "A", "after": "2026-10-16T19:00"})
                os.utime(outstanding, ns=(built - 10**9, built - 10**9))
                _ = self.cache.write_text("\n".join(["", str(int(time.time()) - 1), *read_from]) + "\n",
                                          encoding="utf-8")
                os.utime(self.cache, ns=(built, built))
                self.assertEqual(self.lines(shell=shell)[-1], "Review: 1 question")

    def test_review_later_hides_the_count_and_sets_its_cache_deadline(self) -> None:
        from scripts.review_links import review_later
        until = datetime.now(USER_ZONE)+timedelta(hours=1)
        key = 'question/'+OWNER.id+'/question-fixture-0.md'
        with patch.dict(os.environ,{'SHOWRUNNER_STATE_DIR':str(self.home/'.local/state/showrunner')}):
            for shell in SHELLS:
                with self.subTest(shell=shell):
                    self.questions({'since':'2026-10-16T19:00','text':'A'})
                    review_later.save(key,until)
                    self.assertFalse(any(line.startswith('Review:') for line in self.lines(shell=shell)))
                    row,due,*sources = self.cache.read_text().splitlines()
                    self.assertEqual((row,int(due)),('',int(until.timestamp())))
                    self.assertIn(str(review_later.path()),sources)
                    began = self.cache.stat().st_mtime_ns
                    review_later.save(key,datetime.now(USER_ZONE)-timedelta(seconds=2))
                    os.utime(review_later.path(),ns=(began-10**9,began-10**9))
                    _ = self.cache.write_text('\n'.join(['',str(int(time.time())-1),*sources])+'\n')
                    os.utime(self.cache,ns=(began,began))
                    self.assertEqual(self.lines(shell=shell)[-1],'Review: 1 question')


class RebuildRowTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "REBUILD_NEEDS_DIR": str(directory / "needs"),
            "SHOWRUNNER_STATE_DIR": str(directory / "state"),
        })))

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

    def test_8ab801c_differs_from_613d31d_then_the_1628_rebuild_clears_the_item(self) -> None:
        self.assertEqual(self.answer("/nix/store/8ab801c-system", "/nix/store/main-system"), "rebuild natedev")
        self.assertEqual(self.answer("/nix/store/main-system", "/nix/store/main-system"), "")

    def test_both_machines_need_a_rebuild(self) -> None:
        self.assertEqual(self.answer("/nix/store/old-linux", "/nix/store/old-darwin"), "rebuild natedev, rebuild mac")

    def test_unreachable_mac_does_not_hide_the_local_item(self) -> None:
        self.assertEqual(self.answer("/nix/store/old-linux", ""), "rebuild natedev")

    def test_comment_only_commit_has_the_same_outpath(self) -> None:
        self.assertEqual(self.answer("/nix/store/unchanged", "/nix/store/unchanged", "/nix/store/unchanged"), "")

    def test_failed_or_invalid_eval_never_reports_a_rebuild(self) -> None:
        for invalid in ("", "error", "/run/current-system", "/nix/store/a\n/nix/store/b"):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.answer("/nix/store/old", "/nix/store/old", invalid), "")

    def test_rebuild_signals_do_not_enter_the_review_row(self) -> None:
        line = status_lines({"session_id": "sid"}, counts="sid Review: 1 question, 2 changes, 1 proposal",
                            rebuild="rebuild natedev, rebuild mac")[-1]
        self.assertEqual(ANSI.sub("", line), "Review: 1 question, 2 changes, 1 proposal")

    def test_rebuild_argument_does_not_create_an_action_count(self) -> None:
        self.assertIn("For you: rebuild mac", status_lines({}, rebuild="rebuild mac"))

    def test_settings_read_values_at_use(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "statusline.conf"
            text = ("rebuild.repo=/custom/repo\nrebuild.ref=custom\nrebuild.natedev=linux\n"
                    + "rebuild.mac=darwin\nrebuild.ssh=remote\nrebuild.interval=17\nrebuild.eval_timeout=41\nrebuild.eval_retry_seconds=301\n")
            _ = path.write_text(text, encoding="utf-8")
            settings = rebuild_row.RebuildSettings.read(path)
            self.assertEqual(settings, rebuild_row.RebuildSettings(Path("/custom/repo"), "custom", "linux", "darwin", "remote", 17, 41, 301))
            _ = path.write_text(text.replace("interval=17", "interval=29").replace("eval_timeout=41", "eval_timeout=73")
                                .replace("eval_retry_seconds=301", "eval_retry_seconds=503"), encoding="utf-8")
            self.assertEqual(rebuild_row.RebuildSettings.read(path).interval, 29)
            self.assertEqual(rebuild_row.RebuildSettings.read(path).eval_timeout, 73)
            self.assertEqual(rebuild_row.RebuildSettings.read(path).eval_retry_seconds, 503)

    def test_cache_stores_the_last_evaluation_and_clears_after_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "statusline.conf"
            cache = Path(directory) / "counts"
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
            observations = [manifest_record_path(cache, machine) for machine in rebuild_row.MACHINES]
            self.assertEqual(len(set(observations)), len(rebuild_row.MACHINES))
            for path in observations:
                self.assertEqual(path.read_text(), "true\n")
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
            target = cache.with_name("old-cache")
            expired = "\n0\n" + str(config) + "\n" + details + "\n"
            _ = target.write_text(expired, encoding="utf-8")
            fields = cast(dict[str, object], json.loads(details))
            _ = fields.pop("manifest")
            _ = fields.pop("comparison_started_ns")
            write_comparison_fixture(cache, "", json.dumps(fields), due="0", source=str(config))
            for machine in rebuild_row.MACHINES:
                _ = manifest_record_path(cache, machine).write_text("true\n")
            rebuild_row.write(config, run)
            self.assertFalse(cache.is_symlink())
            self.assertEqual(target.read_text(encoding="utf-8"), expired)
            for machine, old in zip(rebuild_row.MACHINES, observations, strict=True):
                cleared = manifest_record_path(cache, machine)
                self.assertNotEqual(cleared, old)
                self.assertEqual(cleared.read_text(), "false")
                self.assertEqual(old.read_text(), "true\n")
            self.assertEqual(cache.read_text(encoding="utf-8").splitlines()[0], "")
            self.assertEqual(evaluated, ["natedev", "mac"])

    def test_observation_locks_match_through_file_aliases_and_state_folders(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            state.mkdir()
            alias = state.with_name("alias")
            alias.symlink_to(state, target_is_directory=True)
            cache = state / "rebuilds"
            case_alias = state / "Rebuilds"
            target = state / "prior"
            _ = target.write_text("previous")
            cache.symlink_to(target)
            aliases = (cache, alias / cache.name, case_alias)
            original_flock = fcntl.flock

            def nonblocking_flock(descriptor: int, operation: int) -> None:
                original_flock(descriptor, operation | fcntl.LOCK_NB)

            lock_directory = rebuild_row._lock_cache_directory  # pyright: ignore[reportPrivateUsage]
            with (lock_directory(cache, writable=True),
                  patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(state / "other")}),
                  patch.object(fcntl, "flock", side_effect=nonblocking_flock)):
                for after_replacement in (False, True):
                    if after_replacement:
                        new = state / "replacement"
                        _ = new.write_text("current")
                        os.replace(new, cache)
                    for name in aliases:
                        with self.subTest(cache=name, after_replacement=after_replacement):
                            with self.assertRaises(BlockingIOError), lock_directory(name):
                                self.fail("A separate reader acquired the lock.")
            self.assertEqual(target.read_text(), "previous")
            if case_alias.exists():
                with lock_directory(case_alias) as reader, reader.open_text(case_alias.name) as stream:
                    self.assertEqual(stream.read(), "current")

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
            write_comparison_fixture(cache, "", json.dumps({
                "running_system_probes": dict.fromkeys(rebuild_row.MACHINES),
                "confirmed_running_systems": {},
                "evaluated_system_paths": {},
            }), source=str(config))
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
            _ = config.write_text("rebuild.cache=/\n", encoding="utf-8")
            with patch.object(rebuild_row, "_lock_cache_directory") as lock:
                self.assertEqual(rebuild_row.read(config), rebuild_row.RebuildAnswer((), False, needs=()))
                rebuild_row.write(config)
                rebuild_row.write_changes(config)
                lock.assert_not_called()
            _ = config.write_text(f"rebuild.cache={cache}\n", encoding="utf-8")
            self.assertEqual(rebuild_row.read(config),
                             rebuild_row.RebuildAnswer((), True, needs=(), unavailable_observed_needs=frozenset(rebuild_row.MACHINES)))
            for text in ("invalid\n9999999999\n", "rebuild mac\ninvalid\n"):
                with self.subTest(text=text):
                    _ = cache.write_text(text, encoding="utf-8")
                    self.assertEqual(rebuild_row.read(config),
                                     rebuild_row.RebuildAnswer((), True, needs=(), unavailable_observed_needs=frozenset(rebuild_row.MACHINES)))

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
                    self.assertIn("For you: rebuild mac, Unavailable",
                                  status_lines({}, rebuild=answer.row(), for_you="unavailable"))

    def test_shell_reads_a_fresh_cache_without_running_the_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            cache = home / "fixture-rebuild-cache"
            runtime = home / "statusline-runtime"
            command = CONSOLE_HOST_SHELL + fixture_command(runtime, rebuild_cache=str(cache))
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
                        result = subprocess.run([shell, "-c", command], input="{}", capture_output=True, text=True,
                                                check=True, env={**SHELL_ENVIRONMENT, "HOME": directory,
                                                                 "FOR_YOU_ACTIONS_DIR": str(actions),
                                                                 "PATH": os.environ["PATH"],
                                                                 "STAFF_FILE": str(staff_file)}, cwd=home)
                        comparison = "For you: rebuild natedev: " + rebuild_row.CHANGES_NOT_READ
                        expected = {"ready": comparison,
                                    "actions": comparison + ", Unavailable",
                                    "needs": comparison + ", rebuild mac: Apply settings., 1+ actions"}
                        self.assertEqual(ANSI.sub("", result.stdout).splitlines()[-1], expected[source])
                        self.assertEqual(result.stderr, "")
                        self.assertEqual(cache.stat().st_mtime_ns, built)

if __name__ == "__main__":
    _ = unittest.main()
