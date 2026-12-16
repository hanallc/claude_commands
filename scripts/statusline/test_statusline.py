"""Tests for statusline.sh and statusline.jq: the role, the usage line, its reset times, and their zone."""
from __future__ import annotations

from scripts.accounts import account_colors
from scripts.lib.checkout_test_support import copy_runtime
from scripts.lint.memory_test_support import write_config_fixture

import base64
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
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from pathlib import Path
from collections.abc import Callable, Iterator
from typing import ClassVar, NotRequired, TypedDict, cast, final, override
from unittest.mock import ANY, Mock, patch
from zoneinfo import ZoneInfo

from scripts.accounts import new_account
from scripts.direct import recorder_state
from scripts.for_you.action import ActionStore
from scripts.lib import conf, conf_reads, file_lock, peer_reach
from scripts.lib.py_floor_test_support import seed_interpreter_cache
from scripts.lib.shell_test_support import fixture_zsh_environment
from scripts.production import session_labels, staff
from scripts.rebuild import need
from scripts.review_links import for_you
from scripts.agents import remote
from scripts.review_links.test_for_you import comparison_cache_details
from scripts.statusline import adhoc_items, assignment, codex_footer, rebuild_row, render_cache
from scripts.whoami.note_file import note_name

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
        _ = settings.write("# whole: 1..\ncounts.retry_seconds=7\n# whole: 1..\ncodex.render_timeout=30\n"
                           + fixture_rebuild_settings(rebuild_cache))
    _ = write_config_fixture(configuration.with_name("user_zone.conf"), f"zone={USER_ZONE.key}\n")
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
                 rebuild: str = "", adhoc: str = "", staff_text: str = "", **marks: str) -> list[str]:
    """Run statusline.jq once over every input and return its output lines.

    `colors` is a file path or temporary config text; empty text omits the argument.
    """
    record = assignment.staff_record(staff_text)
    label, role = assignment.assignment(record, str(cast(dict[str, object], inputs[0]).get("session_id", "")) if isinstance(inputs[0], dict) else "")
    branch = assignment.current_branch(cast(dict[str, object], inputs[0]), "/tmp") if role == "unit-director" else ""
    stdin = "\n".join(json.dumps(each) for each in inputs)
    stored = [] if labels is None else ["--slurpfile", "labels", str(labels)]
    parent = ["--arg", "assignment", label, "--arg", "role", role,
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
    _ = cache.write_text(f"{row}\n9999999999\n{configuration}\n{metadata}\n", encoding="utf-8")
    # rebuild_row.write leaves these locks beside each cache it publishes.
    for machine in rebuild_row.MACHINES:
        rebuild_row.observed_need_path(cache, machine).with_suffix(".lock").touch()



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

    def test_adhoc_items_have_pink_text_and_a_bold_number_in_every_role(self) -> None:
        for identity in (OWNER.id, UNIT.id, "unassigned-session"):
            for text in ("3 adhoc items", "1 adhoc item"):
                with self.subTest(session=identity, adhoc=text):
                    line = status_lines(
                        {"session_id": identity}, colors=self.colors, adhoc=text,
                        staff_text=staff_text(OWNER, UNIT),
                    )[-1]
                    count, words = text.split(" ", 1)
                    self.assertEqual(line, f"Review: \x1b[38;5;211m\x1b[1m{count}\x1b[22m {words}\x1b[0m")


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
                                         "STATUSLINE_SYSTEM": "Darwin",
                                         "CONF_DIR": str(root),
                                         "REBUILD_NEEDS_DIR": str(root / "needs")}),
                  patch.object(sys, "argv", ["assignment.py", "-r"]),
                  patch.object(sys, "stdin", io.StringIO("{}")),
                  patch.object(for_you, "console_status_line_actions", side_effect=read_console_actions) as request,
                  patch.object(subprocess, "Popen") as refresh,
                  patch.object(os, "execvp") as render):
                assignment.main()
            request.assert_called_once_with()
            refresh.assert_called_once()
            self.assertEqual(refresh.call_args.args[0][-5:-1], ["refresh", "--config", str(config), "--locked-fd"])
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
                           "CONF_DIR": str(root),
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
                  patch.dict(os.environ, {"CONF_DIR": str(config.parent)})):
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

    def test_expired_comparison_keeps_the_count_while_one_refresh_runs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = home / "statusline.conf"
            _ = config.write_text(fixture_rebuild_settings("~/.local/state/showrunner/rebuilds"))
            seed_rebuild_cache(home, config)
            environment = {"HOME": directory, "FOR_YOU_ACTIONS_DIR": str(fixture_actions(home)), "CONF_DIR": directory}
            with (patch.dict(os.environ, environment, clear=True),
                  patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(()))):
                cache = rebuild_row.cache_path(config)
                _ = cache.write_text(cache.read_text(encoding="utf-8").replace("\n9999999999\n", "\n1\n"),
                                     encoding="utf-8")
                with (file_lock.exclusive(cache.with_suffix(".lock")),
                      patch.object(subprocess, "Popen") as refresh):
                    running = assignment.read_actions(remote=False)
                refresh.assert_not_called()
                self.assertEqual((running.value.other_count, running.value.refresh_due), ("0", False))
                self.assertTrue(running.sources.complete)
                self.assertGreater(running.sources.deadline, time.time())
                self.assertEqual(running.sources.stamps[cache], assignment.file_stamp(cache))
                with patch.object(subprocess, "Popen") as refresh:
                    started = assignment.read_actions(remote=False)
                refresh.assert_called_once()
                self.assertEqual(refresh.call_args.args[0][-5:-1], ["refresh", "--config", str(config), "--locked-fd"])
                self.assertEqual(started.value.other_count, "0")

    def test_refresh_uses_the_lock_that_its_reader_passes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "lock"
            with lock.open("a") as held, patch.object(rebuild_row, "write") as write, \
                    patch.object(rebuild_row, "write_changes"):
                self.assertEqual(rebuild_row.main(["refresh", "--config", str(lock), "--locked-fd",
                                                   str(os.dup(held.fileno()))]), 0)
            self.assertTrue(write.call_args.kwargs["locked"])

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
                  patch.dict(os.environ, {"CONF_DIR": str(config.parent)}),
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
            self.assertEqual(arguments[arguments.index("for_you") + 1], "0")
            refresh.assert_called_once()
            self.assertEqual(refresh.call_args.args[0][-5:-1], ["refresh", "--config", str(config), "--locked-fd"])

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
                  patch.dict(os.environ, {"CONF_DIR": str(config.parent)}),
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
                  patch.dict(os.environ, {"CONF_DIR": str(config.parent)}),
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
                  patch.dict(os.environ, {"CONF_DIR": str(config.parent)}),
                  patch.object(sys, "stdin", io.StringIO("{}")),
                  patch.object(subprocess, "Popen"),
                  patch.object(os, "execvp") as render):
                assignment.render_status(mode=assignment.FooterMode.LOCAL_REFRESH)
            arguments = cast(list[str], render.call_args.args[1])
            self.assertEqual(arguments[arguments.index("for_you") + 1], "0")
            self.assertEqual(old.read_text(encoding="utf-8"), '{"other_actions":"9"}\n9999999999\n')

    def render_for_you_fixture(self, home: Path, config: Path, record: Path) -> tuple[str, str]:
        with (patch.dict(os.environ, {"HOME": str(home), "STAFF_FILE": str(record),
                                     "STATUSLINE_RENDER_KEY": "fixture"}, clear=True),
              patch.object(sys, "argv", ["assignment.py", "-r"]),
              patch.object(sys, "stdin", io.StringIO("{}")),
              patch.dict(os.environ, {"CONF_DIR": str(config.parent)}),
              patch.object(os, "execvp") as render):
            assignment.render_status(mode=assignment.FooterMode.LOCAL_REFRESH)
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
                  patch.dict(os.environ, {"CONF_DIR": str(config.parent)}),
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
        lines = status_lines({"session_id": "sid"}, adhoc="3 adhoc items", for_you="0", rebuild=rebuilds)
        plain = [ANSI.sub("", line) for line in lines]
        self.assertIn("Review: 3 adhoc items", plain)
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
    def test_staff_count_read_leaves_the_session_file_untouched(self) -> None:
        member = replace(UNIT, current_session=staff.StaffId("legacy-review-session"))
        record = staff.StaffSnapshot((member,))
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HOME": directory}):
            legacy = adhoc_items.count_file(member.current_session)
            legacy.parent.mkdir(parents=True)
            _ = legacy.write_text("67", encoding="utf-8")
            path = adhoc_items.count_file(member.id)
            self.assertEqual(assignment.read_adhoc(member.current_session, record).value, "")
            self.assertFalse(path.exists())
            self.assertEqual(legacy.read_text(encoding="utf-8"), "67")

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


