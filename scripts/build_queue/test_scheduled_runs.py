"""Check Scheduled runs with private systemd and journal records."""

from __future__ import annotations

from collections.abc import Generator, Sequence
from contextlib import contextmanager, redirect_stderr
from io import StringIO
import json
import os
import re
import signal
import subprocess
import sys
from textwrap import dedent
import tracemalloc
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast, override
from unittest import mock

from scripts.build_queue import scheduled_runs
from scripts.console_text.test_support import accepting_console_text
from scripts.lib import journal_files
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import gate, the_list
from scripts.production.staff_test_support import fixture_member, isolated_staff_file
from scripts.review_links import review_link

READ_AT = datetime(2026, 12, 7, 20, tzinfo=UTC)
# The refresh after READ_AT reads the last 60 seconds again.
NEXT_READ_FROM = READ_AT.timestamp() - 60
NIGHTLY = "claude-nightly"
SYNC = "claude-sync"
BATCH = "producer-batch-fixture"
STARTED = "7d4958e842da4a758f6c1cdc7b36dcc5"
SUCCEEDED = "39f53479d3a045ac8e11786248231fbf"
FAILED = "d9b373ed55a64feb8242e02dbe79a49c"


def journal_run(service: str, invocation: int, start: datetime, *, failed: bool = False,
                seconds: int = 300) -> list[dict[str, str]]:
    end = start + timedelta(seconds=seconds)
    identity = f"{invocation:032x}"
    unit = f"{service}.service"
    common = {"USER_UNIT": unit, "USER_INVOCATION_ID": identity}
    return [
        {**common, "MESSAGE_ID": STARTED, "MESSAGE": f"Starting {service}...",
         "__REALTIME_TIMESTAMP": str(int(start.timestamp() * 1_000_000))},
        {"_SYSTEMD_USER_UNIT": unit, "_SYSTEMD_INVOCATION_ID": identity,
         "MESSAGE": f"--- production/test_fixture_{invocation}.py exit={int(failed)} ---",
         "__REALTIME_TIMESTAMP": str(int((start.timestamp() + 1) * 1_000_000))},
        {**common, "MESSAGE_ID": FAILED if failed else SUCCEEDED, "JOB_RESULT": "failed" if failed else "done",
         "MESSAGE": f"Finished {service}.",
         "__REALTIME_TIMESTAMP": str(int(end.timestamp() * 1_000_000))},
    ]


