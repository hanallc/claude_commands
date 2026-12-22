"""Shared fixtures for statusline tests."""

from __future__ import annotations
from scripts.lint.memory_test_support import write_config_fixture
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from collections.abc import Callable
from typing import ClassVar, NotRequired, TypedDict, cast, override
from zoneinfo import ZoneInfo
from scripts.lib import conf
from scripts.lib.py_floor_test_support import seed_interpreter_cache
from scripts.lib.shell_test_support import fixture_zsh_environment
from scripts.production import staff
from scripts.review_links.test_for_you import comparison_cache_details
from scripts.statusline import rebuild_row


PROGRAM = Path(__file__).with_name("statusline.jq")




USER_ZONE = ZoneInfo("America/New_York")


ANSI = re.compile(r"\x1b\[[0-9;]*m")


SHELL_ENVIRONMENT = fixture_zsh_environment()


SHELLS = ("/bin/sh", "zsh") if shutil.which("zsh") else ("/bin/sh",)


# Where NixOS's glibc finds zone files; Claude Code's environment carries it.
ZONE_FILES = {"TZDIR": os.environ["TZDIR"]} if "TZDIR" in os.environ else {}


def shared_rows(home: Path, configuration: str = "") -> Path:
    """Return the shared file of the status line for one test home, and for CONF_DIR when the session sets it."""
    return home / f".local/state/showrunner/counts/statusline/{configuration}/rows.json"


def write_shared_rows(path: Path, accounts: dict[str, str] | None = None, *, age: float = 0.0) -> None:
    """Write shared rows of this age with the account label of each Codex home."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(json.dumps({"at": time.time() - age, "codex_accounts": accounts or {}}), encoding="utf-8")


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
        + "role.producer=#90fe42\n"
        + "account.claude1=#53d5fd\naccount.claude2=#cd54f2\naccount.claude3=#ffc800\n"
        + "account.claude4=#ff8700\naccount.claude5=#19d772\naccount.codex1=#ff1261\naccount.codex2=#4bf331\n"
        + "counts.adhoc_items=pink\n"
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
                           # The reply waits hold until the render ends, so each read gives a new footer.
                           + "# whole: 1..\ncodex.reply_wait_ms=30000\n# whole: 1..\ncodex.first_wait_ms=30000\n"
                           + "# whole: 1..\ncodex.retry_delay=1\n"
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


def limits(five_hour: dict[str, float | None], seven_day: dict[str, float | None]) -> dict[str, object]:
    return {"rate_limits": {"five_hour": five_hour, "seven_day": seven_day}}


def status_lines(*inputs: object, labels: Path | None = None, account: str = "claude1",
                 colors: Path | str = "",
                 staff_text: str = "", **marks: str) -> list[str]:
    """Run statusline.jq once over every input and return its output lines.

    `colors` is a file path or temporary config text; empty text omits the argument.
    The five lines that statusline.sh takes from the start of each answer are left out.
    """
    stdin = "\n".join(json.dumps(each) for each in inputs)
    stored = [] if labels is None else ["--slurpfile", "labels", str(labels)]
    shared = ["--arg", "staff", staff_text, "--arg", "last", "1",
              "--arg", "shared", json.dumps({"at": time.time(), "codex_accounts": {}})]
    with tempfile.TemporaryDirectory() as directory:
        configured: list[str] = []
        if colors:
            path = colors if isinstance(colors, Path) else Path(directory) / "statusline.conf"
            if isinstance(colors, str):
                _ = path.write_text(colors, encoding="utf-8")
            configured = ["--rawfile", "colors", str(path)]
        result = subprocess.run(
            ["jq", "--arg", "pwd", "/tmp", "--arg", "account", account,
             *stored, *shared, *configured, "-f", str(PROGRAM)],
            input=stdin, capture_output=True, text=True, check=True,
            env={**SHELL_ENVIRONMENT, "PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "TZ": USER_ZONE.key, **ZONE_FILES, **marks},
        )
    answers = [cast(str, json.loads(answer)) for answer in result.stdout.splitlines()]
    return [line for answer in answers for line in answer.split("\n")[5:]]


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
        cls.shell_command = fixture_command(cls.runtime)


class RoleFixture(ConfiguredShellTests):
    """The first field, as statusline.sh and statusline.jq read it from the session."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.home: Path = Path()
        # The render function of cache_shell adds these variables.
        self.marks: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def timer(self, instance: str, target: str) -> None:
        """A notifier instance whose conf opens with TARGET, as notifier.sh writes it."""
        directory = self.home / ".local/state/notifier" / instance
        directory.mkdir(parents=True)
        _ = (directory / "conf").write_text(f"TARGET={target}\nEVERY=600\n", encoding="utf-8")

    def first_line(self, session_id: str = "aaaa-1111", **marks: str) -> str:
        return ANSI.sub("", self.command_lines({"session_id": session_id}, **marks)[0])

    def command_lines(self, payload: object, *, command: str = "", shell: str = "/bin/sh", **marks: str) -> list[str]:
        """Run the statusLine command as Claude Code does, with only `marks` beside a bare environment.

        The shared rows are new, so the command starts no read that continues after the test.
        """
        write_shared_rows(shared_rows(self.home, marks.get("CONF_DIR", "")))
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
            '#!/bin/sh\nprintf "Python\\n" >> "$HOME/python-invocations"\n'
            # A test makes the file python-hold to keep one read open, for 20 seconds at most.
            + 'turns=0\nwhile [ -e "$HOME/python-hold" ] && [ "$turns" -lt 200 ]; do sleep 0.1; turns=$((turns + 1)); done\n'
            + f'exec {shlex.quote(sys.executable)} "$@"\n',
            encoding="utf-8")
        launcher.chmod(0o700)
        seed_interpreter_cache(self.home / ".cache", launcher)
        write_shared_rows(shared_rows(self.home), {str(self.home / ".codex"): "codex1"})
        environment = {**SHELL_ENVIRONMENT, "PATH": os.environ["PATH"], "HOME": str(self.home),
                       "FOR_YOU_ACTIONS_DIR": str(fixture_actions(self.home))}

        def render(session_id: str, shell: str) -> str:
            payload = {"session_id": session_id}
            if current_dir is not None:
                payload["cwd"] = str(current_dir)
            result = subprocess.run([shell, "-c", self.shell_command],
                                    input=json.dumps(payload, indent=2), capture_output=True,
                                    text=True, check=True, env={**environment, **self.marks}, cwd=self.home)
            self.assertEqual(result.stderr, "")
            return result.stdout

        return render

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

    def role(self, session_id: str = "aaaa-1111", **marks: str) -> str:
        return self.first_line(session_id, **marks).split(" | ")[0]
