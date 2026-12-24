"""Test the history reports with private gate records and a private repository."""

from __future__ import annotations

from collections.abc import Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, closing, contextmanager, redirect_stderr, redirect_stdout
from datetime import UTC, datetime, tzinfo
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import re
import select
import shlex
import socket
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event
import time
from typing import TYPE_CHECKING, BinaryIO, Self, cast, override
import unittest
from unittest import mock

from scripts.agents import remote
from scripts.lib import conf, file_lock
from scripts.aws_target import ledger
from scripts.production import staff
from scripts.production.staff_test_support import isolated_staff_file, recorded_showrunner
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

if TYPE_CHECKING:
    from scripts.buildlog import parse, record, repository, store
    from scripts.buildlog.index import index_path_in
    from scripts.buildlog.test_index import call, configure_cleanup, encode, step
    from scripts.lib.rerun_test_support import initialize_repository
    from scripts.lint.memory_test_support import write_config_fixture
    from scripts.production.gate_modules import discover_test_modules
    from scripts.test_times import gate_record, show
    from scripts.test_times.gate_record import GateRun, ModuleRun, TestTime
    from scripts.test_times.gate_record_test_support import fixture_executions, gate_run, remove_run_measurements
else:
    from scripts.test_times import gate_record, show
    from scripts.buildlog import parse, record, repository, store
    from scripts.buildlog.index import index_path_in
    from scripts.buildlog.test_index import call, configure_cleanup, encode, step
    from scripts.lib.rerun_test_support import initialize_repository
    from scripts.lint.memory_test_support import write_config_fixture
    from scripts.production.gate_modules import discover_test_modules
    from scripts.test_times.gate_record import GateRun, ModuleRun, TestTime
    from scripts.test_times.gate_record_test_support import fixture_executions, gate_run, remove_run_measurements

EPOCH = datetime(2026, 11, 3, 14, 30, tzinfo=UTC).timestamp()
HOST = store.host_name()
REPORT_PRINT_WAIT_SECS = 60
REPORT_COMMANDS = (("top",), ("suites",), ("suite", "tools"),
                   ("module", "tools/test_alpha.py"), ("test", "target"))

REPORT_PROCESS = """\
import os
from pathlib import Path
import runpy
import socket
import sys
report = runpy.run_path(str(Path(sys.argv[1]) / 'scripts/test_times/show.py'))
main = report['main']
main.__globals__['TOOL_REPOSITORY'] = Path(sys.argv[2])
report_datetime = report['datetime']
class ReportTime(report_datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(float(os.environ['TEST_REPORT_EPOCH']), tz)
main.__globals__['datetime'] = ReportTime
index = report['index']
if sys.argv[3]:
    table = sys.argv[3]
    columns, key, description = index.TABLES[table]
    index.TABLES[table] = (columns + [('fixture_column', 'TEXT', 'fixture column')], key, description)
event = socket.socket(fileno=int(sys.argv[4]))
parent = os.getpid()
update = index.update_in
if os.environ.get('TEST_LOCKED_INDEX'):
    from contextlib import contextmanager
    update_lock = index.update_lock_in
    @contextmanager
    def report_update_lock(root):
        if os.getpid() == parent:
            event.sendall(b'U')
        with update_lock(root):
            yield
    index.update_lock_in = report_update_lock
def refresh(root, *, build=True):
    if os.getpid() != parent:
        event.sendall(b'S')
        event.recv(1)
    return update(root, build=build)
index.update_in = refresh
status = main(sys.argv[5:])
os.close(1)
os.close(2)
os.waitpid(-1, 0)
os._exit(status)
"""


class ReportTime(datetime):
    @classmethod
    @override
    def now(cls, tz: tzinfo | None = None) -> Self:
        return cls.fromtimestamp(EPOCH + 300, tz)


def run(*arguments: str) -> tuple[int, str, str]:
    # These report assertions use a complete snapshot. Process tests cover refreshes.
    _ = show.index.update()
    return report_without_update(*arguments)


def report_without_update(*arguments: str) -> tuple[int, str, str]:
    output = io.StringIO()
    errors = io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors), mock.patch.object(show, "refresh_after_report"):
        status = show.main(list(arguments))
    return status, output.getvalue(), errors.getvalue()


def write_trend_ledger(directory: Path, reservations: Sequence[ledger.GateReservation]) -> None:
    book = ledger.CostLedger(directory)
    book.record_inventory(ledger.ResourceInventory(int(EPOCH),
        (ledger.PricedResource("storage", Decimal(0)),), "fixture inventory"))
    document = cast(dict[str, object], json.loads(book.path.read_text()))
    document["gate_reservations"] = [
        {"attempt": row.attempt, "at": row.at, "expires": row.expires,
         "usd_per_hour": str(row.usd_per_hour), "allowance_usd": str(row.allowance_usd),
         "applied_usd_per_hour": str(row.rate.usd_per_hour), "rate_source": row.rate.source,
         "instance_type": row.instance_type,
         "state": ({"kind": "absent", "at": row.state.at} if isinstance(row.state, ledger.GateAbsent) else
                   {"kind": "terminated", "at": row.state.at, "instance_id": row.state.instance_id}),
         **({"booked_allowance": {"usd": str(row.booked_allowance.usd), "source": row.booked_allowance.source}}
            if isinstance(row.booked_allowance, ledger.GateAllowance) else {})}
        for row in reservations if isinstance(row.state, (ledger.GateAbsent, ledger.GateTerminated))]
    _ = book.path.write_text(json.dumps(document))


def trend_tables(output: str) -> dict[str, list[list[str]]]:
    tables: dict[str, list[list[str]]] = {}
    heading = ""
    for line in output.splitlines():
        if line.endswith((" full suite runs", " type check alone runs", " targeted tests")):
            heading = line
            tables[heading] = []
        elif not re.fullmatch(r"\d+ of \d+ runs have no cost record\.", line):
            tables[heading].append(re.split(r"  +", line.strip()))
    return tables


def module_run(module: str, wall_s: float, *, suite: str = "tools", attempt: int = 1,
               restart: str = "", missing: str = "", status: int = 0,
               tests: Sequence[TestTime] = ()) -> ModuleRun:
    return {
        "suite": suite, "module": module, "attempt": attempt,
        "wall_s": wall_s, "cpu_s": wall_s / 2, "peak_mib": 12.0, "status": status,
        "tests_run": 0 if missing else 13, "failures": int(status != 0), "errors": 0, "skipped": 0,
        "tests_s": 0.0 if missing else wall_s / 4, "tests": list(tests), "restart": restart, "times_missing": missing,
        "log": "",
    }


def type_job(wall_s: float) -> ModuleRun:
    row = module_run(gate_record.TYPE_CHECK_JOB[1], wall_s, suite=gate_record.TYPE_CHECK_JOB[0])
    row.update(tests_run=0, tests_s=0.0)
    return row


