#!/usr/bin/env python3
"""user_zone.py: the one setting for the zone the user's times are written in."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import override
from unittest.mock import patch

from scripts.lib.code_kind import is_test_code
from scripts.lib import user_zone
from scripts.lib.git_test_support import commit_repository
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture

SCRIPT = Path(__file__).with_name("user_zone.py")
PROBE = ("from scripts.lib import user_zone; from datetime import datetime, timezone; "
         "print(user_zone.user_zone().key, user_zone.zone_label(datetime(2026, 7, 1, 12, tzinfo=timezone.utc)), "
         "user_zone.zone_label(datetime(2026, 1, 1, 12, tzinfo=timezone.utc)))")

# A zone written into a script: a named zone handed to ZoneInfo, a TZ= prefix, or a label after a time format.
HARDCODED = re.compile(r"""ZoneInfo\(\s*["'](?!UTC)|TZ=["']?[A-Z][a-z]+/|%[HMS] ?[PE][DS]T\b""")
# The scripts that may name a zone, each because the zone there is a fact and never the user's setting.
NAMES_A_ZONE = {
    "prioritize/renumber.py": "one fixed zone, so a date is the same on both machines",
    "whoami/agent_accounts.py": "the offset a stored reset time is written with",
}
# A time put in the machine's zone: `astimezone()` with no zone.
MACHINE_ZONE = re.compile(r"\.astimezone\(\)")
# The scripts that may use the machine's zone, each because the time there is stored or compared, never shown.
USES_THE_MACHINE_ZONE = {
    "lib/limit_stops.py": "a record stamp written with its offset, so a write never depends on a config read",
    "notify/pushover.py": "a log stamp written with its offset",
    "notify/review.py": "a log stamp written with its offset",
    "whoami/agent_notes.py": "reset times written with their offset, and the note's date as the vault's linter writes it",
    "whoami/codex_pacer.py": "Codex names its session folders by the machine's date",
    "whoami/note_file.py": "reads a reset time stored before the offset was, in the machine's zone",
}
SKIPPED_DIRS = {"__pycache__", "fixtures", "tests", "testdata", "node_modules"}


class UserZoneTests(unittest.TestCase):
    conf: Path = Path()

    @override
    def setUp(self) -> None:
        self.conf = Path(self.enterContext(tempfile.TemporaryDirectory())) / "user_zone.conf"

    def run_script(self, *, pinned: str = "") -> subprocess.CompletedProcess[str]:
        env = {key: value for key, value in os.environ.items() if key != "USER_ZONE"}
        env["CONF_DIR"] = str(self.conf.parent)
        if pinned:
            env["USER_ZONE"] = pinned
        return subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True, check=False)

    def test_the_file_names_the_zone(self) -> None:
        _ = write_config_fixture(self.conf, "zone=Europe/Paris\n")
        result = self.run_script()
        self.assertEqual((result.returncode, result.stdout), (0, "Europe/Paris\n"), result.stderr)

    def test_configured_zone_reads_the_first_zone_line_and_reloads_edits(self) -> None:
        with patch.dict(os.environ, {"CONF_DIR": str(self.conf.parent), "USER_ZONE": ""}):
            with self.assertRaisesRegex(ValueError, "no usable committed value"):
                _ = user_zone.user_zone_name()
            _ = self.conf.write_text("# zone=ignored\nother=value\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "no usable committed value"):
                _ = user_zone.user_zone_name()
            _ = write_config_fixture(self.conf, "zone=Europe/Paris\n")
            with self.conf.open("a", encoding="utf-8") as stream:
                _ = stream.write("zone=UTC\n")
            self.assertEqual(user_zone.user_zone_name(), "Europe/Paris")
            _ = write_config_fixture(self.conf, "zone=UTC\n")
            self.assertEqual(user_zone.user_zone_name(), "UTC")

    def test_cli_import_budget_without_site(self) -> None:
        _ = write_config_fixture(self.conf, "zone=UTC\n")
        for pinned, zone, excluded in (
            ("Europe/Paris", "Europe/Paris", ("pathlib",)),
            ("", "UTC", ("decimal", "scripts.lib.models_registry", "subprocess")),
        ):
            with self.subTest(zone=zone):
                environment = {key: value for key, value in os.environ.items() if key != "USER_ZONE"}
                environment["CONF_DIR"] = str(self.conf.parent)
                if pinned:
                    environment["USER_ZONE"] = pinned
                result = subprocess.run([sys.executable, "-S", "-X", "importtime", str(SCRIPT)],
                                        env=environment, capture_output=True, text=True, check=False, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, f"{zone}\n")
                imports = {line.rpartition("|")[2].strip() for line in result.stderr.splitlines()
                           if line.startswith("import time:")}
                self.assertTrue(imports, result.stderr)
                for module in excluded:
                    self.assertNotIn(module, imports)

    def test_missing_or_unknown_zone_recovers_the_committed_value(self) -> None:
        _ = subprocess.run(["git", "-C", str(self.conf.parent), "init", "-q"], check=True,
                           capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        _ = write_config_fixture(self.conf, "zone=America/Chicago\n")
        _ = commit_repository(self.conf.parent, "Set test zone", self.conf.name)
        self.conf.unlink()
        for contents in (None, "# nothing set\n", "zone=Mars/Phobos\n"):
            with self.subTest(contents=contents):
                if contents is not None:
                    _ = self.conf.write_text(contents, encoding="utf-8")
                result = self.run_script()
                self.assertEqual((result.returncode, result.stdout), (0, "America/Chicago\n"), result.stderr)

    def test_the_environment_wins_over_the_file(self) -> None:
        _ = write_config_fixture(self.conf, "zone=Europe/Paris\n")
        self.assertEqual(self.run_script(pinned="America/Los_Angeles").stdout, "America/Los_Angeles\n")

    def test_an_unknown_zone_is_refused_and_its_source_named(self) -> None:
        _ = write_config_fixture(self.conf, "zone=Mars/Phobos\n")
        from_file = self.run_script()
        self.assertEqual(from_file.returncode, 2)
        self.assertIn(f"user_zone: {self.conf}: zone='Mars/Phobos': 'Mars/Phobos' is not a zone name", from_file.stderr)
        pinned = self.run_script(pinned="Nowhere")
        self.assertEqual(pinned.returncode, 2)
        self.assertIn("user_zone: USER_ZONE: 'Nowhere' is not a zone name", pinned.stderr)

    def test_the_label_comes_from_the_zone_and_the_date(self) -> None:
        env = {**os.environ, "CONF_DIR": str(self.conf.parent), "USER_ZONE": "America/New_York"}
        result = subprocess.run([str(SCRIPT.with_name("py")), "-c", PROBE], env=env, capture_output=True,
                                text=True, check=False)
        self.assertEqual(result.stdout, "America/New_York EDT EST\n", result.stderr)

    def test_shown_time_labels_the_selected_zone_on_the_requested_date(self) -> None:
        summer = datetime(2026, 7, 1, 12, tzinfo=UTC)
        winter = datetime(2026, 12, 7, 23, 12, tzinfo=UTC)
        with patch.dict(os.environ, {"CONF_DIR": str(self.conf.parent), "USER_ZONE": ""}):
            _ = write_config_fixture(self.conf, "zone=America/New_York\n")
            self.assertEqual(user_zone.shown_time(summer, labeled=True), "Jul 01, 2026, 08:00 EDT")
            self.assertEqual(user_zone.shown_time(winter, labeled=True), "Dec 07, 2026, 18:12 EST")
            _ = write_config_fixture(self.conf, "zone=America/Los_Angeles\n")
            self.assertEqual(user_zone.shown_time(winter, labeled=True), "Dec 07, 2026, 15:12 PST")

    def test_no_script_writes_the_users_zone_into_its_own_code(self) -> None:
        scripts = SCRIPT.parents[1]
        found: set[str] = set()
        for path in scripts.rglob("*"):
            relative = path.relative_to(scripts)
            if (path.suffix not in (".py", ".sh") or is_test_code(path)
                    or SKIPPED_DIRS.intersection(relative.parts) or not path.is_file()):
                continue
            if HARDCODED.search(path.read_text(encoding="utf-8", errors="replace")):
                found.add(relative.as_posix())
        self.assertEqual(found, set(NAMES_A_ZONE), "a script names a zone itself; read it from user_zone.py, "
                         + "or add the script to NAMES_A_ZONE with the reason its zone is a fact")

    def test_no_script_shows_a_time_in_the_machines_zone(self) -> None:
        scripts = SCRIPT.parents[1]
        found: set[str] = set()
        for path in scripts.rglob("*.py"):
            relative = path.relative_to(scripts)
            if is_test_code(path) or SKIPPED_DIRS.intersection(relative.parts) or not path.is_file():
                continue
            if MACHINE_ZONE.search(path.read_text(encoding="utf-8", errors="replace")):
                found.add(relative.as_posix())
        self.assertEqual(found, set(USES_THE_MACHINE_ZONE), "a script puts a time in the machine's zone; pass "
                         + "user_zone() to astimezone(), or add the script to USES_THE_MACHINE_ZONE with the reason")

    def test_the_shipped_setting_is_a_real_zone(self) -> None:
        _ = write_config_fixture(self.conf)
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.strip())


if __name__ == "__main__":
    _ = unittest.main()