def limits(five_hour: dict[str, float | None], seven_day: dict[str, float | None]) -> dict[str, object]:
    return {"rate_limits": {"five_hour": five_hour, "seven_day": seven_day}}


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

    def first_line(self, session_id: str = "aaaa-1111", **marks: str) -> str:
        return ANSI.sub("", self.command_lines({"session_id": session_id}, **marks)[0])

    def command_lines(self, payload: object, *, command: str = "", shell: str = "/bin/sh", **marks: str) -> list[str]:
        """Run the statusLine command as Claude Code does, with only `marks` beside a bare environment."""
        seed_rebuild_cache(self.home, self.runtime / "config/statusline.conf")
        read_log = {"CONF_READ_LOG": os.environ["CONF_READ_LOG"]} if "CONF_READ_LOG" in os.environ else {}
        env = {**SHELL_ENVIRONMENT, "PATH": os.environ["PATH"], "HOME": str(self.home),
               "FOR_YOU_ACTIONS_DIR": str(fixture_actions(self.home)),
               **read_log, **marks}
        command = command or self.shell_command
        result = subprocess.run(
            [shell, "-c", command], input=json.dumps(payload), capture_output=True, text=True,
            check=True, env=env, cwd=self.home,
        )
        return result.stdout.splitlines()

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
            "For you: 1 action", "Review: 2 adhoc items",
        ])
        self.assertEqual(cast(list[object], rows[0]["children"])[0],
                         {"type": "text", "props": {"color": "yellow"}, "children": ["trunk unit for show"]})
        self.assertIn({"type": "text", "props": {"color": "#ff1261"}, "children": ["codex1"]},
                      cast(list[object], rows[1]["children"]))
        self.assertIn({"type": "text", "props": {"color": "#ffff00"}, "children": ["81,000"]},
                      cast(list[object], rows[1]["children"]))
        self.assertIn({"type": "text", "props": {"color": "#ff87af", "weight": "bold"}, "children": ["2"]},
                      cast(list[object], rows[3]["children"]))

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
        self.assertEqual(json.loads(modules), ["scripts", "scripts.statusline", "scripts.statusline.codex_footer",
                                               "scripts.statusline.render_cache"])
        self.assertEqual(kind, "col")

    def test_codex_footer_reuses_the_saved_rows_without_assignment(self) -> None:
        _ = self.prepare_codex_footer()
        _ = self.write_staff(OWNER, UNIT)
        snapshot: dict[str, object] = {"thread": {"id": UNIT.current_session, "workspace": {"cwd": str(self.home)}}}
        first = self.codex_tree(snapshot)
        with patch.object(codex_footer, "run_status_line", wraps=codex_footer.run_status_line) as shell:
            second = self.codex_tree(snapshot)
        environment = cast(dict[str, str], shell.call_args.args[1])
        self.assertIn("STATUSLINE_FIELDS", environment)
        self.assertEqual(second, first)

    def test_codex_footer_reuses_its_last_footer_until_an_input_or_the_minute_changes(self) -> None:
        _ = self.prepare_codex_footer()
        _ = self.write_staff(OWNER, UNIT)
        snapshot: dict[str, object] = {"thread": {"id": UNIT.current_session, "workspace": {"cwd": str(self.home)}}}
        minute = 29_000_000
        with patch.object(time, "time", return_value=minute * codex_footer.FOOTER_SECONDS):
            _ = self.codex_tree(snapshot)
            first = self.codex_tree(snapshot)
            with patch.object(codex_footer, "run_status_line", wraps=codex_footer.run_status_line) as shell:
                self.assertEqual(self.codex_tree(snapshot), first)
                shell.assert_not_called()
                changed: dict[str, object] = {"thread": {**cast(dict[str, object], snapshot["thread"]),
                                                         "model": {"display_name": "Other"}}}
                self.assertNotEqual(self.codex_tree(changed), first)
                self.assertEqual(shell.call_count, 1)
        with (patch.object(time, "time", return_value=(minute + 1) * codex_footer.FOOTER_SECONDS),
              patch.object(codex_footer, "run_status_line", wraps=codex_footer.run_status_line) as shell):
            self.assertEqual(self.codex_tree(snapshot), first)
            self.assertEqual(shell.call_count, 1)

    def test_saved_rows_hold_until_a_watched_file_changes(self) -> None:
        watched = self.home / "watched"
        _ = watched.write_text("one", encoding="utf-8")
        sources = assignment.RenderSources()
        sources.watch(render_cache.IMPLEMENTATION)
        sources.watch(watched)
        sources.watch(self.home / "absent")
        sources.deadline = int(time.time()) + 60
        target = self.home / "rows"
        assignment.publish_render(target, "fixture-key", {"for_you": "0"}, sources)
        saved = render_cache.fresh_rows(target)
        assert saved is not None
        self.assertEqual((saved.key, saved.fields), ("fixture-key", {"for_you": "0"}))
        _ = watched.write_text("two", encoding="utf-8")
        self.assertIsNone(render_cache.fresh_rows(target))

    def test_codex_account_change_replaces_the_saved_rows(self) -> None:
        _ = self.prepare_codex_footer()
        _ = self.write_staff(OWNER, UNIT)
        snapshot: dict[str, object] = {"thread": {"id": UNIT.current_session, "workspace": {"cwd": str(self.home)}}}
        self.codex_note("codex1", "codex1@example.invalid")
        self.codex_note("codex2", "codex2@example.invalid")
        rows = cast(list[object], self.codex_tree(snapshot)["children"])
        self.assertEqual(self.footer_text(rows[1]), "codex1")
        saved = self.home / f".local/state/showrunner/counts/statusline-render-v2/s-{UNIT.current_session}"
        self.assertIn('"codex_account": "codex1"', saved.read_text(encoding="utf-8"))
        _ = self.codex_login("codex2@example.invalid")
        rows = cast(list[object], self.codex_tree(snapshot)["children"])
        self.assertEqual(self.footer_text(rows[1]), "codex2")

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
        _ = self.write_staff(OWNER, UNIT, WORKER)
        self.timer(f"showrunner-{OWNER.id}", f"session:{OWNER.current_session}")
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
                ((UNIT.id, "cached-branch"), (WORKER.id, "adhoc items"), (OWNER.id, "show showrunner")), 1):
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
                ("missing", "deadline", "invalid", "comparison", "actions", "branch", "adhoc"), 2):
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
                elif reason == "branch":
                    _ = (self.home / ".git/HEAD").write_text("ref: refs/heads/updated-branch\n", encoding="utf-8")
                else:
                    _ = (self.home / ".local/state/adhoc_review" / UNIT.id).write_text("1", encoding="utf-8")
                actual = render(UNIT.id, "/bin/sh")
                if reason in ("missing", "deadline", "invalid", "comparison"):
                    self.assertEqual(actual, expected)
                else:
                    hints = {"actions": "1 action",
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

    def test_a_cleared_session_shows_the_count_kept_under_its_staff_id(self) -> None:
        cleared = replace(UNIT, current_session=staff.StaffId("4f1d2c3b-5a69-4e7f-8d0c-1b2a3c4d5e6f"))
        _ = self.write_staff(OWNER, cleared, WORKER)
        path = self.home / ".local/state/adhoc_review" / UNIT.id
        path.parent.mkdir(parents=True)
        _ = path.write_text("3", encoding="utf-8")
        lines = self.command_lines({"session_id": cleared.current_session})
        self.assertIn("Review: 3 adhoc items", [ANSI.sub("", line) for line in lines])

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
        configuration = self.home / "override-config"
        _ = write_config_fixture(configuration / "user_zone.conf", "zone=America/Curacao\n")
        _ = fixture_colors(configuration / "statusline.conf")
        reads = self.home / "config-reads"
        for shell in (*SHELLS, shutil.which("dash")):
            with self.subTest(shell=shell or "dash unavailable"):
                if shell is None:
                    self.skipTest("dash is not on PATH")
                _ = reads.write_text("")
                line = self.command_lines(payload, shell=shell, CONF_DIR=str(configuration), CONF_READ_LOG=str(reads))[1]
                self.assertIn("5-hour \x1b[91m5% left\x1b[0m until 08:00 AST", line)
                self.assertIn("statusline", reads.read_text().splitlines())
                self.assertIn("user_zone", reads.read_text().splitlines())
                pinned = self.command_lines(payload, shell=shell, CONF_DIR=str(configuration),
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

    def test_status_line_names_each_test_kind(self) -> None:
        runner = replace(OWNER, kind="test_showrunner")
        unit = replace(UNIT, kind="test_unit")
        worker = replace(WORKER, kind="test_worker")
        producer = replace(PRODUCER, kind="test_producer")
        _ = self.write_staff(runner, unit, worker, producer)
        for row in (runner, unit, worker, producer):
            with self.subTest(kind=row.kind):
                self.assertEqual(self.first_line(row.current_session), f"{row.name} {row.kind} | ~")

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

    def test_unit_branch_rows_hold_through_git_writes_until_head_changes(self) -> None:
        # Index and ref writes change the Git folder times; only a HEAD change rebuilds the branch row.
        common = self.home / "repo/.git"
        registration = common / "worktrees/feature"
        registration.mkdir(parents=True)
        _ = (common / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        _ = (registration / "HEAD").write_text("ref: refs/heads/feature\n", encoding="utf-8")
        _ = (registration / "commondir").write_text("../..\n", encoding="utf-8")
        folder = self.home / "feature"
        folder.mkdir()
        _ = (folder / ".git").write_text(f"gitdir: {registration}\n", encoding="utf-8")
        for name, checkout in (("worktree", folder), ("main checkout", common.parent)):
            with self.subTest(checkout=name):
                sources = assignment.RenderSources()
                branch = assignment.current_branch({"cwd": str(checkout)}, "/tmp", sources)
                self.assertEqual(branch, "feature" if checkout == folder else "main")
                self.assertTrue(sources.complete)
                for written in (common / "index", common / "refs/heads/feature", registration / "index"):
                    written.parent.mkdir(parents=True, exist_ok=True)
                    _ = written.write_text(name, encoding="utf-8")
                self.assertTrue(all(assignment.file_stamp(path) == stamp for path, stamp in sources.stamps.items()))
                head = registration / "HEAD" if checkout == folder else common / "HEAD"
                _ = head.write_text(head.read_text(encoding="utf-8"), encoding="utf-8")
                os.utime(head, ns=(1, 1))
                self.assertFalse(all(assignment.file_stamp(path) == stamp for path, stamp in sources.stamps.items()))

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
            "For you: Unavailable",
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

    def test_rebuild_signals_do_not_enter_the_review_row(self) -> None:
        line = status_lines({"session_id": "sid"}, adhoc="1 adhoc item", rebuild="rebuild natedev, rebuild mac")[-1]
        self.assertEqual(ANSI.sub("", line), "Review: 1 adhoc item")

    def test_rebuild_argument_does_not_create_an_action_count(self) -> None:
        self.assertIn("For you: rebuild mac", status_lines({}, rebuild="rebuild mac"))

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