class TestTimesTests(unittest.TestCase):
    root: Path = Path()
    repo: Path = Path()
    config: Path = Path()
    log: Path = Path()
    tool_identity: str = ""
    next_id: int = 0

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.root / "home" / ".claude"
        self.config = self.root / "config"
        self.log = self.root / "buildlog"
        self.next_id = 0
        self.enterContext(mock.patch.dict(os.environ, {
            "BUILDLOG_DIR": str(self.log), "CONF_DIR": str(self.config),
            "HOME": str(self.root / "home"), "USER_ZONE": "America/New_York",
            "BUILD_TARGETS_STATE_DIR": str(self.root / "targets"),
        }))
        _ = configure_cleanup(self, self.log)
        _ = write_config_fixture(self.config / "test_times.conf",
                                 "slowest.claude_commands.runs=3\nslowest.nextest.max_age_days=7\n"
                                 + "nextest_slow_test_s=1.0\ntrend_settle_minutes=45\n")
        _ = write_config_fixture(self.config / "buildlog.conf")
        _ = self.enterContext(mock.patch.object(show, "datetime", ReportTime))
        for name in ("test_alpha.py", "test_beta.py", "test_missing.py"):
            path = self.repo / "scripts" / "tools" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text("# A live fixture module.\n", encoding="utf-8")
        initialize_repository(self.repo, self.root / "claude-origin.git", os.environ)
        self.enterContext(isolated_staff_file(self.root / "staff.json", {
            "CONF_DIR": str(self.config),
            "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
        }))
        self.record_showrunner("builds", self.repo)
        _ = self.enterContext(mock.patch.object(show, "TOOL_REPOSITORY", self.repo))
        self.tool_identity = repository.repository_key(str(self.repo))
        _ = self.enterContext(chdir(self.repo))

    def record_showrunner(self, name: str, checkout: Path) -> None:
        document = checkout / "plans" / f"{name}-production.md"
        document.parent.mkdir(exist_ok=True)
        _ = document.write_text(f"# Production — {name}\n", encoding="utf-8")
        _ = recorded_showrunner(name, document)

    def repository(self, name: str) -> tuple[Path, str]:
        path = self.root / name
        path.mkdir()
        initialize_repository(path, self.root / f"{name}-origin.git", os.environ)
        return path, repository.repository_key(str(path))

    def write_nextest(self, repository: tuple[Path, str], text: str, *, epoch: float = EPOCH,
                      host: str = HOST, call_id: str = "", caller: str = "test") -> None:
        self.next_id += 1
        path, identity = repository
        argv = ["cargo", "nextest", "run", "--workspace"]
        entry = step(
            f"nextest-{self.next_id}", step="nextest", argv=argv, host=host, call_id=call_id,
            started_at=store.utc_iso(epoch), ended_at=store.utc_iso(epoch + 30),
            cwd=str(path), worktree=str(path), repo_path=str(path), caller=caller, repo_identity=identity,
            **parse.log_facts("nextest", text),
        )
        if identity == store.UNKNOWN_IDENTITY:
            del entry["repo_path"]
        store.append_line(store.host_file(host, epoch), entry)

    def write_run(self, modules: list[ModuleRun], *, epoch: float = EPOCH,
                  host: str = HOST, aborted: bool = False, status: int = 0,
                  checkout: str = "", sha: str | None = None) -> None:
        self.next_id += 1
        suites: list[gate_record.SuiteRun] = [
            {"suite": suite, "wall_s": sum(row["wall_s"] for row in modules if row["suite"] == suite),
             "status": status} for suite in dict.fromkeys(row["suite"] for row in modules)
            if suite != gate_record.TYPE_CHECK_JOB[0]
        ]
        run: GateRun = {
            **gate_run(), "started_at": store.utc_iso(epoch), "ended_at": store.utc_iso(epoch + 30),
            "wall_s": 30.0, "hold_wait_s": 2.0, "selection": "full", "reason": "fixture run",
            "status": status, "aborted": aborted, "suites": suites, "modules": modules,
            "checkout": checkout or str(self.repo),
            "slow_test_s": gate_record.slow_test_s(),
        }
        if sha is not None:
            run["sha"] = sha
        with mock.patch.object(record, "new_id", return_value=f"history-{self.next_id}"), \
                mock.patch.object(socket, "gethostname", return_value=host):
            gate_record.write_gate_run(run, fixture_executions(run))

    def report(self, *arguments: str, update_index: bool = True) -> str:
        report = run if update_index else report_without_update
        status, output, errors = report(*arguments)
        self.assertEqual(status, 0, output + errors)
        return output

    @contextmanager
    def report_process(self, changed_table: str = "", *arguments: str,
                       wait_for_refresh: bool = True) -> Generator[tuple[subprocess.Popen[bytes], socket.socket]]:
        event, child_event = socket.socketpair()
        event.settimeout(TEST_HANG_GUARD_SECS)
        process = subprocess.Popen(
            [str(Path(__file__).resolve().parents[1] / "lib/py"), "-c", REPORT_PROCESS, str(Path(__file__).resolve().parents[2]),
             str(self.repo), changed_table, str(child_event.fileno()),
             *(arguments or ("top", "--repo", str(self.repo)))],
            cwd=self.root, env={**os.environ, "TEST_REPORT_EPOCH": str(EPOCH + 300)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(child_event.fileno(),),
        )
        child_event.close()
        try:
            if wait_for_refresh:
                self.assertEqual(event.recv(1), b"S")
            yield process, event
        finally:
            try:
                event.sendall(b"F")
            except BrokenPipeError:
                pass
            event.close()
            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 0)

    def report_pipe(self, pipe: BinaryIO) -> str:
        chunks: list[bytes] = []
        while True:
            ready, _, _ = select.select([pipe], [], [], TEST_HANG_GUARD_SECS)
            self.assertTrue(ready, "The report pipe stayed open during the refresh")
            chunk = os.read(pipe.fileno(), 65536)
            if not chunk:
                return b"".join(chunks).decode()
            chunks.append(chunk)

    def test_first_report_closes_its_pipe_before_refresh_and_later_report_has_new_rows(self) -> None:
        self.write_run([module_run("test_alpha.py", 8.0)])
        _ = show.index.update()
        with closing(sqlite3.connect(index_path_in(self.log))) as writer, writer:
            writer.execute("UPDATE meta SET value=? WHERE key='updated_at'", (str(EPOCH),)).close()
        self.write_run([module_run("test_beta.py", 9.0)], epoch=EPOCH + 60)
        with self.report_process() as (process, event):
            first = self.report_pipe(cast(BinaryIO, process.stdout))
            errors = self.report_pipe(cast(BinaryIO, process.stderr))
            self.assertIn("tools/test_alpha.py", first)
            self.assertNotIn("tools/test_beta.py", first.split("unmeasured:")[0])
            self.assertEqual(errors, "rows as of 09:30 EST\n")
            self.assertIsNone(process.poll(), "The supervisor must still wait for its refresh child")
            event.sendall(b"F")
        with self.report_process() as (process, event):
            later = self.report_pipe(cast(BinaryIO, process.stdout))
            self.assertIn("tools/test_beta.py", later.split("unmeasured:")[0])
            event.sendall(b"F")

    def test_report_reads_complete_rows_during_a_refresh_larger_than_five_mib(self) -> None:
        self.write_run([module_run("test_alpha.py", 8.0)])
        _ = show.index.update()
        program = """
import socket
import sys
from scripts.buildlog import index
with socket.socket(fileno=int(sys.argv[2])) as event, index.update_lock_in(index.store.root()):
    connection = index.open_for_update(index.index_path())
    try:
        connection.execute("BEGIN IMMEDIATE").close()
        connection.execute("UPDATE gate_modules SET times_missing=?", ("x" * (6 * 1024 * 1024),)).close()
        event.sendall(b"W")
        event.recv(1)
        connection.execute("ROLLBACK").close()
    finally:
        connection.close()
"""
        event, child_event = socket.socketpair()
        with event, child_event:
            event.settimeout(TEST_HANG_GUARD_SECS)
            writer = subprocess.Popen(
                [str(Path(__file__).resolve().parents[1] / "lib/py"), "-c", program, str(Path(__file__).resolve().parents[2]),
                 str(child_event.fileno())], env=dict(os.environ), pass_fds=(child_event.fileno(),),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                self.assertEqual(event.recv(1), b"W")
                with self.report_process(wait_for_refresh=False) as (process, refresh):
                    try:
                        ready, _, _ = select.select([cast(BinaryIO, process.stdout)], [], [], REPORT_PRINT_WAIT_SECS)
                        self.assertTrue(ready, "The list must print while the refresh holds its changed rows")
                        output = self.report_pipe(cast(BinaryIO, process.stdout))
                        self.assertIn("tools/test_alpha.py", output.split("unmeasured:")[0])
                        self.assertEqual(refresh.recv(1), b"S")
                    finally:
                        event.sendall(b"F")
                        output, errors = writer.communicate(timeout=TEST_HANG_GUARD_SECS)
                        self.assertEqual(writer.returncode, 0, output + errors)
            finally:
                if writer.poll() is None:
                    writer.terminate()
                    _ = writer.communicate(timeout=TEST_HANG_GUARD_SECS)

    def test_report_reads_an_older_index_while_a_non_gate_schema_builds(self) -> None:
        self.write_run([module_run("test_alpha.py", 8.0)])
        _ = show.index.update()
        self.write_run([module_run("test_beta.py", 9.0)], epoch=EPOCH + 60)
        with self.report_process("steps") as (process, event):
            output = self.report_pipe(cast(BinaryIO, process.stdout))
            self.assertIn("tools/test_alpha.py", output)
            self.assertNotIn("tools/test_beta.py", output.split("unmeasured:")[0])
            event.sendall(b"F")

    def test_report_keeps_index_only_rows_after_an_exclusive_lock_exceeds_the_read_wait(self) -> None:
        _ = write_config_fixture(self.config / "buildlog.conf", "index_read_wait_seconds=0.05")
        self.write_run([module_run("test_alpha.py", 8.0)])
        _ = show.index.update()
        with closing(sqlite3.connect(index_path_in(self.log))) as connection, connection:
            connection.execute("UPDATE gate_modules SET module='test_beta.py'").close()
        program = """
import socket
import sys
from scripts.buildlog import index
with socket.socket(fileno=int(sys.argv[2])) as event, index.update_lock_in(index.store.root()):
    connection = index.open_for_update(index.index_path())
    try:
        connection.execute("PRAGMA locking_mode = EXCLUSIVE").close()
        connection.execute("BEGIN EXCLUSIVE").close()
        event.sendall(b'W')
        event.recv(1)
        connection.execute("COMMIT").close()
    finally:
        connection.close()
"""
        event, child_event = socket.socketpair()
        with event, child_event:
            event.settimeout(TEST_HANG_GUARD_SECS)
            writer = subprocess.Popen(
                [str(Path(__file__).resolve().parents[1] / "lib/py"), "-c", program, str(Path(__file__).resolve().parents[2]),
                 str(child_event.fileno())], env=dict(os.environ), pass_fds=(child_event.fileno(),),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                self.assertEqual(event.recv(1), b"W")
                with closing(sqlite3.connect(show.index.read_only_uri(self.log), uri=True,
                        timeout=conf.read("buildlog").number("index_read_wait_seconds"))) as reader:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                        reader.execute("SELECT COUNT(*) FROM gate_modules").close()
                with mock.patch.dict(os.environ, {"TEST_LOCKED_INDEX": "1"}), \
                        self.report_process(wait_for_refresh=False) as (process, refresh):
                    try:
                        self.assertEqual(refresh.recv(1), b"U")
                    finally:
                        event.sendall(b"F")
                        output, errors = writer.communicate(timeout=TEST_HANG_GUARD_SECS)
                        self.assertEqual(writer.returncode, 0, output + errors)
                    output = self.report_pipe(cast(BinaryIO, process.stdout))
                    self.assertIn("tools/test_beta.py", output.split("unmeasured:")[0])
                    self.assertEqual(refresh.recv(1), b"S")
                with closing(show.index.read_only()) as reader:
                    self.assertEqual(reader.execute("SELECT module FROM gate_modules").fetchall(),
                                     [("test_beta.py",)])
            finally:
                if writer.poll() is None:
                    writer.terminate()
                    _ = writer.communicate(timeout=TEST_HANG_GUARD_SECS)

    def test_report_waits_for_an_exclusive_lock_taken_after_index_selection(self) -> None:
        _ = write_config_fixture(self.config / "buildlog.conf", "index_read_wait_seconds=0.01")
        self.write_run([module_run("test_alpha.py", 8.0)])
        _ = show.index.update()
        select_index = show.index.complete_gate_index_in
        selected = Event()
        locked = Event()
        reader_checked = Event()

        def hold_lock_after_selection() -> None:
            self.assertTrue(selected.wait(TEST_HANG_GUARD_SECS))
            with closing(sqlite3.connect(index_path_in(self.log))) as writer:
                writer.execute("PRAGMA locking_mode = EXCLUSIVE").close()
                writer.execute("BEGIN EXCLUSIVE").close()
                locked.set()
                self.assertTrue(reader_checked.wait(TEST_HANG_GUARD_SECS))
                # Hold the lock longer than the selection timeout.
                time.sleep(0.2)
                writer.execute("COMMIT").close()

        def select_before_writer(root: Path) -> Path | show.index.NoCompleteGateIndex:
            path = select_index(root)
            selected.set()
            self.assertTrue(locked.wait(TEST_HANG_GUARD_SECS))
            try:
                with closing(sqlite3.connect(show.index.read_only_uri(self.log), uri=True,
                        timeout=conf.read("buildlog").number("index_read_wait_seconds"))) as reader:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                        reader.execute("SELECT COUNT(*) FROM gate_modules").close()
            finally:
                reader_checked.set()
            return path

        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(hold_lock_after_selection)
            try:
                with mock.patch.object(show.index, "complete_gate_index_in", select_before_writer):
                    status, output, errors = report_without_update("top")
            finally:
                selected.set()
                reader_checked.set()
                writer.result(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(status, 0, errors)
        self.assertIn("tools/test_alpha.py", output.split("unmeasured:")[0])

    def test_report_builds_before_reading_when_gate_sql_changes(self) -> None:
        self.write_run([module_run("test_alpha.py", 8.0)])
        _ = show.index.update()
        self.write_run([module_run("test_beta.py", 9.0)], epoch=EPOCH + 60)
        with self.report_process("gate_runs") as (process, event):
            output = self.report_pipe(cast(BinaryIO, process.stdout))
            self.assertIn("tools/test_beta.py", output.split("unmeasured:")[0])
            event.sendall(b"F")

    def test_report_keeps_its_rows_and_timestamp_from_the_same_update(self) -> None:
        self.write_run([module_run("test_alpha.py", 8.0)])
        with mock.patch.object(time, "time", return_value=EPOCH):
            _ = show.index.update()
        self.write_run([module_run("test_alpha.py", 9.0)], epoch=EPOCH + 60)
        report_module = show.module
        committing = Event()
        open_writer = show.index.open_for_update

        def writer_with_commit_signal(path: Path) -> sqlite3.Connection:
            writer = open_writer(path)
            def trace(statement: str) -> None:
                if statement == "COMMIT":
                    committing.set()
            writer.set_trace_callback(trace)
            return writer

        def publish_after_rows(connection: sqlite3.Connection, host: str, subject: str, runs: int) -> None:
            report_module(connection, host, subject, runs)
            _ = pool.submit(show.index.update)
            self.assertTrue(committing.wait(TEST_HANG_GUARD_SECS))

        with ThreadPoolExecutor(max_workers=1) as pool, \
                mock.patch.object(time, "time", return_value=EPOCH + 60), \
                mock.patch.object(show.index, "open_for_update", writer_with_commit_signal), \
                mock.patch.object(show, "module", publish_after_rows):
            status, output, errors = report_without_update("module", "tools/test_alpha.py")
        self.assertEqual(status, 0, errors)
        self.assertIn("11-03 09:30", output)
        self.assertNotIn("11-03 09:31", output)
        self.assertEqual(errors, "rows as of 09:30 EST\n")
        with closing(show.index.read_only()) as reader:
            self.assertEqual(reader.execute("SELECT count(*) FROM gate_runs").fetchone(), (2,))
            self.assertEqual(reader.execute("SELECT value FROM meta WHERE key='updated_at'").fetchone(),
                             (str(EPOCH + 60),))

    def test_report_replaces_an_invalid_current_completion_time(self) -> None:
        self.write_run([module_run("test_alpha.py", 8.0)])
        _ = show.index.update()
        with closing(sqlite3.connect(index_path_in(self.log))) as writer, writer:
            writer.execute("UPDATE meta SET value='invalid' WHERE key='updated_at'").close()
        with mock.patch.object(time, "time", return_value=EPOCH):
            status, output, errors = report_without_update("module", "tools/test_alpha.py")
        self.assertEqual(status, 0, errors)
        self.assertIn("11-03 09:30", output)
        self.assertEqual(errors, "rows as of 09:30 EST\n")

    def test_freshness_line_dates_updates_from_another_local_day(self) -> None:
        self.write_run([module_run("test_alpha.py", 8.0)])
        _ = show.index.update()
        for completed, expected in ((EPOCH, "09:30 EST"), (EPOCH - 86400, "11-02 09:30 EST")):
            with self.subTest(completed=completed):
                with closing(sqlite3.connect(index_path_in(self.log))) as writer, writer:
                    writer.execute("UPDATE meta SET value=? WHERE key='updated_at'", (str(completed),)).close()
                status, output, errors = report_without_update("module", "tools/test_alpha.py")
                self.assertEqual(status, 0, errors)
                self.assertIn("11-03 09:30", output)
                self.assertEqual(errors, f"rows as of {expected}\n")

    def line(self, output: str, subject: str) -> str:
        lines = [line for line in output.splitlines() if subject in line]
        self.assertEqual(len(lines), 1, output)
        return lines[0]

    def cell(self, output: str, row: str, header: str) -> str:
        for line in output.splitlines():
            headings = list(re.finditer(r"\S.*?(?= {2,}|$)", line))
            names = [match.group() for match in headings]
            if header in names:
                break
        else:
            self.fail(f"The report has no {header} column: {output}")
        index = names.index(header)
        # Use both lines because a number can be wider than its header.
        width = max(len(line), len(row))
        layout = "".join(label if label != " " else value
                         for label, value in zip(line.ljust(width), row.ljust(width), strict=True))
        cells = list(re.finditer(r"\S.*?(?= {2,}|$)", layout))
        self.assertEqual(len(cells), len(names), output)
        return row[cells[index].start():cells[index].end()].strip()

    def test_every_gate_discovered_timing_module_loads_tests(self) -> None:
        repo = Path(__file__).resolve().parents[2]
        for suite, path in discover_test_modules(repo):
            if suite != "test_times":
                continue
            with self.subTest(module=path.name):
                loader = unittest.TestLoader()
                tests = loader.loadTestsFromName(f"scripts.test_times.{path.stem}")
                self.assertEqual(loader.errors, [])
                self.assertGreater(tests.countTestCases(), 0, str(path))

    def test_top_ranks_live_local_modules_by_the_first_completed_attempt_and_recent_median(self) -> None:
        for offset, wall in enumerate((100.0, 8.0, 4.0)):
            self.write_run([module_run("test_alpha.py", wall), type_job(wall + 10)], epoch=EPOCH + offset * 60)
        slow: TestTime = {"test": "Alpha.test_slow", "s": 1.25, "status": "pass"}
        types = type_job(3.0)
        beta_run = module_run("test_beta.py", 1.0)
        beta_run["cpu_s"] = 3.5
        self.write_run([
            module_run("test_alpha.py", 1000.0, restart="hold", status=-15),
            module_run("test_alpha.py", 2.0, attempt=2, tests=[slow]),
            module_run("test_alpha.py", 0.01, attempt=3),
            beta_run, module_run("test_removed.py", 999.0), types,
        ], epoch=EPOCH + 180)
        self.write_run([module_run("test_alpha.py", 9999.0), type_job(9999.0)],
                       host="other-host", epoch=EPOCH + 240)
        failed_type = type_job(900.0)
        failed_type["status"] = 1
        restarted_type = type_job(800.0)
        restarted_type["restart"] = "hold"
        for type_run, epoch, aborted, checkout in (
            (failed_type, EPOCH + 240, False, str(self.repo)),
            (restarted_type, EPOCH + 240, False, str(self.repo)),
            (type_job(700.0), EPOCH + 240, True, str(self.repo)),
            (type_job(600.0), EPOCH + 300 - 7 * 86400 - 1, False, str(self.repo)),
            (type_job(500.0), EPOCH + 240, False, str(self.root / "other")),
        ):
            self.write_run([type_run], epoch=epoch, aborted=aborted, checkout=checkout)

        output = self.report("top", "--repo", str(self.repo))
        beta = self.line(output, "tools/test_beta.py")
        alpha = self.line(output, "tools/test_alpha.py")
        type_line = self.line(output, "types/basedpyright")
        self.assertLess(output.index(beta), output.index(alpha))
        self.assertLess(output.index(alpha), output.index(type_line))
        self.assertEqual(type_line, "types/basedpyright runs nightly, so it is not ranked: last run 1.500 CPU s, 3.000 s")
        self.assertNotRegex(output, r"(?m)^\s*\d+\s+types/basedpyright\b")
        self.assertNotIn("test_removed.py", output)
        self.assertNotIn("9999", output)
        self.assertIn("Alpha.test_slow", alpha)
        numbers = [float(match.group()) for match in re.finditer(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.])", alpha)]
        self.assertEqual(numbers, [2, 2, 4, 2, 13, 1.25, 3], alpha)
        self.assertRegex(self.line(output, "sum of median CPU"), r"2 modules; sum of median CPU 5\.5(?:0+)? s")
        self.assertLess(output.index("sum of median CPU"), output.index(type_line))
        self.assertLess(output.index(type_line), output.index("unmeasured:"))
        self.assertEqual(self.report(), output)
        limited = self.report("top", "--limit", "1", "--repo", str(self.repo))
        self.assertIn("tools/test_beta.py", limited)
        self.assertNotIn("tools/test_alpha.py", limited)
        self.assertIn(type_line, limited)
        _ = write_config_fixture(self.config / "test_times.conf", "slowest.claude_commands.runs=1")
        changed = self.report("top", "--repo", str(self.repo))
        self.assertLess(changed.index("tools/test_alpha.py"), changed.index("types/basedpyright"))

    def test_top_ranks_only_the_working_repository_on_the_current_host_within_the_age_limit(self) -> None:
        hana = self.repository("hana")
        other = self.repository("other")
        for offset, duration in enumerate((2.0, 8.0, 4.0)):
            self.write_nextest(hana, f"        PASS [ {duration:.3f}s] hana-bin tests::shared\n",
                               epoch=EPOCH + offset * 60)
        self.write_nextest(hana, "        PASS [ 6.000s] other-bin tests::shared\n")
        self.write_nextest(other, "        PASS [ 900.000s] hana-bin tests::shared\n"
                           + "        PASS [ 900.000s] other-bin tests::other_repository\n")
        self.write_nextest(hana, "        PASS [ 800.000s] hana-bin tests::shared\n"
                           + "        PASS [ 800.000s] hana-bin tests::other_host\n", host="other-host")
        self.write_nextest(hana, "        PASS [ 700.000s] hana-bin tests::shared\n"
                           + "        PASS [ 700.000s] hana-bin tests::old\n", epoch=EPOCH - 8 * 86400)
        folder = hana[0] / "crates" / "widget"
        folder.mkdir(parents=True)
        with chdir(folder):
            output = self.report("top")
        with chdir(other[0]):
            self.assertEqual(self.report("top", "--repo", str(hana[0])), output)
        first = self.line(output, "other-bin")
        second = self.line(output, "hana-bin")
        self.assertLess(output.index(first), output.index(second))
        self.assertEqual(self.cell(output, first, "median s"), "6.000")
        self.assertEqual(self.cell(output, second, "median s"), "4.000")
        self.assertEqual(self.cell(output, second, "runs kept"), "3")
        for excluded in ("other_repository", "other_host", "tests::old"):
            self.assertNotIn(excluded, output)
        self.assertIn(hana[1], output)
        self.assertIn(HOST, output)
        self.assertIn("1.000", output)

    def test_top_uses_the_same_relative_origin_from_the_root_and_a_subdirectory(self) -> None:
        hana = self.repository("hana")
        _ = subprocess.run(["git", "-C", str(hana[0]), "remote", "set-url", "origin", "../hana-origin.git"],
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        self.write_nextest(hana, "        PASS [ 2.000s] hana tests::relative_origin\n")
        nested = hana[0] / "crates" / "widget"
        nested.mkdir(parents=True)
        with chdir(hana[0]):
            expected = self.report("top")
        with chdir(nested):
            output = self.report("top")
        self.assertEqual(output, expected)
        self.assertEqual(self.cell(output, self.line(output, "tests::relative_origin"), "median s"), "2.000")

    def test_top_selects_mac_history_on_natedev_only_with_the_host_argument(self) -> None:
        hana = self.repository("hana")
        mac_host = "Nates-MacBook-Pro-2023"
        self.write_nextest(hana, "        PASS [ 2.000s] hana tests::linux\n", host="natedev")
        self.write_nextest(hana, "        PASS [ 4.000s] hana tests::mac\n", host=mac_host)
        with chdir(hana[0]), mock.patch.object(socket, "gethostname", return_value="natedev"):
            local = self.report("top")
            remote = self.report("top", "--host", mac_host)
        self.assertIn("tests::linux", local)
        self.assertNotIn("tests::mac", local)
        self.assertIn("host: natedev;", local)
        self.assertNotIn("tests::linux", remote)
        self.assertIn(f"host: {mac_host};", remote)
        self.assertEqual(self.cell(remote, self.line(remote, "tests::mac"), "median s"), "4.000")

    def test_nextest_heading_reads_the_recording_threshold_at_each_report(self) -> None:
        hana = self.repository("hana")
        self.write_nextest(hana, "        PASS [ 2.000s] hana tests::recorded\n")
        with chdir(hana[0]):
            before = self.report("top")
            _ = write_config_fixture(self.config / "test_times.conf", "nextest_slow_test_s=3.0")
            after = self.report("top")
        self.assertIn("recorded threshold: > 1.000 s", before)
        self.assertIn("recorded threshold: > 3.000 s", after)
        self.assertEqual(self.cell(after, self.line(after, "tests::recorded"), "median s"), "2.000")

    def test_top_keeps_the_module_view_from_the_claude_working_directory(self) -> None:
        self.write_run([module_run("test_alpha.py", 8.0)])
        self.write_nextest((self.repo, self.tool_identity), "        PASS [ 40.000s] claude-bin tests::nextest\n")
        expected = self.report("top", "--repo", str(self.repo))
        with chdir(self.repo / "scripts" / "tools"):
            output = self.report("top")
        self.assertEqual(output, expected)
        self.assertEqual(self.cell(output, self.line(output, "tools/test_alpha.py"), "median s"), "8.000")
        self.assertNotIn("claude-bin", output)

    def test_top_ranks_a_mac_mirror_test_under_the_repository_of_its_natedev_call(self) -> None:
        hana, identity = self.repository("hana")
        mirror = self.root / "mirror"
        mirror.mkdir()
        mac_host = "Nates-MacBook-Pro-2023"
        self.write_nextest((mirror, store.UNKNOWN_IDENTITY), "        PASS [ 2.000s] hana tests::mac_mirror\n",
                           host=mac_host, call_id="served-call", caller="verify-mac")
        for entry in (
            call("served-call", repo_path=str(hana)),
            step("repository-evidence", call_id="served-call", repo_path=str(hana),
                 repo_identity=identity),
        ):
            store.append_line(store.host_file("natedev", EPOCH), entry)
        with chdir(hana), mock.patch.object(socket, "gethostname", return_value=mac_host):
            output = self.report("top")
        row = self.line(output, "tests::mac_mirror")
        self.assertEqual(self.cell(output, row, "median s"), "2.000")
        self.assertEqual(self.cell(output, row, "runs kept"), "1")
        self.assertIn(identity, output)
        self.assertIn(mac_host, output)

    def test_top_uses_passed_durations_and_places_failure_only_tests_last_by_time(self) -> None:
        hana = self.repository("hana")
        self.write_nextest(hana, "        PASS [ 2.000s] hana tests::mixed\n"
                           + "        PASS [ 1.250s] hana tests::fast\n")
        self.write_nextest(hana, "  TRY 2 PASS [ 4.000s] hana tests::mixed\n", epoch=EPOCH + 30)
        self.write_nextest(hana, "        FAIL [ 90.000s] hana tests::mixed\n", epoch=EPOCH + 60)
        self.write_nextest(hana, "     TIMEOUT [ 80.000s] hana tests::mixed\n"
                           + "     TIMEOUT [ 70.000s] hana tests::timeout_only\n", epoch=EPOCH + 120)
        self.write_nextest(hana, "        FAIL [ 60.000s] hana tests::failure_only\n", epoch=EPOCH + 180)
        with chdir(hana[0]):
            output = self.report("top")
        ordered = [self.line(output, name)
                   for name in ("tests::mixed", "tests::fast", "tests::timeout_only", "tests::failure_only")]
        positions = [output.index(line) for line in ordered]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(self.cell(output, ordered[0], "median s"), "3.000")
        self.assertEqual(self.cell(output, ordered[0], "runs kept"), "4")
        self.assertEqual(self.cell(output, ordered[0], "failed / timed out"), "2")
        for line in ordered[2:]:
            self.assertEqual(self.cell(output, line, "median s"), "")
            self.assertEqual(self.cell(output, line, "runs kept"), "1")
            self.assertEqual(self.cell(output, line, "failed / timed out"), "1")
        self.assertEqual(self.cell(output, ordered[0], "last s"), "80.000")
        self.assertEqual(self.cell(output, ordered[2], "last s"), "70.000")
        self.assertEqual(self.cell(output, ordered[3], "last s"), "60.000")

    def test_top_excludes_failed_aborted_old_and_other_checkout_rows_before_the_run_limit(self) -> None:
        self.write_run([module_run("test_alpha.py", 4.0), module_run("test_beta.py", 6.0)])
        rejected = (
            (module_run("test_alpha.py", 900.0, status=1), EPOCH + 60, False, str(self.repo)),
            (module_run("test_alpha.py", 800.0), EPOCH + 120, True, str(self.repo)),
            (module_run("test_alpha.py", 700.0), EPOCH + 300 - 7 * 86400 - 1, False, str(self.repo)),
            (module_run("test_alpha.py", 600.0), EPOCH + 180, False, str(self.root / "other")),
        )
        for module, epoch, aborted, checkout in rejected:
            self.write_run([module], epoch=epoch, aborted=aborted, checkout=checkout)
        output = self.report("top", "--repo", str(self.repo))
        alpha = self.line(output, "tools/test_alpha.py")
        beta = self.line(output, "tools/test_beta.py")
        self.assertLess(output.index(beta), output.index(alpha), output)
        for header, expected in (("median s", "4.000"), ("last s", "4.000"),
                                 ("median CPU s", "2.000"), ("runs counted", "1")):
            self.assertEqual(self.cell(output, alpha, header), expected, output)

    def test_top_aws_host_ranks_every_aws_gate_host_from_the_aws_checkout(self) -> None:
        gate = self.root / "gate-trial"
        _ = write_config_fixture(self.config / "test_times.conf", f"slowest.claude_commands.aws_checkout={gate}")
        self.write_run([module_run("test_alpha.py", 4.0)], host="ip-10-0-0-1.us-east-2.compute.internal",
                       checkout=str(gate))
        self.write_run([module_run("test_alpha.py", 8.0)], host="ip-10-0-0-2.us-east-2.compute.internal",
                       epoch=EPOCH + 60, checkout=str(gate))
        self.write_run([module_run("test_alpha.py", 900.0)], host="ip-10-0-0-3.us-east-2.compute.internal",
                       epoch=EPOCH + 120)
        # A gate host runs this test, so the run off the AWS hosts names its host.
        self.write_run([module_run("test_alpha.py", 700.0)], host="natedev", epoch=EPOCH + 180, checkout=str(gate))
        with mock.patch("scripts.production.staff.snapshot", side_effect=AssertionError("AWS history uses its configured checkout")):
            output = self.report("top", "--host", "aws", "--repo", str(self.repo))
        alpha = self.line(output, "tools/test_alpha.py")
        self.assertEqual(self.cell(output, alpha, "median s"), "6.000", output)
        self.assertEqual(self.cell(output, alpha, "runs counted"), "2", output)
        self.assertIn("no modules recorded yet", self.report("top", "--repo", str(self.repo)))

    def test_top_uses_merge_base_time_then_start_before_the_run_limit(self) -> None:
        old, shared, main, newer, older, missing = (digit * 40 for digit in "123456")
        graph = (
            f"900 {older} {old}\n"
            + f"600 {newer} {shared}\n"
            + f"400 {main} {old} {shared}\n"
            + f"300 {shared} {old}\n"
            + f"100 {old}\n"
        )

        def git(_repo: Path, *arguments: str, input_text: str | None = None,
                missing_ok: bool = False) -> str:
            match arguments:
                case ("rev-parse", "--verify", "--quiet", "refs/remotes/origin/main^{commit}"):
                    self.assertTrue(missing_ok)
                    return main + "\n"
                case ("cat-file", "--batch-check"):
                    return "".join(f"{sha} missing\n" if sha == missing else f"{sha} commit 123\n"
                                   for sha in (input_text or "").splitlines())
                case ("rev-list", "--topo-order", "--timestamp", "--parents", "--stdin"):
                    self.assertEqual(set((input_text or "").splitlines()), {main, newer, shared, older})
                    return graph
                case _:
                    self.fail(f"unexpected Git command {arguments}")

        _ = write_config_fixture(self.config / "test_times.conf", "slowest.claude_commands.runs=2")
        self.write_run([module_run("test_alpha.py", 40.0)], sha=shared)
        self.write_run([module_run("test_alpha.py", 6.0)], epoch=EPOCH + 60, sha=newer)
        self.write_run([module_run("test_alpha.py", 8.0)], epoch=EPOCH + 120, sha=shared)
        self.write_run([module_run("test_alpha.py", 50.0), module_run("test_beta.py", 8.0)],
                       epoch=EPOCH + 180, sha=older)
        self.write_run([module_run("test_alpha.py", 100.0), module_run("test_beta.py", 100.0),
                        module_run("test_missing.py", 30.0)], epoch=EPOCH + 240, sha=missing)

        with mock.patch.object(show, "ranking_git", side_effect=git) as commands, \
                mock.patch.object(show, "top_cache_root", return_value=self.root / "cache"):
            output = self.report("top")
            for name, median, count in (("test_alpha.py", "7.000", "2"), ("test_beta.py", "54.000", "2"),
                                        ("test_missing.py", "30.000", "1")):
                row = self.line(output, f"tools/{name}")
                self.assertEqual(self.cell(output, row, "median s"), median)
                self.assertEqual(self.cell(output, row, "runs counted"), count)

            commands.reset_mock()
            self.assertEqual(self.report("top"), output)
            self.assertEqual([call.args[1] for call in commands.call_args_list], ["rev-parse", "cat-file"])

    def test_top_shows_the_latest_counted_run_code_date_in_the_user_zone(self) -> None:
        older, newer, missing = (digit * 40 for digit in "123")
        older_base = int(datetime(2026, 11, 2, 1, tzinfo=UTC).timestamp())
        newer_base = int(datetime(2026, 11, 3, 1, tzinfo=UTC).timestamp())
        self.write_run([module_run("test_alpha.py", 6.0), module_run("test_beta.py", 3.0)], sha=newer)
        self.write_run([module_run("test_alpha.py", 8.0)], epoch=EPOCH + 60, sha=older)
        self.write_run([module_run("test_beta.py", 4.0)], epoch=EPOCH + 120, sha=missing)

        with mock.patch.object(show, "run_code_ages", return_value={older: older_base, newer: newer_base}):
            output = self.report("top")

        self.assertTrue(output.splitlines()[0].endswith("runs counted  code date"))
        alpha = self.line(output, "tools/test_alpha.py")
        self.assertEqual(self.cell(output, alpha, "last s"), "8.000")
        self.assertEqual(self.cell(output, alpha, "code date"), "11-01")
        beta = self.line(output, "tools/test_beta.py")
        self.assertEqual(self.cell(output, beta, "runs counted"), "2")
        self.assertEqual(self.cell(output, beta, "code date"), "unknown")

    def test_top_code_age_cache_resolves_new_objects_and_tracks_main(self) -> None:
        old, landed = "a" * 40, "b" * 40
        main = old
        available = False

        def git(_repo: Path, *arguments: str, input_text: str | None = None,
                missing_ok: bool = False) -> str:
            match arguments:
                case ("rev-parse", *_):
                    self.assertTrue(missing_ok)
                    return main + "\n"
                case ("cat-file", "--batch-check"):
                    return "".join(f"{sha} missing\n" if sha == landed and not available
                                   else f"{sha} commit 123\n" for sha in (input_text or "").splitlines())
                case ("rev-list", *_):
                    if landed in (input_text or "").splitlines():
                        return f"200 {landed} {old}\n100 {old}\n"
                    return f"100 {old}\n"
                case _:
                    self.fail(f"unexpected Git command {arguments}")

        with mock.patch.object(show, "ranking_git", side_effect=git), \
                mock.patch.object(show, "top_cache_root", return_value=self.root / "cache"):
            revisions = {old, landed}
            self.assertEqual(show.run_code_ages(self.repo, revisions), {old: 100})
            available = True
            self.assertEqual(show.run_code_ages(self.repo, revisions), {old: 100, landed: 100})
            main = landed
            self.assertEqual(show.run_code_ages(self.repo, revisions), {old: 100, landed: 200})

    def test_top_code_age_cache_recomputes_when_the_shallow_boundary_changes(self) -> None:
        main, run_commit, boundary, deeper_boundary = (digit * 40 for digit in "1234")
        shallow = self.repo / ".git" / "shallow"
        _ = shallow.write_text(boundary + "\n", encoding="ascii")

        with mock.patch.object(show, "ranking_git", return_value=main + "\n"), \
                mock.patch.object(show, "resolve_run_commits", return_value={run_commit: run_commit}), \
                mock.patch.object(show, "merge_base_times", side_effect=[{run_commit: 200}, {run_commit: 100}]) as times, \
                mock.patch.object(show, "top_cache_root", return_value=self.root / "cache"):
            self.assertEqual(show.run_code_ages(self.repo, {run_commit}), {run_commit: 200})
            self.assertEqual(show.run_code_ages(self.repo, {run_commit}), {run_commit: 200})
            times.assert_called_once_with(self.repo, main, {run_commit})

            _ = shallow.write_text(deeper_boundary + "\n", encoding="ascii")
            self.assertEqual(show.run_code_ages(self.repo, {run_commit}), {run_commit: 100})
            self.assertEqual(times.call_count, 2)

    def test_top_retries_an_unknown_merge_base_after_git_gains_history(self) -> None:
        main, run_commit, base = (digit * 40 for digit in "123")
        base_time = int(EPOCH)
        history_available = False
        cache = self.root / "cache"
        self.write_run([module_run("test_alpha.py", 8.0)], sha=run_commit)
        self.write_run([module_run("test_beta.py", 5.0)], sha=main)

        def git(_repo: Path, *arguments: str, input_text: str | None = None,
                missing_ok: bool = False) -> str:
            match arguments:
                case ("rev-parse", *_):
                    self.assertTrue(missing_ok)
                    return main + "\n"
                case ("cat-file", "--batch-check"):
                    return "".join(f"{sha} commit 123\n" for sha in (input_text or "").splitlines())
                case ("rev-list", *_):
                    self.assertEqual(set((input_text or "").splitlines()), {main, run_commit})
                    if history_available:
                        return (f"{base_time + 60} {main} {base}\n"
                                + f"{base_time + 30} {run_commit} {base}\n{base_time} {base}\n")
                    return f"{base_time + 60} {main}\n{base_time + 30} {run_commit}\n"
                case _:
                    self.fail(f"unexpected Git command {arguments}")

        with mock.patch.object(show, "ranking_git", side_effect=git), \
                mock.patch.object(show, "top_cache_root", return_value=cache):
            before = self.report("top")
            self.assertEqual(self.cell(before, self.line(before, "tools/test_alpha.py"), "code date"), "unknown")
            saved = cache / "gate-top-code-age.json"
            self.assertEqual(json.loads(saved.read_text()), {"main": main, "shallow": "", "times": {main: base_time + 60}})

            # An older version could save a null time for the run commit.
            _ = saved.write_text(json.dumps({"main": main, "shallow": "", "times": {main: base_time + 60, run_commit: None}}))
            history_available = True
            after = self.report("top")
            self.assertEqual(self.cell(after, self.line(after, "tools/test_alpha.py"), "code date"), "11-03")
            self.assertEqual(json.loads(saved.read_text()),
                             {"main": main, "shallow": "", "times": {main: base_time + 60, run_commit: base_time}})

    def test_top_reads_history_when_the_staff_checkout_is_a_symlink(self) -> None:
        self.write_run([module_run("test_alpha.py", 8.0)], checkout=str(self.repo.resolve()))
        alias = self.repo.with_name("checkout-alias")
        alias.symlink_to(self.repo, target_is_directory=True)
        self.record_showrunner("builds", alias)
        output = self.report("top", "--repo", str(self.repo))
        alpha = self.line(output, "tools/test_alpha.py")
        self.assertEqual(self.cell(output, alpha, "median s"), "8.000")
        self.assertEqual(self.cell(output, alpha, "runs counted"), "1")

    def remote_showrunner(self, checkout: Path, *, error: str = "", stdout_prefix: str = "") -> tuple[str, Path]:
        _ = write_config_fixture(self.config / "machines.conf")
        machine = remote.other_machine()
        document = checkout.parent / "staff alias" / "docs" / "plans" / "builds-production.md"
        row, = staff.snapshot().find(kind="showrunner")
        _ = staff.set_doc(row.id, staff.LiveDoc(machine, document))
        self.assertFalse(document.parent.exists())
        command = shlex.join(["git", "--no-optional-locks", "-C", str(document.parent),
                              "rev-parse", "--show-toplevel"])
        expected = ["-o", "BatchMode=yes", machine, command]
        output = f"{stdout_prefix}{checkout}\n" if not error else ""
        ssh = self.root / "ssh"
        _ = ssh.write_text("\n".join((
            f"#!{sys.executable}",
            "import sys",
            f"if sys.argv[1:] != {expected!r}:",
            "    sys.exit(f'Unexpected SSH command {sys.argv[1:]!r}')",
            f"sys.stdout.write({output!r})",
            f"sys.stderr.write({error!r})",
            f"sys.exit({255 if error else 0})",
            "",
        )), encoding="utf-8")
        ssh.chmod(0o700)
        _ = cast(object, self.enterContext(mock.patch.dict(
            os.environ, {"PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}"})))
        return machine, document

    def test_top_skips_parent_history_when_the_remote_checkout_has_no_runs(self) -> None:
        checkout = self.root / "remote" / "builds"
        machine, _ = self.remote_showrunner(checkout)
        self.write_run([module_run("test_alpha.py", 99.0)], host=machine, checkout=str(checkout.parent))

        output = self.report("top", "--host", machine, "--repo", str(self.repo))

        self.assertIn("no modules recorded yet", output)

    def test_top_matches_the_exact_checkout_reported_by_remote_git(self) -> None:
        checkout = self.root / "remote" / "canonical builds"
        machine, document = self.remote_showrunner(checkout)
        self.write_run([module_run("test_alpha.py", 8.0)], host=machine, checkout=str(checkout))
        self.write_run([module_run("test_alpha.py", 99.0)], host=machine, checkout=str(checkout.parent))
        self.write_run([module_run("test_alpha.py", 100.0)], host=machine, checkout=str(document.parents[2]))
        self.write_run([module_run("test_alpha.py", 102.0)], host=machine, checkout=str(checkout / "nested"))
        self.write_run([module_run("test_alpha.py", 101.0)], checkout=str(checkout))

        output = self.report("top", "--host", machine, "--repo", str(self.repo))

        alpha = self.line(output, "tools/test_alpha.py")
        self.assertEqual(self.cell(output, alpha, "median s"), "8.000")
        self.assertEqual(self.cell(output, alpha, "runs counted"), "1")

    def test_top_reports_the_machine_and_document_when_remote_git_fails(self) -> None:
        checkout = self.root / "remote" / "builds"
        machine, document = self.remote_showrunner(checkout, error="ssh: Could not connect\n")
        self.write_run([module_run("test_alpha.py", 8.0)], host=machine, checkout=str(checkout))

        status, output, errors = run("top", "--host", machine, "--repo", str(self.repo))

        self.assertEqual(status, 1)
        self.assertEqual(output, "")
        self.assertEqual(errors, f"module ranks unavailable: {machine} {document}: "
                                 + "cannot read the Git checkout: ssh: Could not connect\n")

    def test_top_rejects_a_line_before_the_remote_checkout(self) -> None:
        checkout = self.root / "remote" / "builds"
        machine, document = self.remote_showrunner(checkout, stdout_prefix="/home/fixture\n")
        self.write_run([module_run("test_alpha.py", 8.0)], host=machine, checkout=str(checkout))

        status, output, errors = run("top", "--host", machine, "--repo", str(self.repo))

        self.assertEqual(status, 1)
        self.assertEqual(output, "")
        self.assertEqual(errors, f"module ranks unavailable: {machine} {document}: "
                                 + "Git did not report exactly one absolute checkout path\n")

    def test_top_reads_the_named_showrunner_and_age_limit_at_each_report(self) -> None:
        other, _ = self.repository("other")
        self.record_showrunner("alternate", other)
        self.write_run([module_run("test_alpha.py", 8.0)], epoch=EPOCH - 2 * 86400)
        self.write_run([module_run("test_beta.py", 9.0)], checkout=str(other))
        output = self.report("top", "--repo", str(self.repo))
        self.assertEqual(self.cell(output, self.line(output, "tools/test_alpha.py"), "median s"), "8.000")
        _ = write_config_fixture(self.config / "test_times.conf", "slowest.nextest.max_age_days=1")
        output = self.report("top", "--repo", str(self.repo))
        self.assertIn("no modules recorded yet", output)
        _ = write_config_fixture(self.config / "test_times.conf", "slowest.claude_commands.showrunner=alternate")
        output = self.report("top", "--repo", str(self.repo))
        self.assertEqual(self.cell(output, self.line(output, "tools/test_beta.py"), "median s"), "9.000")

    def test_top_reads_the_showrunner_by_its_staff_id(self) -> None:
        other, _ = self.repository("other")
        self.record_showrunner("alternate", other)
        identity = next(row.id for row in staff.snapshot().rows if row.name == "alternate")
        self.write_run([module_run("test_alpha.py", 8.0)])
        self.write_run([module_run("test_beta.py", 9.0)], checkout=str(other))
        _ = write_config_fixture(self.config / "test_times.conf", f"slowest.claude_commands.showrunner={identity}")
        output = self.report("top", "--repo", str(self.repo))
        self.assertEqual(self.cell(output, self.line(output, "tools/test_beta.py"), "median s"), "9.000")

    def test_top_reports_a_missing_staff_showrunner(self) -> None:
        self.write_run([module_run("test_alpha.py", 8.0)])
        _ = write_config_fixture(self.config / "test_times.conf", "slowest.claude_commands.showrunner=unlisted")
        status, output, errors = run("top")
        self.assertEqual(status, 1)
        self.assertEqual(output, "")
        self.assertEqual(errors, "module ranks unavailable: showrunner 'unlisted' is missing from the staff record\n")

    def test_top_names_unmeasured_live_modules_without_counting_the_display_limit(self) -> None:
        nested = self.repo / "scripts" / "tools" / "nested" / "test_deep.py"
        nested.parent.mkdir()
        _ = nested.write_text("# A live fixture module.\n", encoding="utf-8")
        self.write_run([module_run("test_alpha.py", 4.0), module_run("test_beta.py", 6.0),
                        module_run("nested/test_deep.py", 10.0, status=1)])
        output = self.report("top", "--limit", "1", "--repo", str(self.repo))
        self.assertNotIn("types/basedpyright", output)
        self.assertEqual(self.line(output, "unmeasured:"),
                         "unmeasured: 2 live modules: tools/nested/test_deep.py, tools/test_missing.py")
        self.write_run([module_run("nested/test_deep.py", 3.0), module_run("test_missing.py", 2.0), type_job(100.0)])
        measured = self.report("top", "--limit", "1", "--repo", str(self.repo))
        self.assertNotIn("unmeasured:", measured)
        self.assertEqual(self.line(measured, "types/basedpyright"),
                         "types/basedpyright runs nightly, so it is not ranked: last run 50.000 CPU s, 100.000 s")
        self.assertRegex(self.line(measured, "tools/test_beta.py"), r"^ {3}1\s+tools/test_beta\.py\b")
        self.assertRegex(self.line(measured, "sum of median CPU"), r"1 modules; sum of median CPU 3(?:\.0+)? s")

    def test_missing_times_and_type_jobs_do_not_show_test_measurements(self) -> None:
        types = type_job(37.0)
        missing = module_run("test_missing.py", 19.0, missing="runner ended early")
        self.write_run([missing, types])
        output = self.report("top", "--repo", str(self.repo))
        missing_line = self.line(output, "tools/test_missing.py")
        self.assertEqual(missing_line.count("times missing"), 2, missing_line)
        type_line = self.line(output, "types/basedpyright")
        self.assertNotIn("times missing", type_line)
        self.assertEqual(type_line,
                         "types/basedpyright runs nightly, so it is not ranked: last run 18.500 CPU s, 37.000 s")
        output = self.report("module", "tools/test_missing.py")
        self.assertIn("times missing: runner ended early", output)
        type_history = self.report("module", "types/basedpyright")
        self.assertNotIn("times missing", type_history)
        row = self.line(type_history, "11-03 09:30")
        for header in ("tests run", "tests s", "import and fixture s", "slowest kept tests"):
            self.assertEqual(self.cell(type_history, row, header), "", type_history)

    def test_histories_show_local_time_latest_attempts_and_aborted_runs(self) -> None:
        tests: list[TestTime] = [{"test": f"Case.test_{name}", "s": duration, "status": "pass"}
                                for name, duration in (("fast", 0.25), ("slow", 3.0), ("middle", 2.0), ("last", 1.0))]
        self.write_run([module_run("test_alpha.py", 8.0, tests=tests)])
        self.write_run([], epoch=EPOCH + 60, aborted=True, status=1)
        self.write_run([module_run("test_alpha.py", 99.0, restart="hold", status=-15),
                        module_run("test_alpha.py", 12.0, attempt=2, tests=tests)],
                       epoch=EPOCH + 120, aborted=True, status=1)
        self.write_run([module_run("test_alpha.py", 777.0)], host="other-host", epoch=EPOCH + 180)
        suites = self.report("suites", "--days", "100000")
        self.assertLess(suites.index("11-03 09:32"), suites.index("11-03 09:31"))
        self.assertLess(suites.index("11-03 09:31"), suites.index("11-03 09:30"))
        self.assertEqual(suites.count("aborted"), 2, suites)
        self.assertIn("PASS", suites)
        self.assertEqual(suites.count("RED"), 2, suites)
        self.assertIn(HOST, suites)
        self.assertNotIn("other-host", suites)
        self.assertIn("tools/test_alpha.py", suites)
        latest_run = self.line(suites, "11-03 09:32")
        self.assertEqual(self.cell(suites, latest_run, "selection"), "full")
        self.assertEqual(self.cell(suites, latest_run, "modules run"), "1")
        self.assertEqual(self.cell(suites, latest_run, "tests run"), "26")
        self.assertEqual(self.cell(suites, self.line(suites, "11-03 09:31"), "tests run"), "0")
        self.assertEqual(float(self.cell(suites, latest_run, "wall s")), 30.0)
        suite = self.report("suite", "tools", "--days", "100000", update_index=False)
        self.assertIn("aborted", self.line(suite, "11-03 09:32"))
        self.assertNotIn("11-03 09:31", suite)
        self.assertNotIn("11-03 09:33", suite)
        latest_suite = self.line(suite, "11-03 09:32")
        self.assertEqual(float(self.cell(suite, latest_suite, "wall s")), 111.0)
        module = self.report("module", "tools/test_alpha.py", "--runs", "2", update_index=False)
        self.assertEqual(module.count("aborted"), 2, module)
        self.assertIn("hold", module)
        self.assertNotIn("11-03 09:30", module)
        self.assertNotIn("Case.test_fast", module)
        for name in ("Case.test_slow", "Case.test_middle", "Case.test_last"):
            self.assertIn(name, module)
        latest_module = module.splitlines()[1]
        for header, value in (("attempt", 2), ("wall s", 12), ("CPU s", 6), ("peak MiB", 12),
                              ("tests run", 13), ("tests s", 3), ("import and fixture s", 9)):
            self.assertEqual(float(self.cell(module, latest_module, header)), value, module)
        self.assertLess(latest_module.index("Case.test_slow"), latest_module.index("Case.test_middle"))
        self.assertLess(latest_module.index("Case.test_middle"), latest_module.index("Case.test_last"))
        top = self.report("top", "--repo", str(self.repo), update_index=False)
        self.assertEqual(self.cell(top, self.line(top, "tools/test_alpha.py"), "median s"), "8.000")
        history = self.report("test", "test_slow", "--runs", "2", update_index=False)
        self.assertIn("aborted", history)
        self.assertNotIn("other-host", history)
        latest_test = history.splitlines()[1]
        self.assertEqual(float(self.cell(history, latest_test, "duration s")), 3.0)
        self.assertEqual(self.cell(history, latest_test, "status"), "pass")
        self.assertEqual(self.cell(history, latest_test, "run"), "aborted")

    def test_test_history_separates_kept_missing_and_absent_rows_without_invented_durations(self) -> None:
        kept: TestTime = {"test": "Example.test_target", "s": 0.75, "status": "pass"}
        self.write_run([module_run("test_alpha.py", 8.0, tests=[kept])])
        _ = write_config_fixture(self.config / "test_times.conf", "slow_test_s=1.0")
        self.write_run([module_run("test_alpha.py", 7.0)], epoch=EPOCH + 60)
        removed = module_run("test_alpha.py", 6.0)
        removed["tests_run"] = 12
        self.write_run([removed], epoch=EPOCH + 120)
        missing = module_run("test_alpha.py", 5.0, missing="no output")
        self.write_run([missing], epoch=EPOCH + 180)
        self.write_run([module_run("test_alpha.py", 999.0, tests=[kept])],
                       host="other-host", epoch=EPOCH + 240)
        _ = write_config_fixture(self.config / "test_times.conf", "slow_test_s=2.0")
        output = self.report("test", "target")
        self.assertIn("0.75", self.line(output, "11-03 09:30"))
        for when in ("11-03 09:31", "11-03 09:32"):
            line = self.line(output, when)
            self.assertIn("not kept", line)
            self.assertEqual(self.cell(output, line, "duration s"), "")
            self.assertIn("not kept (faster than 1.000 s or did not run)", self.cell(output, line, "status"))
        line = self.line(output, "11-03 09:33")
        self.assertIn("times missing", line)
        self.assertNotRegex(line, r"\b\d+\.\d+\b")
        self.assertNotIn("11-03 09:34", output)
        self.assertNotIn("11-03 09:30", self.report("test", "target", "--runs", "2"))

    def test_substring_history_limits_gate_runs_without_cutting_matching_tests(self) -> None:
        tests: list[TestTime] = [
            {"test": "Case.test_target_one", "s": 1.0, "status": "pass"},
            {"test": "Case.test_target_two", "s": 2.0, "status": "fail"},
        ]
        for offset in range(3):
            self.write_run([module_run("test_alpha.py", 8.0, tests=tests)], epoch=EPOCH + offset * 60)
        output = self.report("test", "target", "--runs", "2")
        self.assertNotIn("11-03 09:30", output)
        for when in ("11-03 09:32", "11-03 09:31"):
            matches = [line for line in output.splitlines() if when in line]
            self.assertEqual(len(matches), 2, output)
            for test in tests:
                self.assertEqual(sum(test["test"] in line for line in matches), 1, output)
        self.assertLess(output.index("11-03 09:32"), output.index("11-03 09:31"))

    def git(self, *arguments: str) -> str:
        identity = {"GIT_AUTHOR_NAME": "fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                    "GIT_COMMITTER_NAME": "fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"}
        return subprocess.run(["git", "-C", str(self.repo), *arguments], env={**os.environ, **identity},
                              capture_output=True, text=True, check=True, timeout=TEST_HANG_GUARD_SECS).stdout.strip()

    def commit(self, message: str) -> str:
        _ = self.git("commit", "--quiet", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def test_reds_count_only_commits_on_the_main_line_as_main(self) -> None:
        base = self.commit("base")
        _ = self.git("switch", "--quiet", "-c", "candidate")
        candidate = self.commit("candidate tip")
        _ = self.git("switch", "--quiet", "main")
        main_line = self.commit("main line")
        _ = self.git("merge", "--quiet", "--no-ff", "-m", "merge candidate", "candidate")
        _ = self.git("switch", "--quiet", "-c", "forward")
        forward = self.commit("fast-forward tip")
        _ = self.git("switch", "--quiet", "main")
        _ = self.git("merge", "--quiet", "--ff-only", "forward")
        _ = self.git("update-ref", "refs/remotes/origin/main", "main")
        red: TestTime = {"test": "Case.test_target", "s": 0.5, "status": "fail"}
        self.write_run([module_run("test_alpha.py", 8.0)], sha=base)
        self.write_run([module_run("test_alpha.py", 8.0, status=1, tests=[red])], epoch=EPOCH + 60, sha=main_line)
        self.write_run([module_run("test_alpha.py", 8.0, status=1, tests=[red])], epoch=EPOCH + 120,
                       sha=candidate, host="ip-fixture.compute.internal")
        self.write_run([module_run("test_alpha.py", 8.0, status=1, tests=[red])], epoch=EPOCH + 180, sha=forward)
        status, output, errors = run("reds", "target")
        self.assertEqual(status, 0, output + errors)
        self.assertIn(f"origin/main {forward[:10]}", errors)
        for sha, role in ((main_line, "main"), (candidate, "candidate"), (forward, "main")):
            self.assertEqual(self.cell(output, self.line(output, sha[:10]), "role"), role, output)
        self.assertEqual(self.cell(output, self.line(output, candidate[:10]), "place"), "aws", output)
        self.assertNotIn("compute.internal", output)
        self.assertIn("tools/test_alpha.py: red in 2 of 3 main runs; red in 1 candidate runs.", output)

    def test_legacy_histories_leave_counts_blank_and_name_the_unknown_threshold(self) -> None:
        kept: TestTime = {"test": "Example.test_target", "s": 0.75, "status": "pass"}
        self.write_run([module_run("test_alpha.py", 8.0, tests=[kept])])
        self.write_run([module_run("test_alpha.py", 7.0)], epoch=EPOCH + 60)
        path = next(self.log.glob("*/*.jsonl"))
        entries = list(store.locked_rows(path))
        for entry in entries:
            remove_run_measurements(entry)
        _ = path.write_bytes(b"".join(encode(entry) for entry in entries))
        _ = write_config_fixture(self.config / "test_times.conf", "slow_test_s=9.0")
        suites = self.report("suites", "--days", "100000")
        for when in ("11-03 09:30", "11-03 09:31"):
            self.assertEqual(self.cell(suites, self.line(suites, when), "tests run"), "")
        output = self.report("test", "target")
        absent = self.line(output, "11-03 09:31")
        self.assertEqual(self.cell(output, absent, "duration s"), "")
        self.assertIn("not kept", self.cell(output, absent, "status"))
        self.assertIn("unknown", self.cell(output, absent, "status"))
        self.assertNotIn("9.000", absent)
        self.assertEqual(self.cell(output, self.line(output, "11-03 09:30"), "duration s"), "0.750")

    def test_day_limits_and_suite_filters_exclude_old_and_other_suite_rows(self) -> None:
        now = datetime.now(UTC).timestamp()
        self.write_run([module_run("test_alpha.py", 8.0)], epoch=now)
        self.write_run([module_run("test_beta.py", 9.0, suite="other")], epoch=now - 60)
        self.write_run([module_run("test_alpha.py", 123.0)], epoch=946684800.0)
        suites = self.report("suites", "--days", "1")
        self.assertIn("tools/test_alpha.py", suites)
        self.assertIn("other/test_beta.py", suites)
        self.assertNotIn("01-01", suites)
        suite = self.report("suite", "tools", "--days", "1")
        self.assertIn("8.000", suite)
        self.assertNotIn("other", suite)
        self.assertNotIn("123", suite)

    def test_empty_reports_return_success_with_the_subject(self) -> None:
        for arguments, expected in zip(REPORT_COMMANDS, (
            "no modules recorded yet\nunmeasured: 3 live modules: tools/test_alpha.py, tools/test_beta.py, tools/test_missing.py",
            "no gate runs recorded yet", "no gate runs recorded for suite tools",
            "no gate runs recorded for module tools/test_alpha.py", "no tests recorded matching target",
        ), strict=True):
            with self.subTest(arguments=arguments):
                status, output, errors = report_without_update(*arguments)
                self.assertEqual(status, 0, errors)
                self.assertEqual(output, expected + "\n")

    def test_reports_rebuild_a_dropped_gate_table_from_recorded_runs(self) -> None:
        self.write_run([module_run("test_alpha.py", 8.0)])
        before = self.report("module", "tools/test_alpha.py")
        with closing(sqlite3.connect(index_path_in(self.log))) as connection:
            _ = connection.execute("DROP TABLE gate_modules")
        status, output, errors = report_without_update("module", "tools/test_alpha.py")
        self.assertEqual(status, 0, errors)
        self.assertEqual(output, before)

    def test_reports_name_a_missing_gate_table_without_a_traceback(self) -> None:
        self.write_run([module_run("test_alpha.py", 8.0)])
        _ = self.report("suites")
        with closing(sqlite3.connect(index_path_in(self.log))) as connection:
            _ = connection.execute("DROP TABLE gate_modules")
        for arguments in REPORT_COMMANDS:
            with self.subTest(arguments=arguments), mock.patch.object(show.index, "update_in", return_value=0):
                status, output, errors = report_without_update(*arguments)
                self.assertEqual(status, 1)
                self.assertEqual(output, "")
                self.assertEqual(errors.splitlines(), [
                    "test times unavailable: no such table: gate_modules; run `buildlog reindex`",
                ])

    def test_report_query_errors_propagate_after_the_table_probe(self) -> None:
        self.write_run([module_run("test_alpha.py", 8.0)])
        open_index = show.open_report_index

        def remove_table_after_probe() -> sqlite3.Connection:
            connection = open_index()
            with closing(sqlite3.connect(index_path_in(self.log))) as writer:
                writer.execute("DROP TABLE gate_modules").close()
            return connection

        with mock.patch.object(show, "open_report_index", remove_table_after_probe), \
                self.assertRaisesRegex(sqlite3.OperationalError, "no such table: gate_modules"):
            _ = report_without_update("top", "--repo", str(self.repo))

    def test_trend_groups_passing_runs_by_place_selection_and_local_day(self) -> None:
        _ = write_config_fixture(self.config / "test_times.conf", "trend_days=2\n")
        # The first attempt is a hold restart. It still uses CPU.
        self.write_run([module_run("test_alpha.py", 120, restart="hold", status=-15),
                        module_run("test_alpha.py", 100, attempt=2)], host="natedev")
        for cpu in range(1, 20):
            self.write_run([module_run("test_alpha.py", cpu * 2)], host="natedev")
        for host, aborted, status, modules, epoch in (
                ("natedev", True, 0, [module_run("test_alpha.py", 9999)], EPOCH),
                ("natedev", False, 1, [module_run("test_alpha.py", 9999)], EPOCH),
                ("natedev", False, 0, [], EPOCH),
                ("natedev", False, 0, [module_run("test_alpha.py", 9999)], EPOCH - 3 * 86400),
                ("builder", False, 0, [module_run("test_alpha.py", 10)], EPOCH),
                ("natedev", False, 0, [module_run("test_alpha.py", 12)], EPOCH - 10 * 3600)):
            self.write_run(modules, host=host, aborted=aborted, status=status, epoch=epoch)
        self.write_run([module_run("test_alpha.py", 8), module_run("test_beta.py", 12)], host="natedev")
        affected = f"history-{self.next_id}"
        _ = show.index.update()
        with closing(sqlite3.connect(index_path_in(self.log))) as writer:
            writer.execute("UPDATE gate_runs SET selection='affected', wall_s=40 WHERE id=?", (affected,)).close()
            writer.execute("UPDATE gate_runs SET wall_s=100 WHERE id='history-1'").close()
            writer.commit()
        status, output, errors = report_without_update("trend")
        self.assertEqual(status, 0, errors)
        tables = trend_tables(output)
        self.assertEqual(list(tables), ["builder full suite runs", "natedev full suite runs", "natedev targeted tests"])
        self.assertEqual(tables["natedev full suite runs"][1:], [
            ["2026-11-02", "1", "6", "6", "30", "30", "—", "—", "—"],
            ["2026-11-03", "20", "15", "19", "34", "30", "—", "—", "—"],
        ])
        self.assertEqual(tables["builder full suite runs"][1:], [
            ["2026-11-03", "1", "5", "5", "30", "30", "—", "—", "—"]])
        self.assertEqual(tables["natedev targeted tests"], [
            ["day", "runs", "CPU mean", "CPU p95", "wall mean", "wall p95",
             "cost mean", "cost p95", "cost total", "median modules run"],
            ["2026-11-03", "1", "10", "10", "40", "40", "—", "—", "—", "2"]])
        self.assertEqual(tables["natedev full suite runs"][0], tables["builder full suite runs"][0])

    def test_trend_separates_type_checks_from_full_runs_at_the_same_place(self) -> None:
        self.write_run([module_run("test_alpha.py", 40), type_job(10)], host="builder")
        folder = type_job(8)
        folder["module"] = "lib"
        self.write_run([folder], host="builder")
        self.write_run([type_job(4)], host="builder")
        tables = trend_tables(self.report("trend", "--days", "1"))
        full = tables["builder full suite runs"]
        types = tables["builder type check alone runs"]
        self.assertEqual(full[0], types[0])
        self.assertEqual(full[1:], [["2026-11-03", "1", "25", "25", "30", "30", "—", "—", "—"]])
        self.assertEqual(types[1:], [["2026-11-03", "2", "3", "4", "30", "30", "—", "—", "—"]])

    def test_trend_joins_cloud_cost_to_the_attempt_and_uses_the_applied_rate(self) -> None:
        from scripts.build_targets import target_config

        state = target_config.ssh_target_state_directory("aws")
        reservations: list[ledger.GateReservation] = []
        for ordinal, host, selection, hours, rate, booked_allowance in (
                (1, "ip-10-1-1-1.compute.internal", "full", 1, "0.3",
                 ledger.GateAllowance(Decimal("0.01"), "AWS bill 2026-11-03")),
                (2, "ip-10-1-1-2", "full", 2, "0.5",
                 ledger.GateAllowance(Decimal(0), "AWS bill 2026-11-03")),
                (3, "ip-10-1-1-3.compute.internal", "affected", 1, "0.1", ledger.GateAllowanceUnpriced())):
            self.write_run([module_run("test_alpha.py", ordinal * 10)], host=host)
            _ = show.index.update()
            with closing(sqlite3.connect(index_path_in(self.log))) as writer:
                writer.execute("UPDATE gate_modules SET run_id=? WHERE run_id=?",
                               (f"gate-attempt-{ordinal}", f"history-{self.next_id}")).close()
                writer.execute("UPDATE gate_runs SET id=?, selection=? WHERE id=?",
                               (f"gate-attempt-{ordinal}", selection, f"history-{self.next_id}")).close()
                writer.commit()
            reservations.append(ledger.GateReservation(
                f"attempt-{ordinal}", int(EPOCH), int(EPOCH) + 10000, Decimal("9"), Decimal("0.02"),
                ledger.GateTerminated(int(EPOCH) + hours * 3600, f"i-{ordinal}"), "m7a.4xlarge",
                ledger.BoxRate(Decimal(rate), "applied price"), booked_allowance=booked_allowance))
        # A different reservation must not affect any run's cost.
        reservations.append(ledger.GateReservation("unrelated", int(EPOCH), int(EPOCH) + 10000,
            Decimal("100"), Decimal("100"), ledger.GateTerminated(int(EPOCH) + 3600, "i-other"),
            rate=ledger.BoxRate(Decimal("100"), "applied price")))
        state.mkdir(parents=True)
        write_trend_ledger(state, reservations)
        status, output, errors = report_without_update("trend")
        self.assertEqual(status, 0, errors)
        tables = trend_tables(output)
        self.assertEqual(list(tables), ["aws full suite runs", "aws targeted tests"])
        self.assertEqual(tables["aws full suite runs"][1:], [
            ["2026-11-03", "2", "8", "10", "30", "30", "$0.655", "$1.000", "$1.310"]])
        self.assertEqual(tables["aws targeted tests"][1:], [
            ["2026-11-03", "1", "15", "15", "30", "30", "$0.120", "$0.120", "$0.120", "1"]])

        for name, host, source in (
                ("custom", "aws-build", "applied price"),
                ("unpriced", "aws-unpriced", "not priced"),
                ("missing", "ip-10-1-1-4", "missing")):
            self.write_run([module_run("test_alpha.py", 8)], host=host)
            _ = show.index.update()
            with closing(sqlite3.connect(index_path_in(self.log))) as writer:
                writer.execute("UPDATE gate_modules SET run_id=? WHERE run_id=?",
                               (f"gate-{name}", f"history-{self.next_id}")).close()
                writer.execute("UPDATE gate_runs SET id=? WHERE id=?",
                               (f"gate-{name}", f"history-{self.next_id}")).close()
                writer.commit()
            if source != "missing":
                reservations.append(ledger.GateReservation(name, int(EPOCH), int(EPOCH) + 10000,
                    Decimal("9"), Decimal("0.02"), ledger.GateTerminated(int(EPOCH) + 3600, f"i-{name}"),
                    rate=ledger.BoxRate(Decimal("0.3") if source == "applied price" else Decimal(0), source)))
        write_trend_ledger(state, reservations)
        status, output, errors = report_without_update("trend")
        self.assertEqual(status, 0, errors)
        self.assertEqual(trend_tables(output)["aws full suite runs"][1:], [
            ["2026-11-03", "5", "5", "10", "30", "30", "$0.543", "$1.000", "$1.630"]])
        self.assertEqual(output.count("2 of 5 runs have no cost record."), 1)
        self.assertNotIn("aws-build full suite runs", output)
        self.assertNotIn("aws-unpriced full suite runs", output)

    def test_trend_sums_split_gate_cost_only_when_both_boxes_have_prices(self) -> None:
        from scripts.build_targets import target_config

        state = target_config.ssh_target_state_directory("aws")
        state.mkdir(parents=True)
        self.write_run([module_run("test_alpha.py", 10)], host="ip-10-1-1-1")
        _ = show.index.update()
        with closing(sqlite3.connect(index_path_in(self.log))) as writer:
            writer.execute("UPDATE gate_modules SET run_id='gate-split'").close()
            writer.execute("UPDATE gate_runs SET id='gate-split'").close()
            writer.commit()
        result = {"boxes": [{"attempt": "left"}, {"attempt": "right"}]}
        _ = record.keep_result(json.dumps(result).encode(), store.CLOUD_GATE_PLACE, EPOCH, "gate-split")
        start = int(EPOCH)
        first = ledger.GateReservation("split", start, start + 10000, Decimal(9), Decimal(0),
                                       ledger.GateAbsent(start))
        left = ledger.GateReservation("left", start, start + 10000, Decimal(9), Decimal("0.02"),
            ledger.GateTerminated(start + 3600, "i-left"), rate=ledger.BoxRate(Decimal("0.3"), "applied price"))
        for source, expected in (("applied price", "$1.350"), ("not priced", "—")):
            with self.subTest(source=source):
                right = ledger.GateReservation("right", start, start + 10000, Decimal(9), Decimal("0.03"),
                    ledger.GateTerminated(start + 7200, "i-right"),
                    rate=ledger.BoxRate(Decimal("0.5") if source == "applied price" else Decimal(0), source))
                write_trend_ledger(state, [first, left, right])
                status, output, errors = report_without_update("trend")
                self.assertEqual(status, 0, errors)
                self.assertEqual(trend_tables(output)["aws full suite runs"][1][-3:], [expected] * 3)
                if source == "applied price":
                    self.assertNotIn("runs have no cost record.", output)
                else:
                    self.assertIn("1 of 1 runs have no cost record.", output)

    def test_trend_updates_missing_cost_on_an_open_day_and_caches_it_after_settling(self) -> None:
        from scripts.build_targets import target_config

        self.write_run([module_run("test_alpha.py", 8)], host="ip-10-1-1-1")
        _ = show.index.update()
        with closing(sqlite3.connect(index_path_in(self.log))) as writer:
            writer.execute("UPDATE gate_modules SET run_id='gate-pending'").close()
            writer.execute("UPDATE gate_runs SET id='gate-pending'").close()
            writer.commit()
        status, output, errors = report_without_update("trend", "--days", "1")
        self.assertEqual(status, 0, errors)
        self.assertEqual(trend_tables(output)["aws full suite runs"][1][-3:], ["—", "—", "—"])
        state = target_config.ssh_target_state_directory("aws")
        state.mkdir(parents=True)
        write_trend_ledger(state, [ledger.GateReservation(
            "pending", int(EPOCH - 86400), int(EPOCH), Decimal("0.4"), Decimal("0.02"),
            ledger.GateTerminated(int(EPOCH - 82800), "i-ready"),
            rate=ledger.BoxRate(Decimal("0.2"), "applied price"))])
        status, output, errors = report_without_update("trend", "--days", "1")
        self.assertEqual(status, 0, errors)
        self.assertEqual(trend_tables(output)["aws full suite runs"][1][-3:], ["$0.220", "$0.220", "$0.220"])

        self.write_run([module_run("test_alpha.py", 8)], host="ip-10-1-1-2", epoch=EPOCH - 86400)
        _ = show.index.update()
        with closing(sqlite3.connect(index_path_in(self.log))) as writer:
            writer.execute("UPDATE gate_modules SET run_id='gate-history-2' WHERE run_id='history-2'").close()
            writer.execute("UPDATE gate_runs SET id='gate-history-2' WHERE id='history-2'").close()
            writer.commit()
        _ = self.report("trend", "--days", "2")
        with closing(sqlite3.connect(index_path_in(self.log))) as writer:
            writer.execute("UPDATE gate_modules SET cpu_s=999 WHERE run_id=?",
                           (f"gate-history-{self.next_id}",)).close()
            writer.commit()
        queries: list[str] = []
        with closing(show.open_report_index()) as reader:
            reader.set_trace_callback(queries.append)
            output_buffer = io.StringIO()
            with redirect_stdout(output_buffer):
                show.trend(reader, 2)
        output = output_buffer.getvalue()
        self.assertEqual(trend_tables(output)["aws full suite runs"][1],
                         ["2026-11-02", "1", "4", "4", "30", "30", "—", "—", "—"])
        self.assertEqual(len([sql for sql in queries if "sum(m.cpu_s)" in sql]), 1)
        self.assertIn("1 of 2 runs have no cost record.", output)

        for attempt in ("settled-pending", "settled-priced"):
            self.write_run([module_run("test_alpha.py", 8)], host="ip-10-1-1-3", epoch=EPOCH - 2 * 86400)
            _ = show.index.update()
            with closing(sqlite3.connect(index_path_in(self.log))) as writer:
                writer.execute("UPDATE gate_modules SET run_id=? WHERE run_id=?",
                               ("gate-" + attempt, f"history-{self.next_id}")).close()
                writer.execute("UPDATE gate_runs SET id=? WHERE id=?",
                               ("gate-" + attempt, f"history-{self.next_id}")).close()
                writer.commit()
        reservations = list(ledger.CostLedger(state).read_snapshot().gate_reservations)
        reservations.append(ledger.GateReservation(
            "settled-priced", int(EPOCH - 2 * 86400), int(EPOCH), Decimal("0.4"), Decimal("0.02"),
            ledger.GateTerminated(int(EPOCH - 2 * 86400 + 3600), "i-priced"),
            rate=ledger.BoxRate(Decimal("0.1"), "bill A")))
        write_trend_ledger(state, reservations)
        status, output, errors = report_without_update("trend", "--days", "3")
        self.assertEqual(status, 0, errors)
        self.assertEqual(trend_tables(output)["aws full suite runs"][1][-3:], ["$0.120", "$0.120", "$0.120"])
        self.assertIn("2 of 4 runs have no cost record.", output)

        reservations = reservations[:1]
        for attempt in ("settled-pending", "settled-priced", "history-2"):
            reservations.append(ledger.GateReservation(
                attempt, int(EPOCH - 2 * 86400), int(EPOCH), Decimal("0.4"), Decimal("0.02"),
                ledger.GateTerminated(int(EPOCH - 2 * 86400 + 3600), "i-" + attempt),
                rate=ledger.BoxRate(Decimal("0.4"), "bill B")))
        with closing(sqlite3.connect(index_path_in(self.log))) as writer:
            writer.execute("UPDATE gate_modules SET cpu_s=999 WHERE run_id LIKE 'gate-settled-%'").close()
            writer.commit()
        write_trend_ledger(state, reservations)
        queries.clear()
        with closing(show.open_report_index()) as reader:
            reader.set_trace_callback(queries.append)
            output_buffer = io.StringIO()
            with redirect_stdout(output_buffer):
                show.trend(reader, 3)
        output = output_buffer.getvalue()
        self.assertEqual(trend_tables(output)["aws full suite runs"][1],
                         ["2026-11-01", "2", "4", "4", "30", "30", "$0.420", "$0.420", "$0.840"])
        self.assertEqual(len([sql for sql in queries if "sum(m.cpu_s)" in sql]), 1)
        self.assertNotIn("2026-11-01", "".join(queries))
        self.assertNotIn("runs have no cost record.", output)

    def test_trend_computes_only_open_days_and_rebuilds_an_unreadable_or_old_cache(self) -> None:
        self.write_run([module_run("test_alpha.py", 8)], epoch=EPOCH - 86400, host="natedev")
        self.write_run([module_run("test_alpha.py", 12)], host="natedev")
        first = self.report("trend", "--days", "2")
        with closing(sqlite3.connect(index_path_in(self.log))) as writer:
            writer.execute("UPDATE gate_modules SET cpu_s=99").close()
            writer.commit()
        queries: list[str] = []
        with closing(show.open_report_index()) as reader:
            reader.set_trace_callback(queries.append)
            output = io.StringIO()
            with redirect_stdout(output):
                show.trend(reader, 2)
        tables = trend_tables(output.getvalue())
        self.assertEqual(tables["natedev full suite runs"][1:], [
            ["2026-11-02", "1", "4", "4", "30", "30", "—", "—", "—"],
            ["2026-11-03", "1", "99", "99", "30", "30", "—", "—", "—"]])
        self.assertEqual(len([sql for sql in queries if "sum(m.cpu_s)" in sql]), 1)
        self.assertIn("2026-11-03T05:00:00", "".join(queries))
        self.assertNotEqual(output.getvalue(), first)
        path = self.log / show.TREND_CACHE_NAME
        document = cast(dict[str, object], json.loads(path.read_text()))
        for damaged in ("not JSON", json.dumps({**document, "version": 4})):
            with self.subTest(cache=damaged):
                _ = path.write_text(damaged)
                status, output, errors = report_without_update("trend", "--days", "2")
                self.assertEqual(status, 0, errors)
                self.assertEqual(trend_tables(output)["natedev full suite runs"][1][2:4], ["99", "99"])

    def test_trend_settles_only_after_a_complete_refresh_starts_beyond_the_delay(self) -> None:
        self.write_run([module_run("test_alpha.py", 8)], epoch=EPOCH - 86400, host="natedev")
        # The first delay ends one second after the fixed report time.
        delay = (ReportTime.now().timestamp() - (EPOCH - 9.5 * 3600)) / 60
        _ = write_config_fixture(self.config / "test_times.conf", f"trend_settle_minutes={delay + 1 / 60}")
        _ = self.report("trend", "--days", "2")
        _ = write_config_fixture(self.config / "test_times.conf", f"trend_settle_minutes={delay}")
        with closing(sqlite3.connect(index_path_in(self.log))) as writer:
            writer.execute("UPDATE gate_modules SET cpu_s=11").close()
            writer.commit()
        status, output, errors = report_without_update("trend", "--days", "2")
        self.assertEqual(status, 0, errors)
        self.assertEqual(trend_tables(output)["natedev full suite runs"][1][2:4], ["11", "11"])
        with closing(sqlite3.connect(index_path_in(self.log))) as writer:
            writer.execute("UPDATE gate_modules SET cpu_s=22").close()
            writer.commit()
        status, output, errors = report_without_update("trend", "--days", "2")
        self.assertEqual(status, 0, errors)
        self.assertEqual(trend_tables(output)["natedev full suite runs"][1][2:4], ["11", "11"])

    def test_trend_writers_preserve_days_and_a_newer_refresh_from_another_writer(self) -> None:
        self.write_run([module_run("test_alpha.py", 8)], epoch=EPOCH - 86400, host="natedev")
        _ = self.report("trend", "--days", "2")
        program = """
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import os
import socket
import sys
import runpy
runpy.run_path(str(Path(sys.argv[1]) / 'scripts/lib/python_startup/sitecustomize.py'), run_name='_trend_python_startup')["select_checkout"](sys.argv)
from scripts.test_times import show
from scripts.lib import file_lock
class FixedTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(float(sys.argv[4]), tz)
show.datetime = FixedTime
event = socket.socket(fileno=int(sys.argv[2]))
read = show.read_trend_cache
def observed_read():
    value = read()
    show.read_trend_cache = read
    event.sendall(b'R')
    event.recv(1)
    return value
show.read_trend_cache = observed_read
exclusive = file_lock.exclusive
@contextmanager
def observed_lock(path, **options):
    if path.name == show.TREND_CACHE_NAME + '.lock':
        event.sendall(b'L')
    with exclusive(path, **options) as held:
        yield held
file_lock.exclusive = observed_lock
if sys.argv[3] == 'report':
    with show.open_report_index() as connection:
        show.trend(connection, 2)
elif sys.argv[3] == 'refresh':
    show.refresh_trend_index()
else:
    status = show.main(['trend', '--days', '2'])
    os.waitpid(-1, 0)
    sys.exit(status)
"""
        for action in ("report", "refresh", "initialize"):
            with self.subTest(writer=action):
                cache = show.read_trend_cache()
                previous = cache.days["2026-11-02"][0]
                cache.days["2026-11-02"] = [show.TrendDay(previous.place, previous.selection,
                    (*previous.cells[:2], "4", "4", *previous.cells[4:]), previous.run_ids)]
                cache.completed_refresh_started_at = 0 if action == "initialize" else EPOCH + 300
                show.write_trend_cache(cache)
                event, child_event = socket.socketpair()
                event.settimeout(TEST_HANG_GUARD_SECS)
                with event, child_event:
                    with file_lock.exclusive(self.log / (show.TREND_CACHE_NAME + ".lock")):
                        process = subprocess.Popen([sys.executable, "-c", program,
                            str(Path(__file__).resolve().parents[2]), str(child_event.fileno()), action,
                            str(ReportTime.now().timestamp())], pass_fds=(child_event.fileno(),),
                            env=dict(os.environ), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                        child_event.close()
                        self.assertIn(event.recv(1), (b'L', b'R'))
                        current = show.read_trend_cache()
                        current.days["2026-11-02"] = [show.TrendDay(previous.place, previous.selection,
                            (*previous.cells[:2], "77", "77", *previous.cells[4:]), previous.run_ids)]
                        newer = EPOCH + 1200
                        current.completed_refresh_started_at = newer
                        show.write_trend_cache(current)
                    event.sendall(b'G')
                    output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(process.returncode, 0, output + errors)
                self.assertEqual(show.read_trend_cache().completed_refresh_started_at, newer)
                status, output, errors = report_without_update("trend", "--days", "2")
                self.assertEqual(status, 0, errors)
                self.assertEqual(trend_tables(output)["natedev full suite runs"][1][2:4], ["77", "77"])

    def test_cli_imports_the_index_from_an_external_working_folder(self) -> None:
        self.write_run([module_run("test_alpha.py", 8.0)])
        event, child_event = socket.socketpair()
        event.settimeout(TEST_HANG_GUARD_SECS)
        try:
            completed = subprocess.run(
                [str(Path(__file__).resolve().parents[1] / "lib/py"), str(Path(__file__).with_name("show.py")), "module", "tools/test_alpha.py"],
                cwd=self.root, env=dict(os.environ), capture_output=True, text=True, check=False,
                pass_fds=(child_event.fileno(),), timeout=TEST_HANG_GUARD_SECS,
            )
            child_event.close()
            self.assertEqual(event.recv(1), b"", "The refresh must end before fixture cleanup")
        finally:
            child_event.close()
            event.close()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertRegex(completed.stderr, r"^rows as of \d\d:\d\d (EST|EDT)\n$")
        self.assertIn("11-03 09:30", completed.stdout)


if __name__ == "__main__":
    _ = unittest.main()