class TimerFixture:
    def __init__(self, timers: tuple[str, ...] = (NIGHTLY, SYNC, BATCH)) -> None:
        self.timers: tuple[str, ...] = timers
        self.next_run: datetime = READ_AT + timedelta(hours=1)
        self.journal: list[dict[str, str]] = []
        self.commands: list[tuple[str, ...]] = []
        self.paths: list[dict[str, str]] = []
        self.service_properties: dict[str, dict[str, str]] = {}

    @contextmanager
    def commands_from_fixture(self) -> Generator[None]:
        with (mock.patch.object(subprocess, "run", side_effect=self.run),
              mock.patch.object(scheduled_runs, "journal_lines", side_effect=self.lines)):
            yield

    def lines(self, *command: str) -> Generator[bytes]:
        yield from self.run(command).stdout.encode().splitlines()

    def run(self, command: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
        self.commands.append(tuple(command))
        timestamp = int(self.next_run.timestamp() * 1_000_000)
        if command[0] == "systemctl" and "list-timers" in command:
            output = json.dumps([
                {"unit": f"{timer}.timer", "activates": f"{timer}.service", "next": timestamp, "last": 0}
                for timer in self.timers
            ])
        elif command[0] == "systemctl" and "list-paths" in command:
            output = json.dumps(self.paths)
        elif command[0] == "systemctl" and "show" in command:
            sections = [
                f"Id={timer}.timer\nUnit={timer}.service\nNextElapseUSecRealtime=@{timestamp // 1_000_000}\n"
                + ("TimersCalendar={ OnCalendar=*-*-* 03:00:00 America/New_York ; next_elapse="
                   + f"@{timestamp // 1_000_000} }}\n" if timer == NIGHTLY else
                   "TimersMonotonic={ OnUnitInactiveUSec=15min ; next_elapse=1h }\n")
                for timer in self.timers if f"{timer}.timer" in command
            ]
            for name in command:
                if name.endswith(".service"):
                    properties = self.service_properties.get(name, {"Type": "oneshot"})
                    sections.append("\n".join([f"Id={name}", *(f"{key}={value}" for key, value in properties.items())]))
            output = "\n\n".join(sections)
        elif command[0] == "journalctl":
            matches: dict[str, set[str]] = {}
            for argument in command:
                if argument.startswith(("USER_UNIT=", "USER_INVOCATION_ID=", "MESSAGE_ID=",
                                        "_SYSTEMD_USER_UNIT=", "_SYSTEMD_INVOCATION_ID=")):
                    field, _, value = argument.partition("=")
                    matches.setdefault(field, set()).add(value)
            since = self.boundary(command, "--since", 0)
            until = self.boundary(command, "--until", 10**18)
            rows = [row for row in self.journal if since <= int(row["__REALTIME_TIMESTAMP"]) <= until
                    and all(row.get(field) in values for field, values in matches.items())]
            if "--grep" in command:
                pattern = command[command.index("--grep") + 1]
                rows = [row for row in rows if re.search(pattern, row.get("MESSAGE", ""))]
            rows.sort(key=lambda row: int(row["__REALTIME_TIMESTAMP"]))
            for argument in command:
                if argument.startswith("--lines="):
                    rows = rows[-int(argument.removeprefix("--lines=")):]
            if "--reverse" in command:
                rows.reverse()
            output = "\n".join(json.dumps(row) for row in rows)
        else:
            raise AssertionError(f"Unexpected timer command {command}")
        return subprocess.CompletedProcess(command, 0, output, "")

    @staticmethod
    def boundary(command: Sequence[str], name: str, default: int) -> int:
        if name not in command:
            return default
        return int(Decimal(command[command.index(name) + 1].removeprefix("@")) * 1_000_000)



class ScheduledRunsTests(unittest.TestCase):
    output: Path = Path()
    state: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        _ = self.enterContext(fsync_skipped())
        self.output = root / "page"
        self.output.mkdir()
        self.state = root / "gate"
        config = root / "config"
        _ = write_config_fixture(config / "the_list.conf")
        _ = write_config_fixture(config / "machines.conf")
        _ = write_config_fixture(config / "memory_feed.conf")
        _ = self.enterContext(isolated_staff_file(root / "staff.json", {"CONF_DIR": str(config)}))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "GATE_STATE_DIR": str(self.state), "USER_ZONE": "America/New_York",
        })))
        _ = self.enterContext(mock.patch.object(journal_files, "MACHINE_ID", root / "machine-id"))
        _ = self.enterContext(mock.patch.object(journal_files, "JOURNAL_ROOTS", (root / "journal",)))

    def test_only_user_systemctl_gets_a_missing_runtime_directory(self) -> None:
        with mock.patch.dict(os.environ), mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="")) as run:
            _ = os.environ.pop("XDG_RUNTIME_DIR", None)
            _ = scheduled_runs.command("systemctl", "--user", "list-timers")
            self.assertEqual(run.call_args.kwargs["env"]["XDG_RUNTIME_DIR"], f"/run/user/{os.getuid()}")
            self.assertNotIn("XDG_RUNTIME_DIR", os.environ)
            _ = scheduled_runs.command("systemctl", "list-timers")
            self.assertNotIn("XDG_RUNTIME_DIR", cast(dict[str, str], run.call_args.kwargs["env"]))
            os.environ["XDG_RUNTIME_DIR"] = "/fixture/runtime"
            _ = scheduled_runs.command("systemctl", "--user", "list-paths")
            self.assertEqual(run.call_args.kwargs["env"]["XDG_RUNTIME_DIR"], "/fixture/runtime")

    def test_refresh_keeps_one_row_per_timer_and_marks_finished_runs_in_the_seven_day_window(self) -> None:
        timers = TimerFixture()
        for service, invocation, age, failed in (
            (NIGHTLY, 1, timedelta(hours=3), True),
            (NIGHTLY, 2, timedelta(days=2), False),
            (NIGHTLY, 3, timedelta(days=8), True),
            (SYNC, 4, timedelta(hours=2), False),
            (BATCH, 5, timedelta(hours=1), True),
            ("unrelated-service", 6, timedelta(hours=1), False),
        ):
            timers.journal.extend(journal_run(service, invocation, READ_AT - age, failed=failed))
        timers.journal.extend(journal_run(NIGHTLY, 9, READ_AT - timedelta(minutes=1))[:-1])
        with timers.commands_from_fixture():
            report = scheduled_runs.ScheduledRuns().refresh(READ_AT)

        self.assertEqual(report["read_at"], READ_AT.timestamp())
        self.assertEqual(report["zone"], "America/New_York")
        self.assertEqual(len(report["jobs"]), 2)
        jobs = {job["timer"]: job for job in report["jobs"]}
        self.assertEqual(set(jobs), {f"{NIGHTLY}.timer", f"{SYNC}.timer"})
        nightly = jobs[f"{NIGHTLY}.timer"]
        self.assertEqual((nightly["day"]["count"], nightly["day"]["failed"]), (1, 1))
        self.assertEqual((nightly["week"]["count"], nightly["week"]["failed"]), (2, 1))
        self.assertEqual(jobs[f"{SYNC}.timer"]["week"]["count"], 1)
        self.assertEqual(nightly["next_run"], timers.next_run.timestamp())
        for text in ("03:00", "natedev"):
            self.assertIn(text, nightly["schedule"])
        self.assertRegex(nightly["schedule"], r"(?i)(daily|every day|mon.*sun)")
        self.assertTrue(nightly["description"])
        self.assertEqual(sum("list-timers" in command for command in timers.commands), 1)
        self.assertEqual(sum("show" in command for command in timers.commands), 1)

    def test_schedule_includes_path_units_that_start_the_same_service(self) -> None:
        _ = write_config_fixture(self.state.parent / "config/machines.conf",
                                 "aliases=fixture-linux laptop\n"
                                 + "fixture-linux.platform=linux\nfixture-linux.hosts=linux-host\n"
                                 + "laptop.platform=darwin\nlaptop.hosts=laptop-host\n")
        timers = TimerFixture((SYNC, NIGHTLY, "usage-collect", "buildlog-disk"))
        for path in ("/fixture/settings", "/fixture/catalog"):
            timers.paths.append({"path": path, "condition": "PathChanged", "unit": "catalog-watch.path",
                                 "activates": f"{SYNC}.service"})
        timers.paths.append({"path": "/fixture/nightly", "condition": "PathExists", "unit": "nightly-watch.path",
                             "activates": "other.service"})
        for invocation, minutes in ((1, 10), (2, 9)):
            timers.journal.extend(journal_run(SYNC, invocation, READ_AT - timedelta(minutes=minutes), seconds=1))
        with timers.commands_from_fixture():
            report = scheduled_runs.ScheduledRuns().refresh(READ_AT)

        jobs = {job["timer"]: job for job in report["jobs"]}
        sync = jobs[f"{SYNC}.timer"]
        self.assertEqual(sync["schedule"], "Every 15min from the end of the last run on fixture-linux,"
                         + " and when its watched files change")
        self.assertEqual(jobs["usage-collect.timer"]["description"], "Usage reports collect local data on fixture-linux when you request them.")
        self.assertEqual(jobs["buildlog-disk.timer"]["description"], "Records disk usage on fixture-linux for the build report.")
        self.assertEqual(sync["week"]["count"], 2)
        self.assertNotIn("watched", jobs[f"{NIGHTLY}.timer"]["schedule"])
        self.assertEqual(sum("list-paths" in command for command in timers.commands), 1)

    def test_refresh_keeps_a_running_invocation_and_reads_only_new_journal_records(self) -> None:
        timers = TimerFixture((SYNC,))
        start = READ_AT - timedelta(minutes=2)
        entries = journal_run(SYNC, 13, start)
        timers.journal.extend(entries[:-1])
        reader = scheduled_runs.ScheduledRuns()
        later = READ_AT + timedelta(minutes=5)
        with timers.commands_from_fixture():
            before = reader.refresh(READ_AT)
            timers.journal.append(entries[-1])
            after = reader.refresh(later)

        job_before, = before["jobs"]
        job_after, = after["jobs"]
        self.assertEqual(job_before["week"]["count"], 0)
        self.assertEqual(job_after["week"]["count"], 1)
        self.assertEqual(reader.invocations[f"{13:032x}"], scheduled_runs.CompletedInvocation(
            f"{SYNC}.service", start.timestamp(), (start + timedelta(minutes=5)).timestamp(), "passed"))
        history_reads = [command for command in timers.commands if command[0] == "journalctl"]
        self.assertEqual(len(history_reads), 2)
        first, second = (timers.boundary(command, "--since", 0) for command in history_reads)
        self.assertEqual(first, (READ_AT - timedelta(days=7)).timestamp() * 1_000_000)
        self.assertEqual(second, NEXT_READ_FROM * 1_000_000)

    def test_scheduled_history_streams_a_live_size_journal(self) -> None:
        service = f"{SYNC}.service"
        at = READ_AT.timestamp()
        since = at - scheduled_runs.HISTORY_SECONDS
        runs = 138_013
        source = dedent("""
            import json
            import sys

            count, first, service, started, ended = sys.argv[1:]
            write = sys.stdout.write
            for invocation in range(int(count)):
                moment = int(first) + invocation * 4_000_000
                row = {"USER_UNIT": service, "USER_INVOCATION_ID": f"{invocation:032x}",
                       "__CURSOR": "0" * 310}
                for kind, timestamp in ((started, moment), (ended, moment + 1_000_000)):
                    write(json.dumps({**row, "MESSAGE_ID": kind, "__REALTIME_TIMESTAMP": str(timestamp)}) + "\\n")
        """)
        command = (sys.executable, "-I", "-S", "-c", source, str(runs), str(round(since * 1_000_000)),
                   service, scheduled_runs.STARTED, scheduled_runs.ACTIVATED)
        for method in (scheduled_runs.ScheduledRuns.read_history, scheduled_runs.ScheduledRuns.read_new_history):
            with self.subTest(method=method.__name__):
                reader = scheduled_runs.ScheduledRuns()
                tracemalloc.start()
                try:
                    with mock.patch.object(scheduled_runs, "journal_command", return_value=command):
                        method(reader, {service}, {service}, since, at)
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                self.assertEqual(len(reader.invocations), runs)
                self.assertIsInstance(reader.invocations[f"{runs - 1:032x}"], scheduled_runs.CompletedInvocation)
                self.assertLess(peak, 64 * 1024**2)

    def test_scheduled_journal_timeout_stops_the_reader_child(self) -> None:
        command = (sys.executable, "-I", "-S", "-c", "import sys; sys.stdin.buffer.read()")
        timeout = scheduled_runs.command_timeout()
        clock = READ_AT.timestamp()
        with (subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child,
              mock.patch.object(scheduled_runs, "monotonic", side_effect=(clock, clock + timeout)),
              mock.patch.object(subprocess, "Popen", return_value=child),
              self.assertRaises(subprocess.TimeoutExpired) as expired):
            _ = list(scheduled_runs.journal_lines(*command))
        self.assertEqual(expired.exception.timeout, timeout)
        self.assertEqual(child.returncode, -signal.SIGKILL)

    def test_scheduled_history_reads_seven_days_only_for_new_services(self) -> None:
        fixture = TimerFixture((SYNC,))
        fixture.journal.extend(journal_run(SYNC, 1, READ_AT - timedelta(hours=1)))
        fixture.journal.extend(journal_run(NIGHTLY, 2, READ_AT - timedelta(hours=1)))
        reader = scheduled_runs.ScheduledRuns()

        with fixture.commands_from_fixture():
            before = reader.refresh(READ_AT)
            fixture.timers += (NIGHTLY,)
            after = reader.refresh(READ_AT + timedelta(minutes=5))

        self.assertEqual({row["name"]: row["week"]["count"] for row in before["jobs"]}, {"Claude sync": 1})
        self.assertEqual({row["name"]: row["week"]["count"] for row in after["jobs"]},
                         {"Nightly check": 1, "Claude sync": 1})
        history = [command for command in fixture.commands if command[0] == "journalctl"]
        cutoff = int((READ_AT + timedelta(minutes=5, days=-7)).timestamp() * 1_000_000)
        self.assertEqual([(fixture.boundary(command, "--since", 0),
                           tuple(arg for arg in command if arg.startswith("USER_UNIT="))) for command in history[1:]],
                         [(cutoff, (f"USER_UNIT={NIGHTLY}.service",)),
                          (NEXT_READ_FROM * 1_000_000, (f"USER_UNIT={SYNC}.service",))])

    def saved_fixture(self) -> tuple[TimerFixture, Path]:
        """Save one passed, one failed and one running run at READ_AT. The running run then ends."""
        fixture = TimerFixture((SYNC, NIGHTLY))
        fixture.journal.extend(journal_run(SYNC, 1, READ_AT - timedelta(hours=1)))
        fixture.journal.extend(journal_run(NIGHTLY, 2, READ_AT - timedelta(days=2), failed=True))
        running = journal_run(SYNC, 3, READ_AT - timedelta(minutes=2))
        fixture.journal.extend(running[:-1])
        path = self.output / scheduled_runs.SAVED_HISTORY_NAME
        with fixture.commands_from_fixture():
            _ = scheduled_runs.ScheduledRuns().refresh_with_save(READ_AT, path)
        fixture.journal.append(running[-1])
        fixture.commands.clear()
        return fixture, path

    def history_reads(self, fixture: TimerFixture) -> list[tuple[float, set[str]]]:
        """Name the start and the services of each journal read."""
        return [(fixture.boundary(command, "--since", 0) / 1_000_000,
                 {word.removeprefix("USER_UNIT=").removesuffix(".service")
                  for word in command if word.startswith("USER_UNIT=")})
                for command in fixture.commands if command[0] == "journalctl"]

    def test_saved_history_gives_the_timeline_of_a_full_read(self) -> None:
        fixture, path = self.saved_fixture()
        later = READ_AT + timedelta(minutes=5)
        reader, full = scheduled_runs.ScheduledRuns(), scheduled_runs.ScheduledRuns()
        with fixture.commands_from_fixture():
            loaded = scheduled_runs.start_refresh(reader, later, path).result(timeout=TEST_HANG_GUARD_SECS)
            reads = self.history_reads(fixture)
            expected = full.refresh(later)
        self.assertEqual(reads, [(NEXT_READ_FROM, {SYNC, NIGHTLY})])
        self.assertEqual(loaded, expected)
        self.assertEqual(reader.invocations, full.invocations)
        self.assertEqual([job["week"]["count"] for job in sorted(loaded["jobs"], key=lambda job: job["timer"])], [1, 2])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(review_link.private_name(path.name))

    def test_a_record_that_becomes_visible_after_a_refresh_is_not_lost(self) -> None:
        fixture = TimerFixture((SYNC, NIGHTLY))
        # Both records of these runs are in the part that is read two times.
        fixture.journal.extend(journal_run(SYNC, 1, READ_AT - timedelta(seconds=50), seconds=10))
        fixture.journal.extend(journal_run(NIGHTLY, 2, READ_AT - timedelta(seconds=50), failed=True, seconds=10))
        late_end = journal_run(SYNC, 3, READ_AT - timedelta(minutes=3), seconds=179)
        late_run = journal_run(NIGHTLY, 4, READ_AT - timedelta(seconds=5), seconds=4)
        fixture.journal.extend(late_end[:-1])
        path = self.output / scheduled_runs.SAVED_HISTORY_NAME
        running, loaded = scheduled_runs.ScheduledRuns(), scheduled_runs.ScheduledRuns()
        later = READ_AT + timedelta(minutes=5)
        with fixture.commands_from_fixture():
            _ = running.refresh_with_save(READ_AT, path)
            fixture.journal.extend([late_end[-1], *late_run])
            expected = scheduled_runs.ScheduledRuns().refresh(later)
            self.assertEqual([job["week"]["count"] for job in expected["jobs"]], [2, 2])
            self.assertEqual(running.refresh(later), expected)
            self.assertEqual(loaded.refresh_with_save(later, path), expected)
        self.assertEqual(running.invocations, loaded.invocations)

    def test_the_second_read_of_records_stays_in_the_seven_days(self) -> None:
        fixture, path = self.saved_fixture()
        later = READ_AT + timedelta(days=7, seconds=-30)
        with fixture.commands_from_fixture():
            _ = scheduled_runs.ScheduledRuns().refresh_with_save(later, path)
        self.assertEqual(self.history_reads(fixture), [((later - timedelta(days=7)).timestamp(), {SYNC, NIGHTLY})])

    def test_a_bad_saved_history_gives_a_full_read(self) -> None:
        fixture, path = self.saved_fixture()
        good = path.read_text()
        later = READ_AT + timedelta(minutes=5)
        at, sync, identity = READ_AT.timestamp(), f"{SYNC}.service", "f" * 32
        with fixture.commands_from_fixture():
            expected = scheduled_runs.ScheduledRuns().refresh(later)

        def field(name: str, value: object) -> str:
            return json.dumps({**cast(dict[str, object], json.loads(good)), name: value})

        def run(*values: object) -> str:
            saved = cast(dict[str, list[object]], json.loads(good))
            return json.dumps({**saved, "runs": [*saved["runs"], list(values)]})

        cases = {
            "empty": "", "cut": good[:-9], "deep": "[" * 200_000, "not an object": "[]",
            "other version": field("version", scheduled_runs.SAVED_HISTORY_VERSION + 1), "true version": field("version", True),
            "other history length": field("history_seconds", scheduled_runs.HISTORY_SECONDS * 2),
            "no history length": field("history_seconds", None),
            "text read time": field("read_at", str(at)), "infinite read time": field("read_at", float("inf")),
            "NaN read time": field("read_at", float("nan")),
            "later read time": field("read_at", later.timestamp() + 1),
            "old read time": json.dumps({**cast(dict[str, object], json.loads(good)), "runs": [],
                                         "read_at": later.timestamp() - scheduled_runs.HISTORY_SECONDS - 1}),
            "services not a list": field("services", sync), "service not text": field("services", [sync, 1]),
            "service name": field("services", [sync, f"{NIGHTLY}.service", "other.timer"]),
            "oneshot not saved": field("oneshot", ["other.service"]),
            "other oneshot": field("oneshot", [sync]),
            "runs not a list": field("runs", {}), "run not a list": field("runs", [1]),
            "short run": run(identity, sync), "long run": run(identity, sync, at - 2, at - 1, "passed", 1),
            "identity": run("F" * 32, sync, at - 1), "identity type": run(1, sync, at - 1),
            "same identity": run(f"{1:032x}", sync, at - 1),
            "other service": run(identity, "other.service", at - 1),
            "text time": run(identity, sync, "1"), "whole time": run(identity, sync, 1),
            "infinite start": run(identity, sync, float("-inf")), "NaN start": run(identity, sync, float("nan")),
            "NaN end": run(identity, sync, at - 1, float("nan"), "passed"),
            "running run after the read": run(identity, sync, at + 1),
            "end before start": run(identity, sync, at - 1, at - 2, "passed"),
            "end after the read": run(identity, sync, at - 1, at + 1, "passed"),
            "status": run(identity, sync, at - 2, at - 1, "running"),
            "status type": run(identity, sync, at - 2, at - 1, True),
        }
        full_read = [((later - timedelta(days=7)).timestamp(), {SYNC, NIGHTLY})]
        for name, content in cases.items():
            with self.subTest(name), fixture.commands_from_fixture(), redirect_stderr(StringIO()):
                _ = path.write_text(content)
                fixture.commands.clear()
                self.assertEqual(scheduled_runs.ScheduledRuns().refresh_with_save(later, path), expected)
                self.assertEqual(self.history_reads(fixture), full_read)
                self.assertEqual(json.loads(path.read_text())["read_at"], later.timestamp())
        with self.subTest("not UTF-8"), fixture.commands_from_fixture(), redirect_stderr(StringIO()):
            _ = path.write_bytes(b"\xff")
            self.assertEqual(scheduled_runs.ScheduledRuns().refresh_with_save(later, path), expected)
        with self.subTest("absent"), fixture.commands_from_fixture(), redirect_stderr(StringIO()) as errors:
            path.unlink()
            self.assertEqual(scheduled_runs.ScheduledRuns().refresh_with_save(later, path), expected)
            self.assertEqual(errors.getvalue(), "")

    def test_a_changed_service_type_reads_the_full_history_again(self) -> None:
        fixture, path = self.saved_fixture()
        later = READ_AT + timedelta(minutes=5)
        reader = scheduled_runs.ScheduledRuns()
        with fixture.commands_from_fixture():
            _ = reader.refresh_with_save(READ_AT, path)
            fixture.service_properties[f"{SYNC}.service"] = {"Type": "simple"}
            expected = scheduled_runs.ScheduledRuns().refresh(later)
            self.assertEqual(reader.refresh_with_save(later, path), expected)
        self.assertEqual(json.loads(path.read_text())["oneshot"], [f"{NIGHTLY}.service"])

    def test_a_new_service_after_the_load_gets_a_full_read(self) -> None:
        fixture, path = self.saved_fixture()
        fixture.timers += ("usage-collect",)
        fixture.journal.extend(journal_run("usage-collect", 4, READ_AT - timedelta(days=3)))
        later = READ_AT + timedelta(minutes=5)
        with fixture.commands_from_fixture():
            loaded = scheduled_runs.ScheduledRuns().refresh_with_save(later, path)
            reads = self.history_reads(fixture)
            self.assertEqual(loaded, scheduled_runs.ScheduledRuns().refresh(later))
        self.assertEqual(reads, [((later - timedelta(days=7)).timestamp(), {"usage-collect"}),
                                 (NEXT_READ_FROM, {SYNC, NIGHTLY})])
        self.assertEqual(json.loads(path.read_text())["read_at"], later.timestamp())

    def test_only_a_full_read_saves_the_history(self) -> None:
        fixture, path = self.saved_fixture()
        before = path.read_bytes()
        reader = scheduled_runs.ScheduledRuns()
        with fixture.commands_from_fixture():
            for minutes in (5, 10):
                _ = reader.refresh_with_save(READ_AT + timedelta(minutes=minutes), path)
                self.assertEqual(path.read_bytes(), before)
            reader.save(path)
            fixture.commands.clear()
            _ = scheduled_runs.ScheduledRuns().refresh_with_save(READ_AT + timedelta(minutes=15), path)
        self.assertEqual(self.history_reads(fixture),
                         [((READ_AT + timedelta(minutes=9)).timestamp(), {SYNC, NIGHTLY})])

    def test_a_save_after_a_failed_refresh_keeps_the_last_good_history(self) -> None:
        fixture, path = self.saved_fixture()
        reader = scheduled_runs.ScheduledRuns()
        with fixture.commands_from_fixture():
            _ = reader.refresh_with_save(READ_AT, path)
            before = cast(dict[str, object], json.loads(path.read_text()))
            fixture.timers += ("usage-collect",)
            fixture.journal.extend(journal_run("usage-collect", 4, READ_AT - timedelta(days=3)))
            with (mock.patch.object(reader, "read_new_history", side_effect=subprocess.TimeoutExpired("journalctl", 1)),
                  self.assertRaises(subprocess.TimeoutExpired)):
                _ = reader.refresh_with_save(READ_AT + timedelta(minutes=5), path)
            reader.save(path)
        self.assertEqual(json.loads(path.read_text()), before)

    def test_a_failed_save_prints_one_line_and_keeps_the_timeline(self) -> None:
        fixture, path = self.saved_fixture()
        path.unlink()
        path.mkdir()
        with fixture.commands_from_fixture(), redirect_stderr(StringIO()) as errors:
            reader = scheduled_runs.ScheduledRuns()
            timeline = reader.refresh(READ_AT)
            reader.save(path)
        self.assertEqual(len(timeline["jobs"]), 2)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("The timer history is not saved", errors.getvalue())

    def test_only_a_later_refresh_names_the_journal_files(self) -> None:
        folder = journal_files.JOURNAL_ROOTS[0] / "fixture-machine"
        folder.mkdir(parents=True)
        _ = journal_files.MACHINE_ID.write_text("fixture-machine\n")
        open_file = folder / f"user-{os.getuid()}.journal"
        open_file.touch()
        (folder / "system.journal").touch()
        fixture = TimerFixture((SYNC,))
        fixture.journal.extend(journal_run(SYNC, 1, READ_AT + timedelta(minutes=1), seconds=60))
        reader = scheduled_runs.ScheduledRuns()

        with fixture.commands_from_fixture():
            _ = reader.refresh(READ_AT)
            report = reader.refresh(READ_AT + timedelta(minutes=5))

        named = [[word for word in command if word.startswith("--file=")]
                 for command in fixture.commands if command[0] == "journalctl"]
        self.assertEqual(named, [[], [f"--file={open_file}"]])
        self.assertEqual(report["jobs"][0]["week"]["count"], 1)

    def test_a_named_file_that_fails_during_the_read_adds_no_boundary(self) -> None:
        folder = journal_files.JOURNAL_ROOTS[0] / "fixture-machine"
        folder.mkdir(parents=True)
        _ = journal_files.MACHINE_ID.write_text("fixture-machine\n")
        (folder / f"user-{os.getuid()}.journal").touch()
        service = f"{SYNC}.service"
        start, failed, ended = ({"USER_UNIT": service, "USER_INVOCATION_ID": f"{1:032x}", "MESSAGE_ID": kind,
                                 "__REALTIME_TIMESTAMP": str(int((READ_AT.timestamp() + second) * 1_000_000))}
                                for second, kind in enumerate((STARTED, FAILED, scheduled_runs.DEACTIVATED)))

        def lines(*command: str) -> Generator[bytes]:
            named = any(word.startswith("--file=") for word in command)
            for row in (start, ended) if named else (start, failed, ended):
                yield json.dumps(row).encode()
            if named:
                raise subprocess.CalledProcessError(1, command)

        reader = scheduled_runs.ScheduledRuns()
        with mock.patch.object(scheduled_runs, "journal_lines", side_effect=lines):
            reader.read_new_history([service], [], READ_AT.timestamp(), READ_AT.timestamp() + 10)
        self.assertEqual(reader.invocations, {f"{1:032x}": scheduled_runs.CompletedInvocation(
            service, READ_AT.timestamp(), READ_AT.timestamp() + 1, "failed")})

    def test_service_activation_counts_as_running_until_deactivation(self) -> None:
        for service_type in ("simple", "exec", "notify", "notify-reload", "forking", "dbus", "idle"):
            with self.subTest(service_type=service_type):
                self.check_service_activation(service_type)

    def check_service_activation(self, service_type: str) -> None:
        service = f"{SYNC}.service"
        identity = f"{1:032x}"
        start = READ_AT - timedelta(minutes=1)
        end = READ_AT + timedelta(minutes=5)
        entries = journal_run(SYNC, 1, start)
        fixture = TimerFixture((SYNC,))
        if service_type != "simple":
            fixture.journal.append(entries[0])
        fixture.journal.append({**entries[0], "MESSAGE_ID": scheduled_runs.ACTIVATED})
        fixture.service_properties[service] = {"Type": service_type, "ActiveState": "active", "InvocationID": identity}
        reader = scheduled_runs.ScheduledRuns()

        with fixture.commands_from_fixture():
            running = reader.refresh(READ_AT)
            cursor = round(READ_AT.timestamp() * 1_000_000)
            self.assertEqual(scheduled_runs.read_log_page(f"{SYNC}.timer", cursor, cursor, 1)["runs"], [])
            fixture.journal.append({**entries[-1], "MESSAGE_ID": scheduled_runs.DEACTIVATED})
            fixture.service_properties[service]["ActiveState"] = "inactive"
            done = reader.refresh(end)
            cursor = round(end.timestamp() * 1_000_000)
            log, = scheduled_runs.read_log_page(f"{SYNC}.timer", cursor, cursor, 1)["runs"]

        started, = running["jobs"]
        ended, = done["jobs"]
        self.assertEqual(started["week"], {"count": 0, "failed": 0, "marks": "", "running": 1})
        self.assertEqual(ended["week"]["count"], 1)
        self.assertNotIn("running", ended["week"])
        self.assertEqual((log["id"], log["status"], log["start"]), (identity, "passed", start.timestamp()))

    def test_refresh_keeps_a_small_timeline_and_does_not_read_or_write_excerpts(self) -> None:
        timers = TimerFixture((SYNC,))
        for invocation in range(1, 1801):
            timers.journal.extend(journal_run(SYNC, invocation, READ_AT - timedelta(seconds=400 + invocation)))
        with timers.commands_from_fixture():
            report = scheduled_runs.ScheduledRuns().refresh(READ_AT)
        history, = [command for command in timers.commands if command[0] == "journalctl"]
        self.assertIn("--output-fields=USER_UNIT,USER_INVOCATION_ID,MESSAGE_ID", history)
        self.assertEqual(list(self.output.iterdir()), [])
        payload = json.dumps(report)
        self.assertNotIn("production/", payload)
        self.assertLess(len(payload), 1500)
        job, = report["jobs"]
        self.assertEqual(job["week"]["count"], 1800)

    def test_selected_routine_log_contains_only_its_own_output(self) -> None:
        timers = TimerFixture((SYNC,))
        recent = journal_run(SYNC, 7, READ_AT - timedelta(hours=1))
        older = journal_run(SYNC, 8, READ_AT - timedelta(hours=2))
        wrong_unit = {**recent[1], "_SYSTEMD_USER_UNIT": "other.service", "MESSAGE": "Wrong service output"}
        timers.journal.extend([*recent, *older, wrong_unit])
        at = int(READ_AT.timestamp() * 1_000_000)
        query = f"timer={SYNC}.timer&at={at}&before={at}&limit=1"
        with timers.commands_from_fixture():
            first = scheduled_runs.log_page(query, READ_AT)
            before = first["before"]
            self.assertIsInstance(before, int)
            second = scheduled_runs.log_page(f"timer={SYNC}.timer&at={at}&before={before}&limit=1", READ_AT)
        new, = first["runs"]
        old, = second["runs"]
        self.assertIn("production/test_fixture_7.py", "\n".join(new["lines"]))
        self.assertNotIn("test_fixture_8.py", "\n".join(new["lines"]))
        self.assertNotIn("Wrong service output", "\n".join(new["lines"]))
        self.assertIn("production/test_fixture_8.py", "\n".join(old["lines"]))
        self.assertIsNone(new["assigned_at"])

    def test_a_running_invocation_has_no_result_until_completion(self) -> None:
        timers = TimerFixture((SYNC,))
        start = READ_AT - timedelta(minutes=1)
        timers.journal.extend(journal_run(SYNC, 31, start)[:-1])
        reader = scheduled_runs.ScheduledRuns()
        with timers.commands_from_fixture():
            _ = reader.refresh(READ_AT)
        self.assertEqual(reader.invocations[f"{31:032x}"], scheduled_runs.RunningInvocation(f"{SYNC}.service", start.timestamp()))

    def test_failed_nightly_uses_the_assignment_and_the_exact_list_result_close_time(self) -> None:
        timers = TimerFixture((NIGHTLY,))
        start = READ_AT - timedelta(hours=3)
        finished = start + timedelta(minutes=4)
        assigned = finished + timedelta(minutes=8)
        fixed = assigned + timedelta(minutes=35)
        timers.journal.extend(journal_run(NIGHTLY, 11, start, failed=True))
        other_run_started = start - timedelta(days=1)
        timers.journal.extend(journal_run(NIGHTLY, 12, other_run_started, failed=True))
        result_id = "a" * 24
        other_result_id = "b" * 24
        owner = fixture_member("showrunner", name="builds")
        keeper = fixture_member("producer", name="morty")
        _ = write_config_fixture(self.state.parent / "config/console.conf", f"page.list.owner={keeper.id}\n")
        _ = self.enterContext(accepting_console_text())
        unit = fixture_member("unit", name="verify", parent=owner.id)
        directory = self.state / "nightly-red"
        directory.mkdir(parents=True)
        gate.save_nightly_red(directory, gate.NightlyRedResult(
            result_id, "main", "fixture-tree", finished.isoformat(), (), "failed", "passed",
            assignment=gate.NightlyFixAssigned(str(unit.id), assigned.isoformat())))
        gate.save_nightly_red(directory, gate.NightlyRedResult(
            other_result_id, "main", "older-tree", (other_run_started + timedelta(minutes=4)).isoformat(),
            (), "failed", "passed"))

        with (mock.patch.object(the_list, "now", return_value=assigned),
              mock.patch.object(the_list, "_send_assignment_notice")):
            linked = the_list.add(keeper.id, "Fix the nightly check", owner=unit.id, source="fixture",
                                  changes={"evidence": f"Nightly result {result_id}."})
            similar = the_list.add(keeper.id, "Fix another check", owner=unit.id, source="fixture",
                                   changes={"evidence": f"Nightly result {other_result_id}c."})
        with mock.patch.object(the_list, "now", return_value=fixed):
            _ = the_list.close(keeper.id, linked.id, "Fixed the type error.", source="fixture")
        with mock.patch.object(the_list, "now", return_value=fixed + timedelta(minutes=1)):
            _ = the_list.close(keeper.id, similar.id, "Fixed a different error.", source="fixture")

        at = int(READ_AT.timestamp() * 1_000_000)
        with timers.commands_from_fixture():
            page = scheduled_runs.log_page(f"timer={NIGHTLY}.timer&at={at}&before={at}&limit=2", READ_AT)
        logs = page["runs"]
        self.assertEqual((logs[0]["assigned_unit"], logs[0]["assigned_at"], logs[0]["fixed_at"]),
                         ("builds/verify", assigned.timestamp(), fixed.timestamp()))
        self.assertIn("test_fixture_11.py", "\n".join(logs[0]["lines"]))
        self.assertIn("test_fixture_12.py", "\n".join(logs[1]["lines"]))
        self.assertIsNone(logs[1]["assigned_at"])
        self.assertIsNone(logs[1]["fixed_at"])

    def test_a_timer_without_page_text_reports_the_missing_entry(self) -> None:
        unknown = "fixture-no-page-text"
        timers = TimerFixture((unknown,))
        with (mock.patch.object(subprocess, "run", side_effect=timers.run),
              self.assertRaisesRegex(ValueError, rf"{unknown}\.timer")):
            _ = scheduled_runs.read_timers()

    def test_a_missing_description_keeps_the_known_jobs_visible(self) -> None:
        timers = TimerFixture((SYNC, "unknown-fixture-job"))
        with timers.commands_from_fixture():
            report = scheduled_runs.ScheduledRuns().refresh(READ_AT)
        self.assertIn("unknown-fixture-job.timer", report.get("error", ""))
        job, = report["jobs"]
        self.assertEqual(job["timer"], f"{SYNC}.timer")
