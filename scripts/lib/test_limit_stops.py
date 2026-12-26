from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from typing import cast, final, override
from unittest.mock import patch

from scripts.lib import build_folders, limit_stops, testing_marker
from scripts.lint.memory_test_support import write_config_fixture

ZONE = "America/New_York"
LIVE_THIS_MACHINE = limit_stops._this_machine  # pyright: ignore[reportPrivateUsage]


@final
class LimitStopsTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state"), "USER_ZONE": ZONE})))
        _ = cast(object, self.enterContext(patch.object(limit_stops, "_this_machine", return_value="natedev")))

    def lines(self) -> list[dict[str, object]]:
        text = (self.root / "state" / limit_stops.RECORD_NAME).read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines()]

    def test_record_writes_one_line_with_zone_machine_limit_value_and_work(self) -> None:
        limit_stops.record(limit_stops.ConfigLimit("shutdown", "stop_grace_seconds"), 2, "session a still ran")
        [line] = self.lines()
        moment = datetime.fromisoformat(str(line["time"]))
        self.assertEqual(moment.utcoffset(), datetime.now().astimezone().utcoffset())
        self.assertLess(abs((datetime.now().astimezone() - moment).total_seconds()), 60)
        self.assertEqual(line["zone"], datetime.now().astimezone().strftime("%Z"))
        self.assertEqual({key: line[key] for key in ("machine", "limit", "value", "work", "count")},
                         {"machine": "natedev", "limit": "shutdown.conf stop_grace_seconds", "value": 2,
                          "work": "session a still ran", "count": 1})

    def test_record_takes_a_caller_machine_and_a_count_of_stops(self) -> None:
        limit_stops.record(limit_stops.ConfigLimit("mac_test", "abandoned_session_minutes"), 30,
                           "abandoned test sessions ended", machine="mac", count=3)
        limit_stops.record(limit_stops.CodeLimit("scripts/agents/stop_resume.py _DETACHED_START_SECONDS"), 15,
                           "detached batch start not confirmed")
        first, second = self.lines()
        self.assertEqual((first["machine"], first["limit"], first["count"]),
                         ("mac", "mac_test.conf abandoned_session_minutes", 3))
        self.assertEqual((second["machine"], second["limit"]),
                         ("natedev", "scripts/agents/stop_resume.py _DETACHED_START_SECONDS"))

    def test_a_spent_call_records_only_when_this_limit_set_its_time_and_it_used_it(self) -> None:
        limit = limit_stops.ConfigLimit("shutdown", "start_seconds")
        limit_stops.record_spent(limit, 20, 20, 19.5, "quick failure")
        limit_stops.record_spent(limit, 20, 12, 12, "outer deadline set the time")
        self.assertFalse((self.root / "state" / limit_stops.RECORD_NAME).exists())
        limit_stops.record_spent(limit, 20, 20, 20, "resume of Codex session a: start not confirmed")
        [line] = self.lines()
        self.assertEqual((line["limit"], line["value"], line["work"]),
                         ("shutdown.conf start_seconds", 20, "resume of Codex session a: start not confirmed"))

    def test_this_machine_is_the_configured_alias_of_this_platform_read_with_no_warning(self) -> None:
        config = self.root / "config"
        _ = write_config_fixture(config / "machines.conf",
                                 "aliases=desk laptop\n"
                                 + "desk.platform=linux\ndesk.hosts=desk\n"
                                 + "laptop.platform=darwin\nlaptop.hosts=laptop\n")
        errors = io.StringIO()
        with (patch.dict(os.environ, {"CONF_DIR": str(config)}), redirect_stderr(errors),
              patch.object(limit_stops, "_this_machine", new=LIVE_THIS_MACHINE)):
            alias = limit_stops._this_machine()  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(alias, "laptop" if sys.platform == "darwin" else "desk")
        self.assertEqual(errors.getvalue(), "")

    def test_a_test_run_gets_a_refusal_for_the_live_record_and_writes_nothing(self) -> None:
        home = self.root / "home"
        environment = {name: value for name, value in os.environ.items() if name != "XDG_STATE_HOME"}
        limit = limit_stops.ConfigLimit("shutdown", "stop_grace_seconds")
        with (patch.dict(os.environ, {**environment, "HOME": str(home)}, clear=True),
              patch.object(limit_stops, "_account_home", return_value=home)):
            with (build_folders.mark_test_run_folder(self.root),
                  self.assertRaisesRegex(limit_stops.LiveRecordInTest, "Give the test its own XDG_STATE_HOME")):
                limit_stops.record(limit, 2, "session a still ran")
            self.assertFalse(home.exists())
            with patch.object(testing_marker, "active_test_run_folder", return_value=None):
                limit_stops.record(limit, 2, "session a still ran")
        self.assertTrue((home / ".local/state" / limit_stops.RECORD_NAME).is_file())

    def test_a_failed_write_prints_one_anomaly_and_returns(self) -> None:
        state = self.root / "state"
        _ = state.write_text("not a folder", encoding="utf-8")
        limit = limit_stops.ConfigLimit("accounts", "role_map_timeout_seconds")
        for closed in (False, True):
            with self.subTest(stderr_closed=closed), io.StringIO() as errors:
                if closed:
                    errors.close()
                with redirect_stderr(errors):
                    result = limit_stops.save_stop(limit, 20, "accounts list on mac")
                    if not isinstance(result, limit_stops.StopNotSaved):
                        self.fail("The recorder reported success for an unwritable path")
                    self.assertIn(str(state), result.reason)
                    limit_stops.record(limit, 20, "accounts list on mac")
                if not closed:
                    self.assertEqual(len(errors.getvalue().splitlines()), 1)
                    self.assertTrue(errors.getvalue().startswith(
                        "limit stop not recorded: accounts.conf role_map_timeout_seconds: accounts list on mac: "))

    def test_print_shows_the_stops_of_both_machines_since_the_time_in_time_order(self) -> None:
        path = self.root / "state" / limit_stops.RECORD_NAME
        path.parent.mkdir(parents=True)
        old = {"time": "2026-12-01T08:00:00-05:00", "zone": "EST", "machine": "natedev",
               "limit": "shutdown.conf start_seconds", "value": 20, "work": "old", "count": 1}
        new = {**old, "time": "2026-12-01T10:00:00-05:00", "work": "resume of session b: never started"}
        _ = path.write_text(json.dumps(old) + "\n{torn\n" + json.dumps(new) + "\n", encoding="utf-8")
        remote = {**old, "time": "2026-12-01T09:30:00-05:00", "machine": "mac",
                  "limit": "mac_test.conf abandoned_session_minutes", "value": 30, "work": "sessions ended", "count": 2}
        ssh = self.root / "ssh"
        _ = ssh.write_text(f"#!/bin/sh\nprintf '%s\\n\\nrc=0\\n' '{json.dumps(remote)}'\n", encoding="utf-8")
        ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
        output = io.StringIO()
        with patch.dict(os.environ, {"LIMIT_STOPS_SSH": str(ssh)}), redirect_stdout(output):
            code = limit_stops.main(["--since", "2026-12-01T09:00"])
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue().splitlines(), [
            "Dec 01, 2026, 09:30 EST  mac  mac_test.conf abandoned_session_minutes=30 x2  sessions ended",
            "Dec 01, 2026, 10:00 EST  natedev  shutdown.conf start_seconds=20  resume of session b: never started"])

    def test_print_reports_an_unreadable_machine_and_exits_one(self) -> None:
        ssh = self.root / "ssh"
        _ = ssh.write_text("#!/bin/sh\necho 'ssh: connect to host mac: No route to host' >&2\nexit 255\n",
                           encoding="utf-8")
        ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
        output, errors = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"LIMIT_STOPS_SSH": str(ssh)}), redirect_stdout(output), redirect_stderr(errors):
            code = limit_stops.main(["--since", "2026-12-01T09:00"])
        self.assertEqual(code, 1)
        self.assertEqual(output.getvalue(), "no stops\n")
        self.assertEqual(errors.getvalue(), "mac: record unreadable: ssh: connect to host mac: No route to host\n")

    def test_a_read_that_fails_behind_an_ssh_exit_of_zero_gives_the_reason(self) -> None:
        since = datetime.fromisoformat("2026-12-01T09:00:00-05:00")
        ssh = self.root / "ssh"
        for script, reason in (("echo 'no such file' >&2\nprintf '\\nrc=2\\n'", "no such file"),
                               ("printf '\\nrc=2\\n'", "exit 2"), (":", "the exit code is missing")):
            with self.subTest(script=script), patch.dict(os.environ, {"LIMIT_STOPS_SSH": str(ssh)}):
                _ = ssh.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
                ssh.chmod(0o755)
                self.assertEqual(limit_stops.read_remote("mac", since), reason)


if __name__ == "__main__":
    _ = unittest.main()
