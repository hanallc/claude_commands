"""Tests for detached_runs.py: detached runs that message the worker who started them."""

from __future__ import annotations

from scripts.direct import pass_record as pass_recorder
from scripts.lib.fixture_test_support import set_up_fixture

from scripts.lint.memory_test_support import copy_config_file_fixture, write_config_fixture

import contextlib
import errno
import fcntl
import hashlib
import io
import itertools
import json
import math
import os
import resource
import select
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, current_thread
from types import SimpleNamespace
from typing import IO, Literal, cast, override
from unittest.mock import ANY, MagicMock, call, patch

from scripts.build_hold.owning_session import NoOwningSession
from scripts.production.staff_test_support import isolated_staff_file
from scripts.lib.signal_test_support import install_signal_pid_guard
from scripts.agents import detached_results, detached_run_process, detached_run_record, detached_runs, worker_lifecycle
from scripts.agents import detached_wait_test_support as waiter_fixture
from scripts.agents.detached_wait_test_support import finish, run_and_finish
from scripts.build_hold import build_hold, hold_enforcer, shared_state_defaults
from scripts.build_queue import admission_client, admission_protocol as wire
from scripts.build_queue.admission_test_support import AdmissionFixture
from scripts.build_queue.test_place_take import place_rules, run_since, unit_place, unit_request, wait_in_line
from scripts.direct import progress_history, recorder_state
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import atomic_file, conf, process_group, process_start, process_stop, process_supervisor
from scripts.lib import session_call, testing_marker, unit_runs, verify_script_pin
from scripts.lib.unit_runs_test_support import start_new_command
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.build_copies_test_support import write_private_build_roots
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lib.conf_reads import CONF_READ_LOG, CONF_SHIFT_READ_LOG
from scripts.herdr import herdr, pass_notices, turn_end, worker_panes
from scripts.herdr import test_worker_panes as pane_support
from scripts.list_copy import list_copy_test_support
from scripts.message import review_hold, send, send_later
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.lib.python_startup.sitecustomize import startup_pythonpath
from scripts.lib.fork_test_support import ForkChildren
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.socket_test_support import short_socket_directory
from scripts.message.repeat_guard_test_support import install_guard_test_budget
from scripts.production import staff, session_staff, test_worker, worker, worker_admission
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id, fixture_session

WORKER = "unit-impl"
# A finished fixture run ended before the keep age of a director run.
OLD_END = "2026-11-10T21:00:00+00:00"
THREAD_ONE = fixture_runtime_id("detached-run-thread-one")
THREAD_TWO = fixture_runtime_id("detached-run-thread-two")
LASTING_THREAD = fixture_runtime_id("detached-run-lasting-thread")
ADOPTED_THREAD = fixture_runtime_id("detached-run-adopted-thread")
SHARED_THREAD = fixture_runtime_id("detached-run-shared-thread")
DEAD_PID = 2 ** 22 + 12345
PASS_COMPLETION_ID = "pass-1-2"


# The waiter from 0557ddfbe2 keeps this text in memory across an update.
OLD_FINISH_LAUNCH = """import fcntl, os, sys
python, script, record, watch = sys.argv[1:]
os.chdir('/')
if os.getsid(0) != os.getpid():
    if os.getpgrp() == os.getpid() and os.fork():
        sys.exit(0)
    os.setsid()
for name in ('VERIFY_PY_ENTRY', 'VERIFY_SCRIPT_PIN', 'VERIFY_SCRIPT_REPO',
             'VERIFY_SCRIPT_COMMIT', 'VERIFY_SCRIPT_PIN_IDENTITY'):
    os.environ.pop(name, None)
# A work tree can launch commands before the installed source has List 2965.
if os.path.isfile(os.path.join(os.path.dirname(script), '../lib/package_root.py')):
    with open(script, 'rb') as entry:
        folder_finishing = b'def _move_finish_queue()' in entry.read()
    if not folder_finishing:
        from pathlib import Path
        source = Path(script).parents[2]
        sys.path.insert(0, str(source))
        from scripts.agents.detached_runs import _finish_launch_arguments
        arguments = _finish_launch_arguments(source, Path(record) if record else None, watch=bool(watch))
        os.execv(arguments[0], arguments)
if not record:
    os.execv(python, [python, script, 'finish-pending'])
folder = os.path.dirname(record)
try:
    lock = open(os.path.join(folder, '.finish-results.lock'), 'a')
except FileNotFoundError:
    sys.exit(0)
with lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if watch:
            sys.exit(0)
        with open(os.path.join(folder, '.finish-results.standby.lock'), 'a') as standby:
            try:
                fcntl.flock(standby, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                sys.exit(0)
            fcntl.flock(lock, fcntl.LOCK_EX)
    os.set_inheritable(lock.fileno(), True)
    command = [python, script, 'finish-folder', folder, str(lock.fileno())]
    while True:
        child = os.posix_spawn(python, command, os.environ)
        _, status = os.waitpid(child, 0)
        if not os.WIFSIGNALED(status):
            sys.exit(os.WEXITSTATUS(status))
"""


# Keep a legacy supervisor fixture live until its input closes.
SUPERVISOR_STAND_IN = ["/bin/sh", "-c", "echo ready; while read -r line; do :; done"]


def setUpModule() -> None:
    install_signal_pid_guard()
    install_guard_test_budget()
    _ = unittest.enterModuleContext(fsync_skipped())


def private_supervisor(test: unittest.TestCase, path: Path) -> int:
    """Keep a private supervisor alive until the test closes its input."""
    guard = LauncherHangGuard("detached supervisor startup and cleanup")
    stand_in = subprocess.Popen([*SUPERVISOR_STAND_IN, "detached_runs.py", "supervise", str(path)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    test.addCleanup(lambda: stand_in.wait(timeout=guard.remaining()))
    test.addCleanup(stand_in.kill)
    assert stand_in.stdin is not None and stand_in.stdout is not None
    test.addCleanup(stand_in.stdin.close)
    test.addCleanup(stand_in.stdout.close)
    test.assertTrue(select.select([stand_in.stdout], [], [], guard.remaining())[0], "supervisor did not start")
    test.assertEqual(stand_in.stdout.readline(), "ready\n")
    return stand_in.pid


launch_start_cleanup = detached_runs._launch_start_cleanup  # pyright: ignore[reportPrivateUsage]


def finish_fixture_start_cleanup(runs: Path, reaped: detached_runs.OrphanReapResult, _log: IO[str],
                                 _source: Path) -> None:
    """Run cleanup with the fixture's sender and pane mocks."""
    detached_runs._finish_start_cleanup(runs, reaped, prune=True)  # pyright: ignore[reportPrivateUsage]


def append_transcript_message(path: Path, role: str, content: str, *, sidechain: bool = False) -> None:
    entry: dict[str, object] = {"type": role, "message": {"role": role, "content": content}}
    if sidechain:
        entry["isSidechain"] = True
    write_text_atomic(path, path.read_text() + json.dumps(entry) + "\n")


def detached_result_input(path: Path) -> str:
    record = detached_run_record.read_detached_record(path)
    result = detached_runs.result_message(record, detached_runs.command_result(record))
    return f"Detached run: {record['run_id']}\n{result}"


class DetachedRunsTests(unittest.TestCase):
    root: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    session: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    stack: contextlib.ExitStack  # pyright: ignore[reportUninitializedInstanceVariable]
    sent: list[str]  # pyright: ignore[reportUninitializedInstanceVariable]
    unit: staff.StaffRow  # pyright: ignore[reportUninitializedInstanceVariable]
    worker_id: staff.StaffId  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        self.stack = self.enterContext(contextlib.ExitStack())
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        _ = self.stack.enter_context(isolated_staff_file(self.root / "staff.json", {}))
        self.session = self.root / "unit" / "run-1"
        self.session.mkdir(parents=True)
        self.stack.enter_context(patch.dict(os.environ, {
                                                        "DEVTOOLS_TEST_RUN_FOLDER": str(self.root),
                                                        "HOME": str(self.root),
                                                        "XDG_STATE_HOME": str(self.root / "state"),
                                                        "UNIT_RUN_DIR": str(self.session),
                                                        "BUILDLOG_SCOPE": "0",
                                                        "BUILDLOG_ITEM": "L2467",
                                                        "BUILDLOG_ITEM_SOURCE": "STANDING"}))
        config = self.root / "config"
        config.mkdir()
        for name in ("detached_runs", "send", "postmaster", "codex_daemon", "direct", "shutdown", "user_zone"):
            _ = copy_config_file_fixture(Path(__file__).resolve().parents[2] / f"config/{name}.conf",
                                         config / f"{name}.conf")
        write_session_retries_fixture(config)
        self.stack.enter_context(patch.dict(os.environ, {"CONF_DIR": str(config)}))
        self.sent = []
        _ = self.stack.enter_context(patch.object(send, "STATE", self.root / "messages"))
        _ = self.stack.enter_context(patch.object(review_hold, "request_kept_delivery", side_effect=send.deliver_kept))
        _ = self.stack.enter_context(patch.object(review_hold, "start_kept_delivery"))

        fixture = set_up_fixture(self.stack.callback, StaffTestCase())
        _, self.unit, _ = fixture.tree()
        self.unit = staff.set_worktree(self.unit.id, staff.PresentWorktree("natedev", self.root), expected=self.unit.worktree)
        # Keep the staff fixture's private XDG_STATE_HOME for session changes.
        self.stack.enter_context(patch.dict(os.environ, {
            "HOME": str(self.root),
            "UNIT_RUN_DIR": str(self.session),
            "AGENT_NOTES_DIR": str(self.root / "notes"),
        }))
        write_text_atomic(self.session / unit_runs.STATE_FILE, json.dumps({"owner_staff_id": self.unit.id}))
        _ = self.stack.enter_context(patch("scripts.herdr.worker_panes.worker_run", return_value=self.session))
        self.worker_id = self.record_worker(WORKER, THREAD_ONE).id

        def deliver_fixture(options: send.Options) -> send.Result:
            text = options.text or ""
            path = session_staff.inbox_path(staff.StaffId(options.to.removeprefix("staff:")))
            previous = cast(dict[str, object], json.loads(path.read_text())) if path.exists() else {}
            messages = cast(list[str], previous.get("messages", []))
            messages.append(text.split("\n", 1)[1])
            self.sent.append(text)
            write_text_atomic(path, json.dumps({"messages": messages}))
            return send.Result("sent", "The fixture accepted the worker message.")

        _ = self.stack.enter_context(patch.object(send, "send", side_effect=deliver_fixture))
        _ = self.stack.enter_context(patch.object(detached_runs, "_launch_start_cleanup",
                                                 side_effect=finish_fixture_start_cleanup))

    def record_worker(self, name: str, thread_id: str) -> staff.StaffRow:
        codex_home = self.root / "codex-home"
        fixture_session(thread_id, staff.CodexBackend(codex_home))
        rows = [row for row in staff.find(kind="worker", parent=self.unit.id) if row.name == name]
        if rows:
            row = staff.update_current_session(rows[0].current_session, staff.native_id(thread_id))
        else:
            row = staff.ensure_worker(staff.native_id(thread_id), name, self.unit.id)
        return staff.set_home(row.id, staff.SessionHome(codex_home))

    def pending(self) -> dict[str, object]:
        path = session_staff.inbox_path(self.worker_id)
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        return cast(dict[str, object], json.loads(text)) if text.strip() else {}

    def record(self, command: list[str], *, run_id: str = "r1", **extra: str) -> Path:
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir(exist_ok=True)
        record: detached_runs.RunRecord = {
            "run_id": run_id, "status": "running", "session_dir": str(self.session), "worker": WORKER,
            "staff_id": self.worker_id,
            "label": "verify.sh check", "command": command,
            "log": str(runs / f"{run_id}.log"), "started_at": time.time(), "pid": os.getpid(),
            "director_dir": str(self.session), "done_message_file": extra.get("done", ""),
        }
        path = runs / f"{run_id}.json"
        _ = path.write_text(json.dumps(record), encoding="utf-8")
        return path

    def live_run(self, command: list[str], pid: int = 0) -> Path:
        """A running record from this folder at tree key key-1, with a stand-in supervisor whose
        command line names detached_runs.py supervise and the record, unless pid names another process."""
        path = self.record(command)
        if not pid:
            pid = private_supervisor(self, path)
        self.update_record(path, pid=pid)
        return path

    def test_damaged_record_does_not_hide_a_live_run(self) -> None:
        path = self.live_run(["fixture", "check"])
        record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
        damaged = path.with_name("000-damaged.json")
        _ = damaged.write_text("{", encoding="utf-8")
        evidence = detached_runs.live_run_evidence_for_staff(path.parent, frozenset({self.worker_id}))
        self.assertEqual(evidence.runs, (record,))
        self.assertEqual(len(evidence.read_errors), 1)
        start_new_command(self)
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            evidence.report_errors()
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn(str(damaged), errors.getvalue())
        for name in ("live_runs", "live_runs_for_staff"):
            with self.subTest(name=name), self.assertRaises(worker_lifecycle.WorkerStateUnreadable) as raised:
                if name == "live_runs":
                    _ = detached_runs.live_runs(path.parent, WORKER)
                else:
                    _ = detached_runs.live_runs_for_staff(path.parent, frozenset({self.worker_id}))
            self.assertEqual(raised.exception.path, damaged)

    def test_run_folder_errors_remain_unknown_and_list_readers_raise(self) -> None:
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        identities = frozenset({self.worker_id})
        absent = detached_runs.live_run_evidence_for_staff(runs, identities)
        self.assertEqual((absent.runs, absent.read_errors), ((), ()))
        self.assertEqual(detached_runs.live_runs(runs, WORKER), [])
        self.assertEqual(detached_runs.live_runs_for_staff(runs, identities), [])
        runs.mkdir()
        for error in (PermissionError(13, "Permission denied", str(runs)),
                      NotADirectoryError(20, "Not a directory", str(runs)),
                      OSError(5, "Input/output error", str(runs))):
            with (patch("os.scandir", side_effect=error),
                  patch.object(detached_run_process, "supervisor_records",
                               return_value=detached_run_process.ProcessTableUnavailable())):
                with self.subTest(error=type(error).__name__, reader="evidence"):
                    evidence = detached_runs.live_run_evidence_for_staff(runs, identities)
                    self.assertEqual(evidence.runs, ())
                    self.assertEqual(len(evidence.read_errors), 1)
                    self.assertEqual(evidence.read_errors[0].path, runs)
                    self.assertIs(evidence.read_errors[0].error, error)
                for name, reader in (
                        ("live_runs", lambda: detached_runs.live_runs(runs, WORKER)),
                        ("live_runs_for_staff", lambda: detached_runs.live_runs_for_staff(runs, identities)),
                        ("live_runs_in_folders", lambda: detached_runs.live_runs_in_folders({self.session: identities}))):
                    with self.subTest(error=type(error).__name__, reader=name):
                        with self.assertRaises(type(error)) as raised:
                            _ = reader()
                        self.assertIs(raised.exception, error)

    def test_worker_records_require_a_readable_folder(self) -> None:
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir()
        error = PermissionError(13, "Permission denied", str(runs))
        with patch("os.scandir", side_effect=error), self.assertRaises(PermissionError) as raised:
            _ = detached_runs.worker_runs(runs, WORKER)
        self.assertIs(raised.exception, error)

    def seat_runs(self, count: int) -> list[Path]:
        """Create live supervisors for distinct runs for the fixture worker."""
        source = self.record(["fixture", "run"])
        template = source.read_text()
        source.unlink()
        paths: list[Path] = []
        for index in range(count):
            path = source.with_name(f"live-{index}.json")
            _ = path.write_text(template)
            self.update_record(path, run_id=f"live-{index}", label=f"check {index}",
                               command=["fixture", str(index)], pid=private_supervisor(self, path))
            paths.append(path)
        return paths

    def update_record(self, path: Path, **fields: object) -> None:
        record = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        record.update(fields)
        _ = path.write_text(json.dumps(record), encoding="utf-8")

    def test_resume_context_names_each_live_run_and_its_read_command(self) -> None:
        paths = self.seat_runs(2)
        text = detached_runs.resume_context(paths[0].parent, WORKER)
        for index, path in enumerate(paths):
            record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
            log = record["log"]
            self.assertIn(f"Detached run live-{index} remains live.", text)
            self.assertIn(f"Result: {path}; log: {log}", text)
            self.assertIn(f"`cat -- {path} {log}`", text)
        self.update_record(paths[0], status="finished")
        text = detached_runs.resume_context(paths[0].parent, WORKER)
        self.assertNotIn("Detached run live-0", text)
        self.assertIn("Detached run live-1", text)

    @contextlib.contextmanager
    def supervisor_spawns(self) -> Generator[MagicMock]:
        """Fake supervisor starts and keep other subprocess calls real."""
        popen = MagicMock(return_value=SimpleNamespace(pid=4321))
        real_popen = cast("Callable[..., subprocess.Popen[bytes]]", subprocess.Popen)

        def spawn(arguments: list[str], **options: object) -> subprocess.Popen[bytes]:
            if Path(arguments[0]).name == "detached_wait.sh":
                return cast("subprocess.Popen[bytes]", popen(arguments, **options))
            return real_popen(arguments, **options)

        with patch.object(subprocess, "Popen", side_effect=spawn):
            yield popen

    def start(self, command: list[str], to: str = WORKER) -> tuple[MagicMock, str]:
        """Start the command for the seat and return its supervisor calls and output."""
        with self.supervisor_spawns() as popen, contextlib.redirect_stdout(io.StringIO()) as output:
            code = detached_runs.main(["start", "--session-dir", str(self.session), "--to", to, "--", *command])
        self.assertEqual(code, 0)
        return popen, output.getvalue()

    def supervise(self, path: Path) -> detached_runs.RunRecord:
        self.assertEqual(run_and_finish(path), 0)
        return cast(detached_runs.RunRecord, json.loads(path.read_text(encoding="utf-8")))

    @staticmethod
    def stamp_pin(pin: Path, original: Path) -> None:
        _ = (pin / ".verify-source").write_bytes(os.fsencode(original) + b"\0" + b"a" * 40 + b"\0")

    @contextlib.contextmanager
    def pin_handoff(self, pin: Path) -> Generator[int]:
        _ = (pin / ".verify-owner").write_text(f"{os.getpid()}\n")
        with ForkChildren() as children:
            reader, writer = children.pipe()
            with patch.dict(os.environ, {detached_runs.PIN_READY_FD: str(os.dup(writer))}):
                yield reader

    def test_detached_verify_uses_its_script_copy_through_delivery(self) -> None:
        original = self.root / "installed"
        pin = self.root / "verify-scripts.fixture"
        entry = Path("scripts/direct/verify.sh")
        pinned_verify = pin / entry
        pinned_verify.parent.mkdir(parents=True)
        _ = pinned_verify.write_text("printf 'pinned Verify\\n'\n", encoding="utf-8")
        current_verify = original / entry
        current_verify.parent.mkdir(parents=True)
        _ = current_verify.write_text("exit 91\n", encoding="utf-8")
        command = ["bash", str(current_verify), "check"]
        self.stamp_pin(pin, original)

        sender = send.send

        def deliver_pinned_result(options: send.Options) -> send.Result:
            self.assertTrue(pinned_verify.is_file())
            self.assertTrue((pin / ".detached").is_file())
            return sender(options)

        with (patch.dict(os.environ, {"VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(original),
                                      "VERIFY_SCRIPT_COMMIT": "a" * 40}),
              patch.object(detached_runs, "__file__", str(pin / "scripts/agents/detached_runs.py")),
              patch.object(detached_runs, "_launch_pinned_supervisor", return_value=SimpleNamespace(pid=4321)),
              patch.object(send, "send", new=deliver_pinned_result)):
            _, _ = self.start(command)
            path, = (self.session / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
            with self.pin_handoff(pin) as ready:
                record = self.supervise(path)
                self.assertEqual(os.read(ready, 1), b"1")
        self.assertEqual(record["command"], command)
        self.assertEqual(record.get("exit_code"), 0)
        self.assertIn("pinned Verify", Path(record["log"]).read_text(encoding="utf-8"))
        self.assertFalse(pin.exists())

    def test_verify_supervisor_removes_its_copy_if_the_record_cannot_be_read(self) -> None:
        original = self.root / "installed"
        pin = self.root / "verify-scripts.fixture"
        pin.mkdir()
        self.stamp_pin(pin, original)
        command = ["bash", str(original / "scripts/direct/verify.sh"), "check"]
        with (patch.dict(os.environ, {"VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(original),
                                      "VERIFY_SCRIPT_COMMIT": "a" * 40}),
              patch.object(detached_runs, "__file__", str(pin / "scripts/agents/detached_runs.py"))):
            record = self.record(command)
            record.unlink()
            with self.pin_handoff(pin):
                self.assertEqual(run_and_finish(record), 0)
        self.assertFalse(pin.exists())

    def test_verify_supervisor_reports_the_copy_when_cleanup_cannot_lock(self) -> None:
        original = self.root / "installed"
        record = self.record(["bash", str(original / "scripts/direct/verify.sh"), "check"])
        real_flock = fcntl.flock

        pin = self.root / "verify-scripts.fixture"
        pin.mkdir()
        self.stamp_pin(pin, original)

        def refuse_cleanup(lock: IO[str] | int, operation: int) -> None:
            if not isinstance(lock, int) and Path(lock.name).name == ".sweep-lock":
                raise OSError("lock refused")
            real_flock(lock, operation)

        with (patch.dict(os.environ, {"VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(original),
                                      "VERIFY_SCRIPT_COMMIT": "a" * 40}),
              patch.object(detached_runs, "__file__", str(pin / "scripts/agents/detached_runs.py")),
              patch.object(waiter_fixture, "run_command", return_value=0),
              patch.object(fcntl, "flock", new=refuse_cleanup),
              contextlib.redirect_stderr(io.StringIO()) as errors,
              self.pin_handoff(pin)):
            self.assertEqual(run_and_finish(record), 0)
        self.assertTrue((pin / ".detached").is_file())
        self.assertEqual(errors.getvalue(),
                         f"kept for a manual removal list: {pin} (verify, cleanup lock or removal failed: lock refused)\n")

        def interrupt_cleanup(lock: IO[str] | int, operation: int) -> None:
            if not isinstance(lock, int) and Path(lock.name).name == ".sweep-lock":
                signal.raise_signal(signal.SIGTERM)
            real_flock(lock, operation)

        with (patch.dict(os.environ, {"VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(original),
                                      "VERIFY_SCRIPT_COMMIT": "a" * 40}),
              patch.object(fcntl, "flock", new=interrupt_cleanup),
              contextlib.redirect_stderr(io.StringIO()) as errors,
              self.assertRaises(detached_runs.WaiterPinCleanupInterrupted) as stopped):
            _ = finish(record, 0)
        self.assertEqual(stopped.exception.code, 143)
        self.assertTrue((pin / ".detached").is_file())
        self.assertIn(f"{pin} (verify, cleanup interrupted by SIGTERM)", errors.getvalue())

    def test_monitor_failure_stops_the_admitted_command_and_removes_its_files(self) -> None:
        self.check_monitor_failure(scoped=False)

    @unittest.skipUnless(process_stop.supported(), "run slices need Linux")
    def test_scoped_monitor_failure_removes_the_stop_lock(self) -> None:
        path, cgroups, events = self.record_populated_slice()
        saved = worker_lifecycle.read_json_object(path)["command_slice"]
        path.unlink()
        _ = events.write_text("populated 0\n")
        with (patch.object(detached_runs, "scope_prefix", return_value=["/bin/sh", "-c", 'exec "$@"', "--"]),
              patch.object(process_stop, "command_slice", return_value=saved),
              patch.object(process_stop, "CGROUP_ROOT", cgroups)):
            self.check_monitor_failure(scoped=True)

    def check_monitor_failure(self, *, scoped: bool) -> None:
        spawn = cast("Callable[..., subprocess.Popen[bytes]]", subprocess.Popen)

        def fail_monitor(arguments: list[str], **options: object) -> subprocess.Popen[bytes]:
            if arguments[3:4] == ["stop-watch"]:
                record = Path(arguments[-1])
                self.assertTrue(record.with_suffix(".command-active").exists())
                self.assertEqual(record.with_suffix(".run-slice").exists(), scoped)
                raise OSError("monitor failed")
            return spawn(arguments, **options)

        with (patch.object(subprocess, "Popen", new=fail_monitor),
              patch.object(detached_runs, "_finish_launch_arguments", return_value=["/bin/true"]),
              patch.object(detached_runs, "stop_command", wraps=detached_runs.stop_command) as stop,
              contextlib.redirect_stderr(io.StringIO()),
              self.assertRaisesRegex(OSError, "monitor failed")):
            _ = detached_runs.main(["start", "--session-dir", str(self.session), "--to", WORKER, "--", "true"])
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        log, = runs.glob("*.supervisor")
        self.assertEqual(list(runs.glob(f"{log.stem}.*")), [log])
        stop.assert_called_once_with(log.with_suffix(".json"), ANY, verify_waiter=False)

    def test_pinned_waiter_timeout_reports_the_supervisor_log(self) -> None:
        pin = verify_script_pin.VerifyScriptPin(self.root, self.root, "a" * 40)
        timeout = subprocess.TimeoutExpired("waiter", 60)
        with (patch.object(detached_runs, "_verify_command_pin", return_value=pin),
              patch.object(detached_runs, "_launch_pinned_supervisor", side_effect=timeout),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            status = detached_runs.main(["start", "--session-dir", str(self.session), "--to", WORKER, "--", "fixture"])
        self.assertEqual(status, detached_runs.PINNED_SUPERVISOR_START_FAILED)
        log, = (self.session / detached_runs.DETACHED_RUNS_DIR).glob("*.supervisor")
        self.assertIn(f"see {log}", errors.getvalue())
        self.assertFalse(log.with_suffix(".json").exists())

    def test_prune_removes_old_logs_from_a_failed_start(self) -> None:
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir(exist_ok=True)
        for suffix in (".supervisor", ".log"):
            log = runs / ("failed" + suffix)
            log.touch()
            os.utime(log, (0, 0))
        recent = runs / "recent.log"
        recent.touch()
        _ = detached_runs.prune_finished(runs)
        self.assertEqual(list(runs.glob("failed.*")), [])
        self.assertTrue(recent.exists())

    def test_missing_waiter_keeps_orphan_output_in_the_failed_start_log(self) -> None:
        orphan = self.record(["fixture"])
        self.update_record(orphan, pid=0, started_at=0)

        def send_result(path: Path, _record: detached_runs.RunRecord) -> None:
            print(f"completion for {path.stem}")
            print("completion notice", file=sys.stderr)

        missing = self.root / "missing/scripts/agents/detached_runs.py"
        with (patch.object(detached_runs, "__file__", str(missing)),
              patch.object(detached_runs, "_launch_start_cleanup", new=launch_start_cleanup),
              patch.object(detached_runs, "_send_result", new=send_result),
              contextlib.redirect_stdout(io.StringIO()) as output,
              contextlib.redirect_stderr(io.StringIO()) as errors,
              self.assertRaises(FileNotFoundError)):
            _ = detached_runs.main(["start", "--session-dir", str(self.session), "--to", WORKER, "--", "fixture"])
        self.assertEqual(output.getvalue(), "")
        self.assertNotIn("completion notice", errors.getvalue())
        log, = orphan.parent.glob("*.supervisor")
        self.assertIn(f"see {log}", errors.getvalue())
        self.assertIn("completion for r1", log.read_text())
        self.assertIn("completion notice", log.read_text())
        self.assertFalse(log.with_suffix(".log").exists())
        self.assertFalse(log.with_suffix(".json").exists())

    def test_verify_launcher_exit_before_supervise_leaves_cleanup_with_verify(self) -> None:
        original = self.root / "installed"
        pin = self.root / "verify-scripts.fixture"
        agents = pin / "scripts/agents"
        agents.mkdir(parents=True)
        waiter = agents / "detached_wait.sh"
        _ = waiter.write_text("#!/bin/sh\nexit 91\n")
        waiter.chmod(0o700)
        self.stamp_pin(pin, original)
        _ = (pin / ".verify-owner").write_text(f"{os.getpid()}\n")
        command = ["bash", str(original / "scripts/direct/verify.sh"), "check"]
        with (patch.dict(os.environ, {"VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(original),
                                      "VERIFY_SCRIPT_COMMIT": "a" * 40}),
              patch.object(detached_runs, "__file__", str(pin / "scripts/agents/detached_runs.py")),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            status = detached_runs.main(["start", "--session-dir", str(self.session), "--to", WORKER, "--", *command])
        self.assertEqual(status, detached_runs.PINNED_SUPERVISOR_START_FAILED, errors.getvalue())
        self.assertFalse((pin / ".detached").exists())
        self.assertFalse(list((self.session / detached_runs.DETACHED_RUNS_DIR).glob("*.json")))
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        log, = runs.glob("*.supervisor")
        self.assertIn(f"see {log}", errors.getvalue())
        self.assertFalse(log.with_suffix(".log").exists())
        self.assertFalse(log.with_suffix(".record.lock").exists())
        os.utime(log, (0, 0))
        _ = detached_runs.prune_finished(runs)
        self.assertFalse(log.exists())
        verify = Path(__file__).resolve().parents[1] / "direct/verify.sh"
        cleanup = shell_functions(verify, "finish_verify_script_pin") + 'VERIFY_OWNED_PIN=$1; finish_verify_script_pin\n'
        _ = subprocess.run(["bash", "-c", cleanup, "verify", str(pin)], check=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertFalse(pin.exists())

    def test_pinned_verify_starts_once_if_the_parent_cannot_write_the_pid(self) -> None:
        original = self.root / "installed"
        pin = self.root / "verify-scripts.fixture"
        entry = Path("scripts/direct/verify.sh")
        source = Path(__file__).resolve().parents[2]
        _ = shutil.copytree(source / "scripts", pin / "scripts", symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__"))
        self.stamp_pin(pin, original)
        script = pin / entry
        runs = self.root / "verify-invocations"
        _ = script.write_text('printf "detached\n" >> "$1"\n')
        _ = (pin / ".verify-owner").write_text(f"{os.getpid()}\n")
        launcher = pin / "scripts/lib/py"
        pinned_supervisor = pin / "scripts/agents/detached_runs.py"
        _ = launcher.write_text(f"#!{sys.executable} -I\n"
            + f"import sys; sys.path.insert(0, {str(pin)!r})\n"
            + "from scripts.agents import detached_runs\n"
            + "from scripts.message import review_hold\nreview_hold.request_kept_delivery = lambda identity: None\n"
            + "raise SystemExit(detached_runs.main(sys.argv[2:]))\n")
        launcher.chmod(0o700)
        source_launcher = original / "scripts/lib/py"
        _ = shutil.copytree(source / "scripts", original / "scripts", symlinks=True,
                            dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        _ = source_launcher.write_text(launcher.read_text().replace(repr(str(pin)), repr(str(original))))
        source_launcher.chmod(0o700)
        _ = launcher.write_text(launcher.read_text().replace("from scripts.agents import detached_runs",
            'assert sys.argv[2] != "finish", "the pin ran finish"\nfrom scripts.agents import detached_runs'))
        start_process = cast("Callable[..., subprocess.Popen[bytes]]", subprocess.Popen)
        supervisors: list[subprocess.Popen[bytes]] = []

        def launch(arguments: list[str], **options: object) -> subprocess.Popen[bytes]:
            process = start_process(arguments, **options)
            if arguments[0] == str(pinned_supervisor.with_name("detached_wait.sh")):
                supervisors.append(process)
                self.addCleanup(process.wait, timeout=TEST_HANG_GUARD_SECS)
                self.addCleanup(process.kill)
            return process

        def fail_pid_write(path: Path, contents: str) -> None:
            row = cast(dict[str, object], json.loads(contents))
            if row["status"] == "running" and row["pid"]:
                raise OSError("fixture PID write failure")
            write_text_atomic(path, contents)

        with (patch.dict(os.environ, {"VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(original),
                                      "VERIFY_SCRIPT_COMMIT": "a" * 40}),
              patch.object(detached_runs, "__file__", str(pinned_supervisor)),
              patch.object(subprocess, "Popen", side_effect=launch),
              patch.object(detached_runs, "write_text_atomic", side_effect=fail_pid_write),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            status = detached_runs.main(["start", "--session-dir", str(self.session), "--to", WORKER,
                                        "--", "bash", str(original / entry), str(runs)])
            logs = (self.session / detached_runs.DETACHED_RUNS_DIR).glob("*.log")
            self.assertEqual(status, detached_runs.PINNED_SUPERVISOR_PID_WRITE_FAILED,
                             errors.getvalue() + "".join(log.read_text() for log in logs))
            self.assertIn("fixture PID write failure", errors.getvalue())
            finish = shell_functions(source / entry, "finish_verify_detach")
            attached = 'finish_verify_detach "$1"\nprintf "attached\n" >> "$2"\n'
            result = subprocess.run(["bash", "-c", finish + attached, "verify", str(status), str(runs)],
                                    capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, status, result.stderr)
        supervisor, = supervisors
        record, = (self.session / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
        log = record.with_suffix(".log")
        try:
            self.assertEqual(supervisor.wait(timeout=20), 0, log.read_text())
        except subprocess.TimeoutExpired:
            self.fail(log.read_text())
        wait_until(lambda: not pin.exists(), pin.parent, timeout=30)
        diagnostics = log.read_text()
        self.assertFalse(pin.exists(), diagnostics)
        self.assertEqual(runs.read_text().splitlines(), ["detached"])
        self.assertEqual(worker_lifecycle.read_json_object(record)["finish_source_root"], str(original))

    def test_a_work_tree_run_finishes_with_the_main_checkout_code(self) -> None:
        main = self.root / "main"
        work = self.root / "work"
        private = main / ".git/worktrees/work"
        private.mkdir(parents=True)
        _ = (private / "commondir").write_text("../..\n")
        (work / "scripts/agents").mkdir(parents=True)
        _ = (work / ".git").write_text(f"gitdir: {private}\n")
        self.assertEqual(detached_runs._main_checkout(work), work)  # pyright: ignore[reportPrivateUsage]
        (main / "scripts/agents").mkdir(parents=True)
        (main / "scripts/agents/detached_runs.py").touch()
        self.assertEqual(detached_runs._main_checkout(work), main.resolve())  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(detached_runs._main_checkout(main), main)  # pyright: ignore[reportPrivateUsage]

    @contextlib.contextmanager
    def scripts_outside_test_folder(self, source: Path) -> Generator[None]:
        entry = source / "scripts/agents/detached_runs.py"
        with (patch.dict(os.environ, {"DEVTOOLS_TEST_RUN_FOLDER": "", "GATE_MODULE_TEMP_DIR": "",
                                      "COPIES_COMMAND_LEASE_FDS": "", "NUMBERED_COPY_LOCK_FD": ""}),
              patch.object(testing_marker, "active_test_run_folder", return_value=None),
              patch.object(detached_runs, "__file__", str(entry))):
            yield

    def test_start_names_the_numbered_copy_that_excludes_the_director_run(self) -> None:
        write_private_build_roots(self.root / "config/build_folders.conf", self.root, "natedev")
        source = self.root.resolve() / "build/hana/startup/3"
        runs = self.session.resolve() / detached_runs.DETACHED_RUNS_DIR
        director = detached_runs.DirectorCaller(self.unit.name, self.unit.id)
        with (self.scripts_outside_test_folder(source),
              patch.object(detached_runs, "caller_from_environment", return_value=director),
              patch.object(detached_runs, "director_run_folder", return_value=self.session),
              patch.object(subprocess, "Popen") as launch,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(detached_runs.main(["start", "--", "true"]), 2)
            self.assertEqual(errors.getvalue(), f"detached_runs: {runs} is outside the private run root {source} "
                             + "(set by a numbered copy source). Started nothing.\n")
            launch.assert_not_called()
            self.assertFalse(runs.exists())

    def test_record_exit_from_verify_scripts_keeps_the_session_record_with_a_copy_lease(self) -> None:
        owner = os.getpid()
        started = process_start.process_start(owner)
        assert isinstance(started, process_start.Started)
        for variable in ("NUMBERED_COPY_LOCK_FD", "COPIES_COMMAND_LEASE_FDS"):
            with (self.subTest(variable=variable),
                  self.scripts_outside_test_folder(self.root / "verify-scripts"),
                  patch.dict(os.environ, {variable: "4"})):
                path = self.record(["bash", "verify.sh", "lint"], run_id=variable)
                self.update_record(path, command_pid=owner, command_started=started.start)
                self.assertEqual(detached_runs.main(["record-exit", str(path), "143", "--pid", str(owner)]), 0)
                self.assertEqual(worker_lifecycle.read_json_object(path)["exit_code"], 143)

    def test_start_refuses_read_only_reviewers_before_writing(self) -> None:
        roles: tuple[staff.WorkerRole, ...] = ("review", "astra-reviewer")
        for role in roles:
            reviewer = staff.set_worker_role(self.worker_id, staff.KnownWorkerRole(role))
            with (self.subTest(role=role),
                  patch.dict(os.environ, {"CODEX_THREAD_ID": reviewer.current_session, "UNIT_TEAM_ROLE": "impl"}),
                  patch.object(Path, "mkdir") as mkdir,
                  patch.object(worker_panes, "worker_id_lock") as lock,
                  self.supervisor_spawns() as spawn,
                  contextlib.redirect_stdout(io.StringIO()) as output,
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(detached_runs.main(["start", "--", "true"]), 2)
                mkdir.assert_not_called()
                lock.assert_not_called()
                spawn.assert_not_called()
                self.assertFalse((self.session / detached_runs.DETACHED_RUNS_DIR).exists())
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(errors.getvalue(), f"detached_runs: {reviewer.name} is a read-only worker. "
                                 + "Send run work to a worker with write access.\n")

    def test_start_records_a_run_for_a_worker_with_write_access(self) -> None:
        writer = staff.set_worker_role(self.worker_id, staff.KnownWorkerRole("impl"))
        with patch.dict(os.environ, {"CODEX_THREAD_ID": writer.current_session, "UNIT_TEAM_ROLE": "review"}):
            spawn, output = self.start(["true"])
        spawn.assert_called_once()
        path, = (self.session / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
        record = worker_lifecycle.read_json_object(path)
        self.assertEqual((record["staff_id"], record["command"], record["status"]), (writer.id, ["true"], "running"))
        self.assertIn(path.stem, output)

    def test_start_detaches_a_supervisor_and_records_the_run(self) -> None:
        popen = MagicMock(return_value=SimpleNamespace(pid=4321))
        environment = {"CODEX_THREAD_ID": THREAD_ONE, "CLAUDE_CODE_SESSION_ID": "director-session",
                       "UNIT_TEAM_ROLE": "test"}
        with patch.dict(os.environ, environment), patch.object(subprocess, "Popen", popen), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            code = detached_runs.main(["start", "--label", "verify.sh check", "--", "bash", "verify.sh", "check"])
        self.assertEqual(code, 0)
        kwargs = cast(dict[str, object], popen.call_args.kwargs)
        self.assertIs(kwargs["start_new_session"], True)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.STDOUT)
        self.assertNotIn(kwargs["stdout"], (None, sys.stdout))
        records = list((self.session / detached_runs.DETACHED_RUNS_DIR).glob("*.json"))
        self.assertEqual(len(records), 1)
        record = cast(dict[str, object], json.loads(records[0].read_text(encoding="utf-8")))
        self.assertEqual((record["status"], record["pid"], record["worker"], record["staff_id"]),
                         ("running", 4321, WORKER, self.worker_id))
        self.assertTrue(records[0].stem.endswith(f"@{self.worker_id}"))
        self.assertNotIn("thread_id", record)
        self.assertEqual(record["command"], ["bash", "verify.sh", "check"])
        self.assertEqual(record.get("kind"), "detect")
        self.assertNotIn("port", record)
        self.assertIn("next message", output.getvalue())
        records[0].unlink()
        with contextlib.chdir(self.root), \
             patch.object(detached_runs, "caller_from_environment", return_value=detached_runs.NotDetachedWorker()), \
             patch.object(subprocess, "Popen", popen), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(detached_runs.main([
                "start", "--session-dir", str(self.session.relative_to(self.root)), "--to", WORKER,
                "--", "bash", "verify.sh", "check",
            ]), 0)
        arguments = cast(list[str], popen.call_args.args[0])
        path = Path(arguments[1])
        self.assertTrue(path.is_absolute())
        record = cast(dict[str, object], json.loads(path.read_text()))
        self.assertEqual(record["session_dir"], str(self.session))
        self.assertTrue(Path(cast(str, record["log"])).is_absolute())

        with self.subTest(target="registered after lookup"):
            name = "review-late"
            seat = detached_runs._run_seat  # pyright: ignore[reportPrivateUsage]
            registered: list[staff.StaffRow] = []

            def register_after_lookup(run: str, target: str) -> detached_runs.PaneRunSeat | detached_runs.UnregisteredRunSeat:
                unresolved = seat(run, target)
                self.assertIsInstance(unresolved, detached_runs.UnregisteredRunSeat)
                registered.append(self.record_worker(name, fixture_runtime_id("late-detached-target")))
                return unresolved

            runs = path.parent
            before = set(runs.iterdir())
            with (self.supervisor_spawns() as spawn,
                  patch.object(detached_runs, "caller_from_environment", return_value=detached_runs.NotDetachedWorker()),
                  patch.object(detached_runs, "_run_seat", side_effect=register_after_lookup),
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(detached_runs.main(["start", "--session-dir", str(self.session), "--to", name,
                                                    "--", "late-check"]), 2)
            spawn.assert_not_called()
            self.assertIn("worker is not registered", errors.getvalue())
            self.assertEqual(set(runs.iterdir()), before)
            member, = registered
            with patch.object(detached_runs, "caller_from_environment", return_value=detached_runs.NotDetachedWorker()):
                spawned, _ = self.start(["late-check"], to=name)
            spawned.assert_called_once()
            new_path = Path(cast(list[str], spawned.call_args.args[0])[1])
            self.assertTrue(new_path.stem.endswith(f"@{member.id}"))
            self.assertEqual(worker_lifecycle.read_json_object(new_path)["staff_id"], member.id)

        with self.subTest(target="worker shares the director's name"):
            member = self.record_worker(self.unit.name, fixture_runtime_id("shared-detached-target"))
            command = ["shared-name-check"]
            director_run = self.live_run(command)
            self.update_record(director_run, worker=self.unit.name, staff_id=self.unit.id)

            def spawn_while_locked(*_arguments: object, **_options: object) -> SimpleNamespace:
                with self.assertRaises(BlockingIOError), worker_panes.worker_id_lock(member.id):
                    self.fail("The worker lock is free during supervisor start.")
                return SimpleNamespace(pid=4321)

            with (patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": self.unit.current_session}),
                  self.supervisor_spawns() as spawn, contextlib.redirect_stdout(io.StringIO())):
                spawn.side_effect = spawn_while_locked
                self.assertEqual(detached_runs.main(["start", "--session-dir", str(self.session), "--to", member.name,
                                                    "--", *command]), 0)
            spawn.assert_called_once()
            new_path = Path(cast(list[str], spawn.call_args.args[0])[1])
            self.assertTrue(new_path.stem.endswith(f"@{member.id}"))
            self.assertEqual(worker_lifecycle.read_json_object(new_path)["staff_id"], member.id)

        original, = self.seat_runs(1)
        command = ["rename-check"]
        self.update_record(original, command=command)
        renamed = staff.rename(self.worker_id, "renamed-worker")
        with patch.object(detached_runs, "caller_from_environment", return_value=detached_runs.NotDetachedWorker()):
            with self.subTest(target="renamed owner"):
                spawned, _ = self.start(command, to=renamed.name)
                spawned.assert_called_once()
                new_path = Path(cast(list[str], spawned.call_args.args[0])[1])
                self.assertEqual(worker_lifecycle.read_json_object(new_path)["staff_id"], renamed.id)

            with self.subTest(target="another owner receives the old name"):
                replacement = self.record_worker(WORKER, fixture_runtime_id("reused-detached-target"))
                spawned, _ = self.start(command, to=replacement.name)
                spawned.assert_called_once()
                new_path = Path(cast(list[str], spawned.call_args.args[0])[1])
                self.assertEqual(worker_lifecycle.read_json_object(new_path)["staff_id"], replacement.id)

    def test_a_director_without_a_run_folder_starts_in_its_run_or_its_staff_folder(self) -> None:
        # List 1079: a unit director's copies.py and verify.sh calls detach and name no run folder.
        director = detached_runs.DirectorCaller(self.unit.name, self.unit.id)

        def started_folder() -> Path:
            with (patch.object(detached_runs, "caller_from_environment", return_value=director),
                  self.supervisor_spawns() as spawn, contextlib.redirect_stdout(io.StringIO())):
                self.assertEqual(detached_runs.main(["start", "--", "director-check"]), 0)
            path = Path(cast(list[str], spawn.call_args.args[0])[1])
            self.assertEqual(worker_lifecycle.read_json_object(path)["staff_id"], self.unit.id)
            path.unlink()
            return path.parent.parent

        with self.subTest(folder="no open run"):
            self.assertEqual(started_folder(), unit_runs.staff_run_folder(self.unit.id).resolve())
        with self.subTest(folder="open run"):
            _ = staff.set_run(self.unit.id, staff.OpenRun(self.session))
            self.assertEqual(started_folder(), self.session.resolve())

    def test_a_claude_call_that_its_session_did_not_type_runs_attached(self) -> None:
        # List 1079: a program that runs verify.sh needs its result, so only a typed Claude call detaches.
        director = detached_runs.DirectorCaller(self.unit.name, self.unit.id)
        start = ["start", "--session-call", "4242", "--", "typed-check"]
        for codex, typed, expected in (("", False, detached_runs.NOT_A_DETACHED_WORKER), ("", True, 0),
                                       (THREAD_ONE, False, 0)):
            with (self.subTest(codex=bool(codex), typed=typed), patch.dict(os.environ, {"CODEX_THREAD_ID": codex}),
                  patch.object(session_call, "typed_by_session", return_value=typed) as check,
                  patch.object(detached_runs, "caller_from_environment", return_value=director),
                  self.supervisor_spawns() as spawn, contextlib.redirect_stdout(io.StringIO())):
                self.assertEqual(detached_runs.main(start), expected)
                self.assertEqual(spawn.call_count, int(expected == 0))
                if codex:
                    check.assert_not_called()
                else:
                    check.assert_called_once_with(4242)
            for path in unit_runs.staff_run_folder(self.unit.id).glob(f"{detached_runs.DETACHED_RUNS_DIR}/*.json"):
                path.unlink()

    def test_start_reports_the_run_when_prune_fails(self) -> None:
        self.assert_start_reports_the_run_when_prune_fails(PermissionError("fixture cannot delete a run log"))

    def test_start_reports_the_run_when_prune_finds_old_recorder_state(self) -> None:
        self.assert_start_reports_the_run_when_prune_fails(
            recorder_state.OldRecorderState(self.session / recorder_state.STATE_FILENAME))

    def test_start_reports_the_run_when_old_run_results_fail(self) -> None:
        # List 433: the results of old runs are cleanup too; an error there is one warning line.
        error = PermissionError("fixture cannot read an old run record")
        with (patch.dict(os.environ, {"CODEX_THREAD_ID": THREAD_ONE}),
              patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=4321)),
              patch.object(detached_runs.OrphanReapResult, "complete", side_effect=error) as complete,
              contextlib.redirect_stdout(io.StringIO()) as output,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            code = detached_runs.main(["start", "--", "fixture-command"])

        self.assertEqual(code, 0)
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        record, = runs.glob("*.json")
        complete.assert_called_once()
        self.assertIn(f"run {record.stem} started detached for {WORKER} (pid 4321,", output.getvalue())
        self.assertEqual(errors.getvalue().splitlines(),
                         [f"detached_runs: could not finish old run results in {runs}: {error}"])

    def test_replace_takes_the_number_that_the_start_message_shows(self) -> None:
        with (patch.dict(os.environ, {"CODEX_THREAD_ID": THREAD_ONE}), self.supervisor_spawns() as spawn,
              contextlib.redirect_stdout(io.StringIO()) as output):
            self.assertEqual(detached_runs.main(["start", "--", "fixture-command"]), 0)
        # The person copies the word after "run" in the start message.
        said, number, *_ = output.getvalue().split()
        self.assertEqual(said, "run")
        record = Path(cast(list[str], spawn.call_args.args[0])[1])
        scope = detached_runs._command_scope_unit("other", record.stem)  # pyright: ignore[reportPrivateUsage]

        with AdmissionFixture() as fixture:
            place_rules(fixture)
            old_run, new_run = fixture.run_owner(), fixture.run_owner()
            old = unit_request(fixture, old_run)
            _ = (fixture.proc.path / str(old_run.pid) / "cgroup").write_text(
                f"0::/builds.slice/builds-detached.slice/{scope.slice}/{scope.unit}\n")
            wait_in_line(fixture, old)
            fixture.clock.advance(10)
            new = unit_request(fixture, new_run)
            named = admission_client.replacement_run(number)
            wait_in_line(fixture, replace(new, identity=replace(new.identity, replaces=(named,))))
            self.assertEqual(run_since(fixture, new_run), old.since)
            self.assertEqual(unit_place(fixture, old_run).replaced_by, new_run)
            self.assertIsInstance(fixture.server.handle_request(old)[0], wire.Refused)

    def assert_start_reports_the_run_when_prune_fails(self, error: Exception) -> None:
        def fail_prune(runs: Path) -> list[str]:
            spawn.assert_called_once()
            record, = runs.glob("*.json")
            saved = cast(detached_runs.RunRecord, json.loads(record.read_text()))
            self.assertEqual((saved["status"], saved["pid"]), ("running", 4321))
            raise error

        with (patch.dict(os.environ, {"CODEX_THREAD_ID": THREAD_ONE}),
              patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=4321)) as spawn,
              patch.object(detached_runs, "prune_finished", side_effect=fail_prune) as prune,
              contextlib.redirect_stdout(io.StringIO()) as output,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            code = detached_runs.main(["start", "--", "fixture-command"])

        self.assertEqual(code, 0)
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        record, = runs.glob("*.json")
        prune.assert_called_once_with(runs)
        self.assertIn(f"run {record.stem} started detached for {WORKER} (pid 4321,", output.getvalue())
        self.assertEqual(errors.getvalue().splitlines(), [f"detached_runs: could not prune finished runs in {runs}: {error}"])

    def test_start_refuses_systemd_run_without_a_scope_option(self) -> None:
        for command in (
            ["systemd-run", "--user", "--quiet", "--pipe", "--wait", "-p", "MemoryMax=4G", "true"],
            ["env", "/usr/bin/systemd-run", "--user", "--", "true", "--scope"],
            ["systemd-run", "--user", "true", "--scope"],
            ["systemd-run", "--description", "--scope", "true"],
            ["systemd-run", "--descript", "--scope", "--wait", "true"],
            ["systemd-run", "--scop", "true"],
            ["env", "-u", "X", "A=B", "systemd-run", "--wait", "true"],
            ["env", "-S", "systemd-run --wait true"],
            ["env", "-vu", "X", "systemd-run", "--wait", "true"],
            ["env", "--split-string=systemd-run --wait true"],
        ):
            with (self.subTest(command=command), self.supervisor_spawns() as popen,
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(detached_runs.main(["start", "--", *command]), 2)
                popen.assert_not_called()
                self.assertFalse((self.session / detached_runs.DETACHED_RUNS_DIR).exists())
                self.assertEqual(errors.getvalue().splitlines(), [
                    "detached_runs: Use systemd-run with --scope before the command. Use full option names.",
                ])

    def test_start_accepts_scope_plain_command_and_shell_text(self) -> None:
        for command in (
            ["systemd-run", "--quiet", "--scope", "true"],
            ["systemd-run", "--user", "--quiet", "--scope", "true"],
            ["systemd-run", "--quiet", "--scope", "--user", "true"],
            ["systemd-run", "--user", "--scope", "-q", "-p", "MemoryMax=2G", "--", "true"],
            ["env", "/usr/bin/systemd-run", "--scope", "true"],
            ["env", "-u", "X", "A=B", "systemd-run", "--scope", "true"],
            ["true"],
            ["printf", "%s", "/usr/bin/systemd-run"],
            ["env", "--unset", "X", "A=B", "printf", "%s", "/usr/bin/systemd-run"],
            ["env", "-i", "true"],
            ["sh", "-c", "systemd-run --user --wait true"],
            ["/bin/sh", "-c", "exec /usr/bin/systemd-run"],
        ):
            with self.subTest(command=command):
                popen, _ = self.start(command)
                popen.assert_called_once()
                arguments = cast(list[str], popen.call_args.args[0])
                path = Path(arguments[1])
                record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
                self.assertEqual(record["command"], command)
                path.unlink()

    def test_run_uses_the_start_folder_instead_of_the_staff_worktree(self) -> None:
        start_folder = self.root / "repair-checkout"
        start_folder.mkdir()
        result_file = self.root / "command-folder.txt"
        command = ["/bin/sh", "-c", 'printf "%s" "$(pwd -P)" > "$1"', "sh", str(result_file)]
        with contextlib.chdir(start_folder):
            supervisor, output = self.start(command)
        self.assertIn("started detached", output)
        records = list((self.session / detached_runs.DETACHED_RUNS_DIR).glob("*.json"))
        self.assertEqual(len(records), 1)
        with contextlib.chdir(cast(str, supervisor.call_args.kwargs["cwd"])):
            record = self.supervise(records[0])
        self.assertEqual(record.get("exit_code"), 0)
        self.assertEqual(result_file.read_text(), str(start_folder))

    def test_a_worker_starts_five_live_runs_of_the_same_command_on_the_same_files(self) -> None:
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        command = ["fixture", "check"]

        def launch(path: Path, *args: object) -> SimpleNamespace:
            del args
            return SimpleNamespace(pid=private_supervisor(self, path))

        with (patch.object(detached_runs, "_launch_supervisor", side_effect=launch),
              contextlib.redirect_stdout(io.StringIO())):
            for _ in range(5):
                self.assertEqual(detached_runs.main(["start", "--session-dir", str(self.session),
                                                     "--to", WORKER, "--", *command]), 0)
        live = detached_runs.live_runs(runs, WORKER, identity=self.worker_id)
        self.assertEqual(len({run["run_id"] for run in live}), 5)
        self.assertEqual([run["command"] for run in live], [command] * 5)

    def test_two_starts_with_the_same_random_part_keep_two_records(self) -> None:
        random = SimpleNamespace(token_hex=MagicMock(side_effect=["0000", "0000", "0001"]))
        with (patch.object(time, "strftime", return_value="20260101T000000"),
              patch.object(detached_runs, "secrets", random)):
            for name in ("first", "second"):
                popen, _ = self.start([name])
                popen.assert_called_once()
        records = [cast(detached_runs.RunRecord, json.loads(path.read_text()))
                   for path in sorted((self.session / detached_runs.DETACHED_RUNS_DIR).glob("*.json"))]
        self.assertEqual([record["command"] for record in records], [["first"], ["second"]])

    def test_start_deletes_a_finished_run_without_an_open_pass(self) -> None:
        paths = self.seat_runs(3)
        self.update_record(paths[0], status="finished", exit_code=0, finished_at=OLD_END)
        popen, _ = self.start(["new-check"])
        popen.assert_called_once()
        self.assertEqual(len(list(paths[0].parent.glob("*.json"))), 3)
        self.assertFalse(paths[0].exists())

    def finished_run(self, run_id: str, worker: str = WORKER, **fields: object) -> Path:
        """A finished record with its log and lock files. It ended before the keep age unless a field says otherwise."""
        path = self.record(["fixture", run_id]).replace(self.session / detached_runs.DETACHED_RUNS_DIR / f"{run_id}.json")
        self.update_record(path, **{"run_id": run_id, "worker": worker, "status": "finished", "exit_code": 0,
                                    "log": str(path.with_suffix(".log")), "finished_at": OLD_END, **fields})
        for name in (f"{run_id}.log", f"{run_id}.record.lock", f"{run_id}.finish-record.lock"):
            _ = (path.parent / name).write_text("output", encoding="utf-8")
        return path

    @contextlib.contextmanager
    def prune_before_run_lock(self, path: Path, lock: Path) -> Generator[None]:
        open_path = Path.open
        pruned = False

        def open_after_prune(target: Path, mode: str = "r", buffering: int = -1, encoding: str | None = None,
                             errors: str | None = None, newline: str | None = None) -> IO[str] | IO[bytes]:
            nonlocal pruned
            if target == lock and not pruned:
                pruned = True
                self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
            return cast(IO[str] | IO[bytes], open_path(target, mode, buffering, encoding, errors, newline))

        with patch.object(Path, "open", new=open_after_prune):
            yield
        self.assertTrue(pruned)

    def test_park_removes_claim_locks_opened_after_prune(self) -> None:
        path = self.finished_run("late-park")
        lock = path.with_name(f".{path.stem}.delivery.lock")
        with self.prune_before_run_lock(path, lock), detached_runs.guard_worker_park(self.session, (path.stem,)) as guarded:
            self.assertTrue(guarded)
        self.assertEqual(self.run_files(path.stem), [])

    def test_prune_cannot_replace_a_lock_after_the_cleaner_checks_its_inode(self) -> None:
        path = self.finished_run("prune-during-cleanup")
        lock = path.with_name(f"{path.stem}.scope-stop.lock")
        record_removed, resume_prune = Event(), Event()
        cleaner = current_thread()
        unlink = Path.unlink
        guard = LauncherHangGuard("prune during run lock cleanup")
        interleaved = False

        def interleave_prune(target: Path, missing_ok: bool = False) -> None:
            nonlocal interleaved
            if target == path:
                unlink(target, missing_ok=missing_ok)
                record_removed.set()
                self.assertTrue(resume_prune.wait(timeout=guard.remaining()))
                return
            if target != lock or current_thread() is not cleaner or interleaved:
                unlink(target, missing_ok=missing_ok)
                return
            interleaved = True
            resume_prune.set()
            self.assertEqual(pruned.result(timeout=guard.remaining()), [path.stem])
            with process_stop.run_file_lock(path, lock, blocking=False) as replacement:
                unlink(target, missing_ok=missing_ok)
                if replacement:
                    with process_stop.run_file_lock(path, lock, blocking=False) as third:
                        self.assertFalse(third, "Two openers hold different inodes for the same lock.")

        with ThreadPoolExecutor(max_workers=1) as executor, patch.object(Path, "unlink", new=interleave_prune):
            try:
                with process_stop.run_file_lock(path, lock):
                    pruned = executor.submit(detached_runs.prune_finished, path.parent)
                    self.assertTrue(record_removed.wait(timeout=guard.remaining()))
            finally:
                resume_prune.set()
        self.assertEqual(pruned.result(), [path.stem])
        self.assertTrue(interleaved)
        self.assertEqual(self.run_files(path.stem), [])

    def test_prune_leaves_a_held_lock_for_its_holder_to_remove(self) -> None:
        path = self.finished_run("prune-held-lock")
        lock = path.with_name(f"{path.stem}.finish-record.lock")
        with process_stop.run_file_lock(path, lock, create=False) as held:
            self.assertTrue(held)
            identity = lock.stat()
            self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
            self.assertEqual(self.run_files(path.stem), [lock.name])
            self.assertTrue(os.path.samestat(identity, lock.stat()))
        self.assertEqual(self.run_files(path.stem), [])

    def test_run_lock_cleans_up_when_prune_removes_the_record_during_release(self) -> None:
        path = self.finished_run("prune-during-release")
        lock = path.with_name(f"{path.stem}.finish-record.lock")
        exists = Path.exists
        pruned = False

        def prune_after_record_check(target: Path) -> bool:
            nonlocal pruned
            present = exists(target)
            if target == path and not pruned:
                pruned = True
                self.assertTrue(present)
                self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
                self.assertTrue(lock.is_file())
            return present

        with patch.object(Path, "exists", new=prune_after_record_check):
            with process_stop.run_file_lock(path, lock):
                self.assertTrue(path.is_file())
        self.assertTrue(pruned)
        self.assertEqual(self.run_files(path.stem), [])

    def set_pass(self, status: str, started_at: float) -> None:
        """Give the worker a pass in the run state."""
        write_text_atomic(self.session / unit_runs.STATE_FILE, json.dumps({
            "owner_staff_id": self.unit.id, "pass": {WORKER: {
                "launcher_command": ["private-launcher"],
                "instance_id": "pass-1", "worker_id": self.worker_id, "status": status, "started_at": started_at}}}))

    def run_files(self, run_id: str) -> list[str]:
        folder = self.session / detached_runs.DETACHED_RUNS_DIR
        return sorted(path.name for path in folder.iterdir() if path.name.lstrip(".").startswith(run_id + "."))

    def test_hold_stop_lookup_uses_requests_from_both_confirmed_records(self) -> None:
        path = self.record(["fixture command"])
        older, newer, staged = ("1" * 32, "2" * 32, "3" * 32)
        fallback = {"run_id": path.stem, "stop_reason": "Older hold.", "hold_stop_requests": [older]}
        write_text_atomic(path.with_suffix(".stop-confirmed"), json.dumps(fallback))
        self.update_record(path, stop_reason="Newer hold.", hold_stop_requests=[newer])
        write_text_atomic(path.with_suffix(".stop-staged"), json.dumps({**fallback, "hold_stop_requests": [staged]}))

        for request_id in (older, newer):
            with self.subTest(request_id=request_id):
                self.assertTrue(detached_run_record.confirms_hold_stop(path, path.stem, request_id))
        self.assertFalse(detached_run_record.confirms_hold_stop(path, path.stem, staged))
        self.assertFalse(detached_run_record.confirms_hold_stop(path, "different-run", older))

    def test_prune_keeps_a_director_run_until_its_age_limit_though_a_newer_run_started(self) -> None:
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        ended = datetime.now(timezone.utc)
        keep = conf.read("detached_runs").whole("finished_director_run_keep_seconds")
        recent = self.finished_run("director-recent", worker="director", staff_id="", started_at=1.0,
                                   finished_at=(ended - timedelta(seconds=60)).isoformat())
        unstamped = self.finished_run("director-unstamped", worker="director", staff_id="", started_at=2.0,
                                      finished_at=None)
        old = self.finished_run("director-old", worker="director", staff_id="", started_at=3.0,
                                finished_at=(ended - timedelta(seconds=keep + 60)).isoformat())
        _ = self.finished_run("director-new", worker="director", staff_id="", started_at=4.0, status="running")
        self.assertEqual(detached_runs.prune_finished(runs), [old.stem])
        self.assertEqual(self.run_files(old.stem), [])
        for kept in (recent, unstamped):
            self.assertEqual(self.run_files(kept.stem), [f"{kept.stem}.finish-record.lock", f"{kept.stem}.json",
                                                         f"{kept.stem}.log", f"{kept.stem}.record.lock"])
        # The record's last write stands in for an absent end time.
        stale = time.time() - keep - 60
        os.utime(unstamped, (stale, stale))
        self.assertEqual(detached_runs.prune_finished(runs), [unstamped.stem])

    def test_prune_waits_for_the_matching_stop_notice_acknowledgment(self) -> None:
        path = self.finished_run("stop-notice", staff_id="retired-worker", stop_notice_id="notice",
                                 run_stop_committed=True, stop_reason="fixture stop")
        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        detached_runs.acknowledge_stop_notice(path, "different-notice")
        self.assertEqual(detached_runs.prune_finished(path.parent), [])

        detached_runs.acknowledge_stop_notice(path, "notice")
        saved = worker_lifecycle.read_json_object(path)
        self.assertNotIn("stop_notice_id", saved)
        self.assertIs(saved["run_stop_committed"], True)
        self.assertEqual(saved["stop_reason"], "fixture stop")
        self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
        self.assertEqual(self.run_files(path.stem), [])

    def test_acknowledgment_retries_the_sync_when_the_notice_id_is_absent(self) -> None:
        path = self.finished_run("stop-notice", stop_notice_id="notice", run_stop_committed=True,
                                 stop_reason="fixture stop")
        with patch.object(atomic_file, "sync_folder", side_effect=OSError("fixture directory sync failed")) as sync:
            with self.assertRaises(atomic_file.AtomicDurabilityUnconfirmed):
                detached_runs.acknowledge_stop_notice(path, "notice")
            saved = path.read_bytes()
            self.assertNotIn("stop_notice_id", worker_lifecycle.read_json_object(path))
            with self.assertRaisesRegex(OSError, "fixture directory sync failed"):
                detached_runs.acknowledge_stop_notice(path, "notice")
            self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(sync.call_args_list, [call(path.parent), call(path.parent)])
        detached_runs.acknowledge_stop_notice(path, "notice")
        self.assertEqual(path.read_bytes(), saved)

    def test_a_start_deletes_the_owners_earlier_finished_runs(self) -> None:
        _ = self.record_worker("director", fixture_runtime_id("detached-prune-worker"))
        _ = self.finished_run("director-done", worker="director", staff_id="")
        _ = self.start(["new-check"], to="director")
        self.assertEqual(self.run_files("director-done"), [])

    def test_start_keeps_an_old_run_when_its_hold_stop_confirmation_cannot_be_copied(self) -> None:
        _ = self.record_worker("director", fixture_runtime_id("detached-hold-stop-worker"))
        request_id = "a" * 32
        path = self.finished_run("director-stopped", worker="director", staff_id="",
                                 exit_code=143, hold_stop_requests=[request_id])
        files = self.run_files(path.stem)
        hold_paths = {"BUILD_HOLD_DIR": str(self.root / "holders"),
                      "BUILD_HOLD_RELEASE_DIR": str(self.root / "release")}
        with patch.dict(os.environ, hold_paths):
            with (patch.object(shared_state_defaults, "write_stop_confirmation", side_effect=OSError("fixture copy failed")),
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                popen, output = self.start(["new-check"], to="director")
            popen.assert_called_once()
            self.assertIn("started detached for director", output)
            self.assertIn(f"kept {path}: could not copy hold stop confirmations: fixture copy failed", errors.getvalue())
            self.assertEqual(self.run_files(path.stem), files)
            self.assertFalse(shared_state_defaults.stop_confirmation_path(request_id).exists())
            self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
            self.assertEqual(self.run_files(path.stem), [])
            self.assertEqual(shared_state_defaults.read_stop_confirmation(request_id), "stopped")

    def test_start_finishes_a_run_with_a_gone_supervisor(self) -> None:
        self.set_pass("active", 0.0)  # The open pass keeps the ended run for its reader.
        paths = self.seat_runs(3)
        self.update_record(paths[0], pid=DEAD_PID)
        popen, _ = self.start(["new-check"])
        popen.assert_called_once()
        self.assertEqual(json.loads(paths[0].read_text())["status"], "finished")

    def test_start_and_reap_preserve_an_unpublished_record_under_the_start_lock(self) -> None:
        script = """
import fcntl
import sys
from types import SimpleNamespace
from unittest.mock import patch
from scripts.agents import detached_runs
flock = fcntl.flock
def lock(fd, operation):
    print('locking', flush=True)
    return flock(fd, operation)
with (patch.object(fcntl, 'flock', lock),
      patch.object(detached_runs, '_send_result'),
      patch.object(detached_runs, '_launch_start_cleanup'),
      patch.object(detached_runs, '_launch_supervisor', return_value=SimpleNamespace(pid=4321))):
    args = [sys.argv[1], '--session-dir', sys.argv[2]]
    if sys.argv[1] == 'start':
        args += ['--to', sys.argv[3], '--', 'new-check']
    code = detached_runs.main(args)
sys.exit(code)
"""
        for verb in ("start", "reap"):
            with self.subTest(verb=verb):
                path = self.live_run(["fixture", "publishing"])
                supervisor = cast(int, json.loads(path.read_text())["pid"])
                guard = LauncherHangGuard("reap during supervisor publication")
                with contextlib.ExitStack() as children, (path.parent / ".start.lock").open("a") as admission:
                    fcntl.flock(admission, fcntl.LOCK_EX)
                    try:
                        self.update_record(path, pid=0, started_at=time.time() - 600)
                        unpublished = path.read_bytes()
                        child = children.enter_context(subprocess.Popen(
                            [str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", script, verb, str(self.session), WORKER],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
                        assert child.stdout is not None
                        self.assertTrue(select.select([child.stdout], [], [], guard.remaining())[0])
                        self.assertEqual(child.stdout.readline(), "locking\n")
                        self.assertEqual(path.read_bytes(), unpublished)
                        self.update_record(path, pid=supervisor)
                    finally:
                        fcntl.flock(admission, fcntl.LOCK_UN)
                    output, errors = child.communicate(timeout=guard.remaining())
                self.assertEqual(child.returncode, 0, output + errors)
                self.assertEqual(json.loads(path.read_text())["status"], "running")
                added = set(path.parent.glob("*.json")) - {path}
                if verb == "start":
                    new_path, = added
                    self.assertEqual(worker_lifecycle.read_json_object(new_path)["command"], ["new-check"])
                    new_path.unlink()
                else:
                    self.assertEqual(added, set())

    def test_a_supervisor_publishes_its_pid_when_start_exits_before_its_pid_write(self) -> None:
        script = f"""
import os
import sys
from pathlib import Path
from unittest.mock import patch
from scripts.agents import detached_runs
write_record = detached_runs._write_record
def publish(path, record):
    if record['pid']:
        os._exit(99)
    write_record(path, record)
with patch.object(detached_runs, '_write_record', publish):
    detached_runs.main(sys.argv[1:])
"""
        command = """
import socket
import sys
with socket.socket(socket.AF_UNIX) as connection:
    connection.settimeout(float(sys.argv[2]))
    connection.connect(sys.argv[1])
    connection.sendall(b'ready')
    connection.recv(1)
sys.exit(1)
"""
        guard = LauncherHangGuard("supervisor publication after start exits")
        with short_socket_directory() as directory, socket.socket(socket.AF_UNIX) as listener:
            address = str(Path(directory) / "ready.sock")
            listener.bind(address)
            listener.listen()
            listener.settimeout(guard.remaining())
            started = subprocess.run(
                [str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", script, "start", "--session-dir", str(self.session), "--to", WORKER,
                 "--done-message-file", str(self.root / "unused-done-message"), "--", sys.executable,
                 "-c", command, address, str(guard.remaining())],
                capture_output=True, text=True, timeout=guard.remaining(), check=False)
            self.assertEqual(started.returncode, 99, started.stdout + started.stderr)
            connection = listener.accept()[0]
            with connection:
                connection.settimeout(guard.remaining())
                self.assertEqual(connection.recv(5), b"ready")
                paths = list((self.session / detached_runs.DETACHED_RUNS_DIR).glob("*.json"))
                self.assertEqual(len(paths), 1)
                record = cast(detached_runs.RunRecord, json.loads(paths[0].read_text()))
                self.assertGreater(record["pid"], 0)
                self.assertTrue(detached_run_process.supervises(record["pid"], paths[0]))
                supervisor = os.pidfd_open(record["pid"])
                try:
                    connection.sendall(b"x")
                    self.assertTrue(select.select([supervisor], [], [], guard.remaining())[0])
                finally:
                    os.close(supervisor)
            wait_until(lambda: not paths[0].with_suffix(".command-active").exists(), paths[0].parent)

    def test_another_command_seat_or_folder_starts_a_new_run(self) -> None:
        command = ["bash", "verify.sh", "lint", "hana"]
        _ = self.live_run(command)
        _ = self.record_worker("unit-review", fixture_runtime_id("detached-run-other-reviewer"))
        for other_command, seat in ((["bash", "verify.sh", "check", "hana"], WORKER), (command, "unit-review")):
            popen, _ = self.start(other_command, seat)
            popen.assert_called_once()
        owner = staff.by_id(self.unit.id)
        assert owner is not None
        _ = staff.set_worktree(owner.id, staff.PresentWorktree("natedev", self.root), expected=owner.worktree)
        popen, _ = self.start(command)
        popen.assert_called_once()

    def test_a_run_whose_supervisor_is_dead_or_another_process_starts_a_new_run(self) -> None:
        command = ["bash", "verify.sh", "lint", "hana"]
        for pid in (DEAD_PID, os.getpid()):
            _ = self.live_run(command, pid)
            popen, _ = self.start(command)
            popen.assert_called_once()

    # On 2026-10-22 a unit stopped 23 queued runs by their process group: a supervisor that dies
    # delivers nothing, and its worker waits for a result that never comes.
    def test_a_start_ends_a_run_whose_supervisor_is_gone_with_a_failure_result(self) -> None:
        self.set_pass("active", 0.0)  # The open pass keeps the ended run for its reader.
        path = self.record(["bash", "verify.sh", "test", "hana"])
        self.update_record(path, pid=DEAD_PID)
        legacy = path.with_name("legacy.json")
        legacy_record = cast(dict[str, object], json.loads(path.read_text()))
        del legacy_record["director_dir"]
        legacy_record["run_id"] = legacy.stem
        write_text_atomic(legacy, json.dumps(legacy_record))
        with (patch.object(turn_end, "run_finished") as complete,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            popen, _ = self.start(["bash", "verify.sh", "lint", "hana"])
        complete.assert_not_called()
        lines = errors.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(str(legacy), lines[0])
        self.assertEqual(cast(object, json.loads(legacy.read_text())), legacy_record)
        popen.assert_called_once()
        record = cast(detached_runs.RunRecord, json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual((record["status"], record.get("ended"), record.get("exit_code")),
                         ("finished", "supervisor gone", None))
        messages = cast(list[str], self.pending()["messages"])
        self.assertEqual(len(messages), 1)
        self.assertIn("Run ended with no result: verify.sh check\nResult: FAIL (no exit status)", messages[0])
        self.assertIn("Start the run again", messages[0])
        # The new run's supervisor is a mock; drop it, then a second pass finds nothing to end.
        for started in path.parent.glob("*.json"):
            if started != path:
                started.unlink()
        self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
        self.assertEqual(len(cast(list[str], self.pending()["messages"])), 1)

    def test_a_supervisor_for_a_different_record_is_not_trusted(self) -> None:
        path = self.live_run(["echo", "x"])
        original = cast(detached_runs.RunRecord, json.loads(path.read_text()))
        self.assertTrue(detached_run_process.supervises(original["pid"], path))
        another = path.with_name("another.json")
        _ = another.write_text(path.read_text())
        self.assertFalse(detached_run_process.supervises(original["pid"], another))
        self.assertFalse(detached_run_process.supervises(os.getpid(), path))
        alias = self.root / "record-alias.json"
        alias.symlink_to(path)
        for recorded in (alias, Path(os.path.relpath(path))):
            with self.subTest(recorded=recorded):
                with patch.object(detached_run_process, "process_args",
                                  return_value=["python", "detached_runs.py", "supervise", str(recorded)]):
                    self.assertTrue(detached_run_process.supervises(4321, path))
        command = ["assign.py", "impl", "prompt with spaces"]
        for arguments, matches in ((["python", "/fixture/assign.py", *command[1:]], True),
                                   ([], False),
                                   (["python", "/fixture/other.py", *command[1:]], False),
                                   (["python", "/fixture/assign.py", "review", command[2]], False)):
            with self.subTest(arguments=arguments):
                with patch.object(detached_run_process, "process_args", return_value=arguments):
                    self.assertEqual(detached_run_process.runs_command(4321, command), matches)
        for argument in ("prompt with spaces", "prompt  with  spaces"):
            with self.subTest(argument=argument):
                output = subprocess.CompletedProcess(["ps"], 0, f"python /fixture/assign.py impl {argument}\n", "")
                with (patch.object(Path, "exists", return_value=False),
                      patch.object(subprocess, "run", return_value=output)):
                    self.assertTrue(detached_run_process.runs_command(4321, ["assign.py", "impl", argument]))
        record = self.root / "run folder/r1.json"
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "process_check_seconds=7\n")
        for tail, matches in (("", True), (" backup.json", False)):
            with self.subTest(tail=tail):
                output = subprocess.CompletedProcess(["ps"], 0, f"python detached_runs.py supervise {record}{tail}\n", "")
                with (patch.object(Path, "exists", return_value=False),
                      patch.object(subprocess, "run", return_value=output) as ps):
                    self.assertEqual(detached_run_process.supervises(4321, record), matches)
                ps.assert_called_once_with(["ps", "-p", "4321", "-o", "args="],
                                           capture_output=True, text=True, check=False, timeout=7)

    def test_empty_arguments_keep_only_a_live_process_possibly_live(self) -> None:
        record = self.root / "r1.json"
        # A process shows empty arguments while its exec is in progress.
        with patch.object(detached_run_process, "_proc_args", return_value=[""]):
            self.assertEqual(detached_run_process.supervisor_match(os.getpid(), record),
                             detached_run_process.ProcessArgumentsUnavailable())
            self.assertTrue(detached_run_process.supervises(os.getpid(), record))
        child = subprocess.Popen(["true"])
        _ = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        try:
            self.assertIsInstance(detached_run_process.process_args(child.pid), detached_run_process.ProcessAbsent)
            self.assertFalse(detached_run_process.supervises(child.pid, record))
        finally:
            _ = child.wait()
        self.assertIsInstance(detached_run_process.process_args(child.pid), detached_run_process.ProcessAbsent)
        # A dead supervisor's pid can go to a kernel thread, which always has empty arguments.
        for name, flags, expected in (("kthreadd", 0x208040, detached_run_process.ProcessAbsent),
                                      ("python3", 0x400100, detached_run_process.ProcessArgumentsUnavailable)):
            with self.subTest(name=name):
                process = self.root / "proc" / name
                process.mkdir(parents=True)
                _ = (process / "stat").write_text(f"4321 ({name}) S 0 0 0 0 -1 {flags} 0 0 0 0 0 4783 0\n")
                self.assertIsInstance(detached_run_process._empty_arguments(process), expected)  # pyright: ignore[reportPrivateUsage]

    def test_a_live_supervisor_is_not_ended(self) -> None:
        path = self.live_run(["bash", "verify.sh", "check"])
        self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "running")

    def test_unit_gate_activity_checks_the_command_and_owner(self) -> None:
        command = ["scripts/lib/py", "scripts/production/gate.py", "--affected"]
        copied = ["scripts/lib/py", "scripts/copies/copies.py", "run", "--repo", ".", "--", *command]
        unit_id = self.unit.id
        started = datetime.fromisoformat(OLD_END).timestamp()
        path = self.record(copied, run_id=f"gate@{unit_id}")
        self.update_record(path, staff_id=unit_id, started_at=started, command_pid=DEAD_PID, command_group=DEAD_PID)
        other_unit = fixture_member("unit", name="other-unit", parent=self.unit.parent)
        worker = fixture_member("worker", name="impl1", parent=other_unit.id)
        other_worker = self.record(command, run_id=f"worker@{worker.id}")
        self.update_record(other_worker, staff_id=worker.id, command_pid=DEAD_PID, command_group=DEAD_PID)
        other_command = self.record(["echo", command[1]], run_id=f"other-command@{unit_id}")
        self.update_record(other_command, staff_id=unit_id, command_pid=DEAD_PID, command_group=DEAD_PID)
        with (patch.object(detached_runs, "director_run_folder", return_value=self.session) as folder,
              patch.object(worker_panes, "parent_run_index", return_value={})):
            for argv in (command, copied):
                with self.subTest(argv=argv):
                    self.update_record(path, command=argv)
                    os.utime(path, (started, started))
                    with patch.object(detached_runs, "_group_is_live", return_value=True) as group:
                        self.assertEqual(detached_runs.unit_gate_activity(unit_id), detached_runs.GateActivity(live=True))
                        group.assert_called_once()
                    with (patch.object(detached_runs, "_group_is_live", return_value=False) as group,
                          patch.object(detached_runs, "_supervisor_alive", return_value=True)):
                        self.assertEqual(detached_runs.unit_gate_activity(unit_id),
                                         detached_runs.GateActivity(finished_at=started))
                        group.assert_called_once()
            finished = datetime.fromisoformat(OLD_END) + timedelta(minutes=1)
            for exit_code in (0, 1):
                with self.subTest(exit_code=exit_code):
                    self.update_record(path, status="finished", exit_code=exit_code,
                                       finished_at=finished.isoformat(timespec="microseconds"))
                    self.assertEqual(detached_runs.unit_gate_activity(unit_id),
                                     detached_runs.GateActivity(finished_at=finished.timestamp()))
        folder.assert_called_with(unit_id)

    def test_unit_gate_activity_includes_the_workers_linked_dispatch(self) -> None:
        command = ["scripts/lib/py", "scripts/production/gate.py", "--affected"]
        path = self.record(command, run_id=f"worker-gate@{self.worker_id}")
        dispatch = self.root / "linked-dispatch"
        runs = dispatch / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir(parents=True)
        state = dispatch / unit_runs.STATE_FILE
        _ = state.write_text(json.dumps({unit_runs.OWNER_FIELD: self.unit.id}))
        link = staff.record_path().parent / "dispatches" / self.worker_id
        link.parent.mkdir(exist_ok=True)
        link.symlink_to(state)
        path = path.rename(runs / path.name)
        self.update_record(path, session_dir=str(dispatch), director_dir=str(dispatch), log=str(path.with_suffix(".log")),
                           command_pid=DEAD_PID, command_group=DEAD_PID)
        with (patch.object(detached_runs, "director_run_folder", return_value=self.session),
              patch.object(worker_panes, "parent_run_index", return_value={}),
              patch.object(detached_runs, "_group_is_live", return_value=True) as group):
            self.assertEqual(detached_runs.unit_gate_activity(self.unit.id), detached_runs.GateActivity(live=True))
            group.assert_called_once()

    def test_unit_gate_activity_recognizes_a_systemd_scope_wrapper(self) -> None:
        gate = ["scripts/lib/py", "scripts/production/gate.py", "--affected"]
        copied = ["scripts/lib/py", "scripts/copies/copies.py", "run", "--repo", ".", "--", *gate]
        scope = ["/usr/bin/systemd-run", "--user", "--scope", "--collect"]
        unit_id = self.unit.id
        path = self.record([*scope, *gate], run_id=f"scope-gate@{unit_id}")
        self.update_record(path, staff_id=unit_id, command_pid=DEAD_PID, command_group=DEAD_PID)
        with (patch.object(detached_runs, "director_run_folder", return_value=self.session),
              patch.object(worker_panes, "parent_run_index", return_value={})):
            for command in (
                [*scope, *gate],
                [*scope, "--", *gate],
                [*scope, "-qp", "MemoryMax=4G", "--description", "Run tests", *gate],
                ["env", "MODE=fixture", *scope, "--property=MemoryMax=4G", *copied],
            ):
                with self.subTest(command=command):
                    self.update_record(path, command=command)
                    with patch.object(detached_runs, "_group_is_live", return_value=True) as group:
                        self.assertEqual(detached_runs.unit_gate_activity(unit_id), detached_runs.GateActivity(live=True))
                        group.assert_called_once()
            self.update_record(path, command=[*scope, "echo", "--", *gate])
            self.assertEqual(detached_runs.unit_gate_activity(unit_id), detached_runs.GateActivity())

    def test_unit_gate_activity_uses_the_latest_gate_end(self) -> None:
        gate = ["scripts/lib/py", "scripts/production/gate.py", "--affected"]
        unit_id = self.unit.id
        started = datetime.fromisoformat(OLD_END)
        stamped_end = started + timedelta(minutes=1)
        log_end = (stamped_end + timedelta(minutes=1)).timestamp()
        stamped = self.record(gate, run_id=f"stamped-gate@{unit_id}")
        self.update_record(stamped, staff_id=unit_id, started_at=started.timestamp(), status="finished",
                           finished_at=stamped_end.isoformat(timespec="microseconds"))
        dead = self.record(gate, run_id=f"dead-gate@{unit_id}")
        log = dead.with_name("custom.log")
        _ = log.write_text("Gate output\n")
        os.utime(log, (log_end, log_end))
        self.update_record(dead, staff_id=unit_id, started_at=started.timestamp(), log=str(log),
                           command_pid=DEAD_PID, command_group=DEAD_PID)
        os.utime(dead, (started.timestamp(), started.timestamp()))
        with (patch.object(detached_runs, "director_run_folder", return_value=self.session),
              patch.object(worker_panes, "parent_run_index", return_value={}),
              patch.object(detached_runs, "_group_is_live", return_value=True) as group):
            self.assertEqual(detached_runs.unit_gate_activity(unit_id),
                             detached_runs.GateActivity(live=True, finished_at=stamped_end.timestamp()))
            group.return_value = False
            self.assertEqual(detached_runs.unit_gate_activity(unit_id), detached_runs.GateActivity(finished_at=log_end))
            log.unlink()
            self.assertEqual(detached_runs.unit_gate_activity(unit_id),
                             detached_runs.GateActivity(finished_at=stamped_end.timestamp()))

    def test_unit_gate_activity_counts_detached_verify(self) -> None:
        command = ["bash", str(Path.home() / ".claude/scripts/direct/verify.sh"), "lint", "hana"]
        path = self.record(command)
        self.update_record(path, command_pid=DEAD_PID, command_group=DEAD_PID)
        with (patch.object(detached_runs, "director_run_folder", return_value=self.session),
              patch.object(worker_panes, "parent_run_index", return_value={}),
              patch.object(detached_runs, "_group_is_live", return_value=True)):
            self.assertEqual(detached_runs.unit_gate_activity(self.unit.id), detached_runs.GateActivity(live=True))

    def test_unit_gate_activity_handles_end_time_stat_errors(self) -> None:
        path = self.record(["scripts/lib/py", "scripts/production/gate.py", "--affected"])
        self.update_record(path, status="finished", log=str(path / "output.log"))
        finished = datetime.fromisoformat(OLD_END).timestamp()
        os.utime(path, (finished, finished))
        real_stat = Path.stat

        def stat(target: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if target == path:
                raise PermissionError("cannot read the run record time")
            return real_stat(target, follow_symlinks=follow_symlinks)

        with (patch.object(detached_runs, "director_run_folder", return_value=self.session),
              patch.object(worker_panes, "parent_run_index", return_value={})):
            self.assertEqual(detached_runs.unit_gate_activity(self.unit.id),
                             detached_runs.GateActivity(finished_at=finished))
            with patch.object(Path, "stat", stat):
                self.assertEqual(detached_runs.unit_gate_activity(self.unit.id), detached_runs.GateActivity())

    def test_failed_ps_does_not_reap_a_run(self) -> None:
        absent = subprocess.CompletedProcess(["ps"], 1, "", "")
        exists = Path.exists

        def exists_without_proc(file: Path) -> bool:
            return file != Path("/proc/self") and exists(file)

        failures = (subprocess.CompletedProcess(["ps"], 1, "", "ps: fixture failure"),
                    subprocess.CompletedProcess(["ps"], 2, "", ""), OSError("ps could not start"),
                    subprocess.CompletedProcess(["ps"], 0, "(python3.13)\n", ""),
                    subprocess.CompletedProcess(["ps"], 0, "(py(test))\n", ""))
        with patch.object(Path, "exists", exists_without_proc):
            for failure in failures:
                path = self.finished_run("active", status="running", pid=DEAD_PID,
                                         command_pid=0, command_group=0)
                saved = path.read_bytes()
                with self.subTest(failure=failure):
                    with patch.object(subprocess, "run", side_effect=[failure]):
                        self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
                        self.assertEqual(path.read_bytes(), saved)
                    with patch.object(subprocess, "run", return_value=absent):
                        self.assertEqual(detached_runs.reap_orphans(str(self.session)), [path.stem])

    def test_start_exits_3_for_a_caller_without_a_registered_worker(self) -> None:
        popen = MagicMock(return_value=SimpleNamespace(pid=4321))
        for environment in ({"CODEX_THREAD_ID": "thread-unknown"}, {"CODEX_THREAD_ID": ""}):
            with patch.dict(os.environ, environment), patch.object(subprocess, "Popen", popen):
                self.assertEqual(detached_runs.main(["start", "--", "true"]), detached_runs.NOT_A_DETACHED_WORKER)
        _ = staff.retire(self.worker_id)
        with patch.dict(os.environ, {"CODEX_THREAD_ID": THREAD_ONE}), patch.object(subprocess, "Popen", popen):
            self.assertEqual(detached_runs.main(["start", "--", "true"]), detached_runs.NOT_A_DETACHED_WORKER)
        popen.assert_not_called()

    # Criterion 2: the result is held for the seat, then the record is marked finished.

    def test_scope_prefix_needs_a_user_manager_and_honours_the_off_switch(self) -> None:
        runtime = Path(self.stack.enter_context(short_socket_directory())) / "runtime"
        (runtime / "systemd").mkdir(parents=True)
        log = self.root / "r1.log"
        on = {"XDG_RUNTIME_DIR": str(runtime)}
        with patch("shutil.which", return_value="/bin/systemd-run"):
            self.assertEqual(detached_runs.scope_prefix(log, on), [])
            with socket.socket(socket.AF_UNIX) as manager:
                manager.bind(str(runtime / "systemd" / "private"))
                prefix = detached_runs.scope_prefix(log, on)
                self.assertEqual(detached_runs.scope_prefix(log, {**on, "BUILDLOG_SCOPE": "0"}), [])
        self.assertEqual(prefix[:2], ["systemd-run", "--user"])
        self.assertIn("--slice=builds-detached-r1.slice", prefix)
        self.assertIn("--unit=detached-detect-r1.scope", prefix)
        self.assertEqual(prefix[-7:], [sys.executable, "-IS", "-c", detached_runs.SCOPE_SCRIPT,
                                      str(Path(__file__).resolve().parents[2]),
                                      "builds-detached-r1.slice", "detached-detect-r1.scope"])
        with patch("shutil.which", return_value=None):
            self.assertEqual(detached_runs.scope_prefix(log, on), [])

    def test_only_queue_entry_points_skip_the_command_limit(self) -> None:
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "command.memory_max_gib=8\n")
        scripts = Path(__file__).resolve().parents[1]
        python = str(scripts / "lib/py")
        verify = str(scripts / "direct/verify.sh")
        copies = str(scripts / "copies/copies.py")
        hand = str(scripts / "production/hand_made.py")
        limit = 8 << 30
        legacy = detached_run_record.read_detached_record(self.record(["true"]))
        with patch.object(process_stop, "user_scope_available", return_value=True):
            self.assertIs(detached_runs.command_scope(legacy, {}), detached_runs.UnrestrictedCommand.QUEUE_SCOPE)
        with patch.object(process_stop, "user_scope_available", return_value=False):
            self.assertIs(detached_runs.command_scope(legacy, {}), detached_runs.UnrestrictedCommand.NO_SCOPE)
        for command, expected in (
            (["bash", verify, "check"], 0),
            ([python, copies, "run", "--", "true"], 0),
            (["python3", copies, "run"], 0),
            (["/usr/bin/python3.13", hand], 0),
            (["python3", copies, "list"], limit),
            ([python, hand, "--why", "fixture", "--", "true"], 0),
            (["bash", str(self.root / "verify.sh")], limit),
            ([python, str(self.root / "copies.py"), "run"], limit),
            ([python, str(self.root / "hand_made.py")], limit),
            (["bash", "-c", f"bash {verify} check"], limit),
            ([python, copies, "list"], limit),
            (["systemd-run", "--scope", "-p", "MemoryMax=2G", "--", "true"], 2 << 30),
            (["systemd-run", "--scope", "--property=MemoryMax=16G", "true"], limit),
        ):
            with self.subTest(command=command), patch.object(process_stop, "user_scope_available", return_value=True):
                maximum = detached_runs.command_memory_max(command)
                self.assertEqual(maximum, expected)
                path = self.record(command)
                self.update_record(path, command_memory_max=maximum)
                policy = detached_runs.command_scope(detached_run_record.read_detached_record(path), {})
                prefix = detached_runs.scope_prefix(self.root / "test.log", policy)
                properties = [word for word in prefix if word.startswith("--property=")]
                self.assertEqual(properties, [f"--property=MemoryMax={expected}", "--property=MemorySwapMax=0",
                                              "--property=OOMPolicy=kill"] if expected else [])

        for options, expected in (
            (["--description", "--"], limit),
            (["--description", "MemoryMax=2"], limit),
            (["--property=MemoryMax=3G"], 3 << 30),
            (["--property", "MemoryMax=1.5M"], 1536 << 10),
            (["-p", "MemoryMax=128K"], 128 << 10),
            (["-pMemoryMax=512"], 512),
            (["-qpMemoryMax=2.5G"], 5 << 29),
            (["-pMemoryMax=0.001953125T"], 2 << 30),
            (["-pMemoryMax=1G", "-pMemoryMax=4G"], 4 << 30),
            (["-pMemoryMax=1G", "-pMemoryMax=infinity"], limit),
            (["-pMemoryMax=25%"], limit),
            (["-pMemoryMax=wrong"], limit),
        ):
            for separator in ([], ["--"]):
                with self.subTest(options=options, separator=separator):
                    command = ["systemd-run", "--scope", *options, *separator, "true", "-pMemoryMax=1"]
                    path = self.record(command)
                    record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
                    record["command_memory_max"] = detached_runs.command_memory_max(command)
                    self.assertEqual(detached_runs.command_to_exec(record, path, {}, ["outer"]),
                                     ["outer", "systemd-run", "--user", "--scope", "--slice-inherit", *options,
                                      f"--property=MemoryMax={expected}", "--property=MemorySwapMax=0",
                                      "--property=OOMPolicy=kill", *separator, "true", "-pMemoryMax=1"])

    def test_command_scope_stops_the_group_without_swap(self) -> None:
        environment = {**os.environ, "BUILDLOG_SCOPE": "1"}
        if not process_stop.user_scope_available(environment):
            self.skipTest("The host has no systemd user scope.")
        probe = """
from pathlib import Path
import os, subprocess, sys
group = Path('/sys/fs/cgroup' + Path('/proc/self/cgroup').read_text().split('::')[1].strip())
if sys.argv[1] == 'step':
    print('step parent', group.parent.name, flush=True)
else:
    pressure = bytearray(40 << 20)
print(*(group.joinpath('memory.' + name).read_text().strip()
        for name in ('max', 'swap.max', 'swap.current', 'oom.group')), flush=True)
if sys.argv[1] == 'queue':
    subprocess.run(['systemd-run', '--user', '--scope', '--collect', '-q',
                    '--slice=' + os.environ['DETACHED_RUN_SLICE'], '--', sys.executable,
                    '-IS', '-c', sys.argv[2], 'step'], check=True)
elif sys.argv[1] == 'over':
    subprocess.run([sys.executable, '-IS', '-c', 'data = bytearray(96 << 20)'])
    print('parent survived')
"""
        for mode in ("queue", "over", "wrapper"):
            with self.subTest(mode=mode):
                limit = (256 if mode == "queue" else 64) << 20
                command = [sys.executable, "-IS", "-c", probe, "queue" if mode == "queue" else "over", probe]
                if mode == "wrapper":
                    command = ["systemd-run", "--user", "--scope", "--collect", "-q",
                               "-p", "MemoryMax=infinity", "--", *command]
                path = self.record(command, run_id=f"memory{os.getpid()}{mode}")
                self.update_record(path, command_memory_max=limit, completion_after_slice_cleanup=True)
                record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
                log = Path(record["log"])
                prefix = detached_runs.scope_prefix(log, detached_runs.command_scope(record, environment))
                arguments = detached_runs.command_to_exec(record, path, environment, prefix)
                status = waiter_fixture.run_command(arguments, environment, log)
                output = log.read_text()
                self.assertEqual(finish(path, status), 0, output)
                saved = detached_run_record.read_detached_record(path)
                text = detached_result_input(path)
                self.assertIn(f"{limit} 0 0 1", output)
                self.assertNotIn("parent survived", output)
                if mode == "queue":
                    self.assertIn(f"step parent builds-detached-{path.stem}.slice", output)
                    self.assertIn("max max 0 0", output)
                    self.assertIn("Result: PASS (exit 0)", text)
                else:
                    self.assertEqual(status, 137, output)
                    self.assertIn("Result: FAIL (stopped at the memory limit of 0.0625 GiB)\n"
                                  + "A command that needs more memory goes through the build queue: /build:hand_made.", text)
                    self.assertNotIn("PASS", detached_runs.result_message(saved, detached_runs.CompletedCommand(0)))

    def test_limited_waiter_cannot_retry_the_workload_without_a_scope(self) -> None:
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "command.memory_max_gib=8\n")
        with patch.object(process_stop, "user_scope_available", return_value=True) as manager:
            marker = self.root / "workload"
            spawn, _ = self.start(["sh", "-c", f"echo workload > {marker}"])
        manager.assert_called_once()
        environment = cast(dict[str, str], spawn.call_args.kwargs["env"])
        scoped = environment["DETACHED_SCOPED_COMMAND"]
        self.assertIn("--property=MemoryMax=8589934592", scoped)
        self.assertIn("echo workload", scoped)
        direct = environment["DETACHED_WAIT_COMMAND"]
        self.assertNotIn("workload", direct)
        self.assertIn("exit 125", direct)
        refused = self.root / "refused"
        runner = self.root / "systemd-run"
        _ = runner.write_text('#!/bin/sh\necho refused > "$REFUSED"\nexit 1\n')
        runner.chmod(0o755)
        waiter = cast(list[str], spawn.call_args.args[0])
        path = Path(waiter[1])
        with ForkChildren() as pipes:
            _, report = pipes.pipe()
            release, admit = pipes.pipe()
            watch, done = pipes.pipe()
            _ = os.write(done, b"finish\n")
            _ = os.write(admit, b"go\n")
            environment.update(PATH=f"{self.root}:{os.environ['PATH']}", REFUSED=str(refused),
                               DETACHED_FINISH_COMMAND="true", DETACHED_WAIT_REPORT=str(report),
                               DETACHED_WAIT_RELEASE=str(release), DETACHED_WAIT_WATCH=str(watch),
                               DETACHED_WAIT_DONE=str(done))
            result = subprocess.run(waiter, env=environment, capture_output=True,
                                    pass_fds=(report, release, watch, done), timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(refused.exists())
        self.assertFalse(marker.exists())
        self.assertIn("cannot start the limited scope", path.with_suffix(".log").read_text())
        self.assertEqual(path.with_suffix(".exit").read_text(), "125\n")

    def test_memory_kill_overrides_a_successful_exit_and_done_file(self) -> None:
        hit = "oom 1\noom_group_kill 1\n"
        for case, counters in (
            ("queue", "oom 1\noom_kill 1\noom_group_kill 0\n"),
            ("host", "oom 0\noom_group_kill 1\n"),
            ("missing", ""), ("invalid", "oom invalid\noom_group_kill 1\n"),
            ("unreadable", hit), ("stopped", hit), ("late", hit), ("retry", hit),
            ("superseded", hit), ("cancelled", hit),
        ):
            for reap in (False, True):
                with self.subTest(case=case, reap=reap), contextlib.ExitStack() as stack:
                    name = f"{case}{int(reap)}"
                    status = {"superseded": 76, "cancelled": 77}.get(case, 0)
                    done = self.root / "done"
                    _ = done.write_text("Success")
                    path = self.record(["true"], run_id=name, done=str(done) if case in ("late", "retry") else "")
                    root = self.root / "groups"
                    group = root / "builds.slice/builds-detached.slice" / f"builds-detached-{name}.slice"
                    group.mkdir(parents=True)
                    def open_group(scope: process_stop.RunSliceIdentity) -> int:
                        return os.open(root / scope["path"].lstrip("/"), os.O_RDONLY)

                    _ = stack.enter_context(patch.object(process_stop, "_open_saved_slice", side_effect=open_group))
                    self.update_record(path, pid=DEAD_PID, command_memory_max=8 << 30,
                                       command_slice={"unit": group.name, "path": "/" + str(group.relative_to(root)),
                                                      "device": group.stat().st_dev, "inode": group.stat().st_ino},
                                       completion_after_slice_cleanup=True)
                    if case == "stopped":
                        self.update_record(path, stop_reason="user stop", run_stop_committed=True)
                    events = group / "memory.events"
                    if case == "unreadable":
                        events.mkdir()
                    elif case == "late":
                        _ = events.write_text("oom 0\noom_group_kill 0\n")
                    elif counters:
                        _ = events.write_text(counters)
                    _ = (group / "cgroup.events").write_text("populated 0\n")
                    if case == "late":
                        def end(*args: object) -> bool:
                            del args
                            _ = events.write_text(hit)
                            return True

                        method = "slice_has_ended" if reap else "slice_ends_by"
                        _ = stack.enter_context(patch.object(process_stop, method, side_effect=end))
                    if case == "retry":
                        end_slice = process_stop.slice_ends_by

                        def check_pending(scope: process_stop.RunSliceIdentity, deadline: float) -> bool:
                            context = detached_runs.resume_context_for_staff(path.parent, self.worker_id)
                            self.assertIn("saved exit 0", " ".join(context))
                            self.assertNotIn("PASS", " ".join(context))
                            return end_slice(scope, deadline)

                        with (patch.object(process_stop, "slice_ends_by", side_effect=check_pending) as pending,
                              patch.object(send, "queue_run_result", side_effect=OSError("disk full"))):
                            self.assertEqual(finish(path, 0), detached_runs.FINISH_RETRY)
                        pending.assert_called_once()
                        events.unlink()
                        context = detached_runs.resume_context_for_staff(path.parent, self.worker_id)
                        self.assertIn("saved exit 137", " ".join(context))
                        self.assertIn("FAIL (stopped at the memory limit of 8 GiB)", " ".join(context))
                    delivery = stack.enter_context(patch.object(send, "queue_run_result", wraps=send.queue_run_result))
                    with contextlib.redirect_stderr(io.StringIO()) as errors:
                        if reap:
                            _ = path.with_suffix(".exit").write_text(f"{status}\n")
                            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [name])
                        else:
                            self.assertEqual(finish(path, status), 0)
                    saved = detached_run_record.read_detached_record(path)
                    self.assertEqual(saved["status"], "finished")
                    delivery.assert_called_once()
                    text = cast(str, delivery.call_args.args[2])
                    if case in ("late", "retry", "superseded", "cancelled"):
                        self.assertEqual(saved.get("exit_code"), status or 137)
                        self.assertNotIn(detached_runs.SUPERSEDED_INSTRUCTION, text)
                        self.assertNotIn(detached_runs.TREE_CHANGED_INSTRUCTION, text)
                        self.assertIn("Result: FAIL (stopped at the memory limit of 8 GiB)\n"
                                      + "A command that needs more memory goes through the build queue: /build:hand_made.",
                                      text)
                    elif case == "stopped":
                        self.assertIn("Result: STOPPED", text)
                        self.assertNotIn("/build:hand_made", text)
                    else:
                        self.assertIn("Result: PASS (exit 0)", text)
                    self.assertEqual("cannot read memory.events" in errors.getvalue(),
                                     case in ("missing", "invalid", "unreadable"))

    def test_declared_test_kind_names_the_scope_and_stays_in_the_record(self) -> None:
        runtime = Path(self.stack.enter_context(short_socket_directory())) / "runtime"
        (runtime / "systemd").mkdir(parents=True)
        with self.supervisor_spawns(), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(detached_runs.main([
                "start", "--session-dir", str(self.session), "--to", WORKER,
                "--kind", "python-tests", "--", "env", "PYTHONPATH=.", "sh", "tests.sh",
            ]), 0)
        path, = (self.session / detached_runs.DETACHED_RUNS_DIR).glob("*.json")

        run_id, separator, staff_id = path.stem.partition("@")
        self.assertEqual((separator, staff_id), ("@", self.worker_id))
        self.assertNotIn("completion_after_slice_cleanup", worker_lifecycle.read_json_object(path))

        def run(command: list[str], _environment: dict[str, str], _log: Path) -> int:
            self.assertIn(f"--unit=detached-python-tests-{run_id}.scope", command)
            self.assertEqual(command[-4:], ["env", "PYTHONPATH=.", "sh", "tests.sh"])
            slice_name = "builds-detached-" + run_id.replace("-", "") + ".slice"
            self.assertIn(f"--slice={slice_name}", command)
            self.update_record(path, command_slice={"unit": slice_name,
                "path": f"/builds.slice/builds-detached.slice/{slice_name}", "device": 0, "inode": 1})
            return 0

        with (socket.socket(socket.AF_UNIX) as manager,
              patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(runtime), "BUILDLOG_SCOPE": "1"}),
              patch.object(process_stop, "CGROUP_ROOT", self.root / "cgroups"),
              patch("shutil.which", return_value="/bin/systemd-run"),
              patch.object(waiter_fixture, "run_command", side_effect=run)):
            manager.bind(str(runtime / "systemd" / "private"))
            record = self.supervise(path)
        self.assertEqual(record.get("kind"), "python-tests")

    def test_detached_slice_does_not_change_a_timer_service_launch(self) -> None:
        commands: list[tuple[str, ...]] = []

        def launch(command: Sequence[str]) -> int:
            commands.append(tuple(command))
            return 0

        argv = ["--in", "1min", "--", "--to", "fixture"]
        with patch.object(time, "time_ns", return_value=123):
            self.assertEqual(send_later.main(argv, runner=launch, system="Linux"), 0)
            with patch.dict(os.environ, {"DETACHED_RUN_SLICE": "builds-detached-r1.slice"}):
                self.assertEqual(send_later.main(argv, runner=launch, system="Linux"), 0)
        self.assertEqual(len(commands), 2)
        self.assertEqual(commands[0], commands[1])
        self.assertIn("--on-active=1min", commands[1])
        self.assertNotIn("--scope", commands[1])

    def test_scope_options_stop_at_the_child_command(self) -> None:
        prefix = ["env", "A=B", "systemd-run"]
        values = ["--unit", "fixture", "-p", "MemoryMax=2G", "--setenv", "A=B"]
        for options, expected in (
            (["--user", "--quiet", "--scope"], ["--user", "--quiet", "--scope", "--slice-inherit"]),
            (["--quiet", "--scope", "--user"], ["--quiet", "--scope", "--slice-inherit", "--user"]),
            ([*values, "--scope"], [*values, "--user", "--scope", "--slice-inherit"]),
            (["--description", "--user", "--scope"], ["--description", "--user", "--user", "--scope", "--slice-inherit"]),
            (["--scope", "--slice=custom.slice"], ["--user", "--scope", "--slice=custom.slice"]),
        ):
            with self.subTest(options=options):
                child = ["true", "--user", "--slice-inherit"]
                path = self.record([*prefix, *options, *child])
                record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
                self.assertEqual(detached_runs.command_to_exec(record, path, {}, ["outer"]),
                                 ["outer", *prefix, *expected, *child])

    def test_existing_slice_and_non_scope_commands_stay_unchanged(self) -> None:
        for options in (
            ["--user", "--scope", "--slice-inherit", "true"],
            ["--slice=custom.slice", "--scope", "--user", "true"],
            ["--user", "--slice", "custom.slice", "--scope", "true"],
            ["--wait", "true", "--scope"],
            ["--user", "--", "--scope"],
            ["--description", "--scope", "true"],
            ["-qp", "--scope", "true"],
        ):
            with self.subTest(options=options):
                command = ["systemd-run", *options]
                path = self.record(command)
                record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
                self.assertEqual(detached_runs.command_to_exec(record, path, {}, ["outer"]), ["outer", *command])

    def test_direct_scope_wrapper_inherits_the_run_slice(self) -> None:
        options = ["-p", "MemoryMax=2G", "--", "true"]
        for user in ([], ["--user"]):
            command = ["env", "A=B", "systemd-run", *user, "--scope", *options]
            path = self.record(command)
            with (patch.object(detached_runs, "scope_prefix", return_value=["fixture-scope"]),
                  patch.object(waiter_fixture, "run_command", return_value=0) as run):
                _ = self.supervise(path)
            run.assert_any_call(["fixture-scope", "env", "A=B", "systemd-run", "--user",
                                 "--scope", "--slice-inherit", *options], ANY, path.with_suffix(".log"))

    @unittest.skipUnless(process_stop.supported(), "pidfd stop needs Linux")
    def test_slice_stop_waits_for_nested_step_scopes(self) -> None:
        from scripts.lib import limit_stops

        # The Builds TERM grace ran out: one limit stop line names the slice.
        grace_stop = [call(limit_stops.ConfigLimit("shutdown", "stop_grace_seconds"), 2.0,
                           "run slice builds-detached-r1.slice still ran after SIGTERM")]
        for outcome in ("TERM", "KILL", "scan error", "resume", "EPERM", "still populated",
                        "natural", "cleanup interrupted", "waiter lost before finish", "unreadable", "missing", "replaced",
                        "Builds KILL", "gate at Builds freeze", "gate before Builds KILL",
                        "gate joins after the KILL check", "gate during Builds recovery", "hold already owns stop",
                        "gone controller folders"):
            with (self.subTest(outcome=outcome), tempfile.TemporaryDirectory(dir=self.root) as runtime,
                  patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}), contextlib.ExitStack() as descriptors,
                  patch.object(send, "STATE", Path(runtime) / "messages")):
                if outcome == "gone controller folders":
                    path, cgroups, events = self.record_populated_slice()
                    _ = events.write_text("populated 0\n")
                    self.update_record(path, pid=DEAD_PID, exit_code=0, slice_cleanup_pending=True,
                                       slice_leftovers=True, completion_after_slice_cleanup=True)
                    registry = Path(runtime) / "claude-gate-controllers" / events.parent.name
                    registry.mkdir(parents=True)
                    with tempfile.TemporaryDirectory(dir=self.root) as target_folder:
                        for name in ("first.controller", "second.controller"):
                            (registry / name).symlink_to(Path(target_folder) / name)
                    with (patch.object(process_stop, "CGROUP_ROOT", cgroups),
                          (path.parent / ".start.lock").open("a") as admission,
                          contextlib.redirect_stderr(io.StringIO())):
                        fcntl.flock(admission, fcntl.LOCK_EX)
                        reaped = detached_runs._reap_orphans_locked(path.parent)  # pyright: ignore[reportPrivateUsage]
                    self.assertEqual(reaped.run_ids, [path.stem])
                    self.assertEqual(list(reaped.pending_completions), [path])
                    saved = worker_lifecycle.read_json_object(path)
                    self.assertEqual(saved["status"], "finished")
                    self.assertEqual(saved["exit_code"], 0)
                    self.assertNotIn("slice_cleanup_pending", saved)
                    self.assertEqual(list(registry.glob("*.controller")), [])
                    continue
                path = self.record(["fixture command"])
                proc = self.root / f"proc-{outcome}"
                cgroups = self.root / f"cgroups-{outcome}"
                slice_name = "builds-detached-r1.slice"
                relative = f"/builds.slice/builds-detached.slice/{slice_name}"
                run_slice = cgroups / relative.lstrip("/")
                command_scope = run_slice / "detached-python-tests-r1.scope"
                command_scope.mkdir(parents=True)
                step = run_slice / "run-step.scope"
                step.mkdir()
                events = run_slice / "cgroup.events"
                kill = run_slice / "cgroup.kill"
                freezer = run_slice / "cgroup.freeze"
                _ = (run_slice / "cgroup.procs").write_text("")
                _ = (command_scope / "cgroup.procs").write_text("701\n")
                _ = (step / "cgroup.procs").write_text("702\n")
                _ = events.write_text("populated 1\n")
                _ = kill.write_text("0\n")
                _ = freezer.write_text("0\n")
                for pid, start, name in ((701, "11", command_scope.name), (702, "22", step.name)):
                    directory = proc / str(pid)
                    directory.mkdir(parents=True)
                    fields = ["S", "1", str(pid), str(pid), *(["0"] * 15), start]
                    _ = (directory / "stat").write_text(f"{pid} (test process) " + " ".join(fields))
                    _ = (directory / "cgroup").write_text(f"0::{relative}/{name}\n")
                    _ = (directory / "cmdline").write_bytes(b"python3\0-m\0unittest\0")
                step_command = proc / "702/cmdline"
                hold_request = "1" * 32
                self.update_record(path, kind="python-tests", command_pid=701, command_group=701,
                                   command_started="11", pane_dispatch_id="")
                root = Path(__file__).resolve().parents[2]
                setup = "\n".join(("import os, sys", "from pathlib import Path", f"sys.path.insert(0, {str(root)!r})",
                                   "from scripts.lib import process_stop", f"process_stop.PROC = Path({str(proc)!r})",
                                   f"process_stop.CGROUP_ROOT = Path({str(cgroups)!r})", "os.getpid = lambda: 701", ""))
                launch = subprocess.run(
                    [sys.executable, "-IS", "-c", setup + detached_runs.SCOPE_SCRIPT, str(root), slice_name,
                     command_scope.name, "printenv", "DETACHED_RUN_SLICE"],
                    env={**os.environ, "UNIT_DETACHED_RECORD": str(path)}, check=False, capture_output=True, timeout=2)
                self.assertEqual(launch.returncode, 0, launch.stderr)
                self.assertEqual(launch.stdout.decode().strip(), slice_name)
                published = worker_lifecycle.read_json_object(path)["command_slice"]
                self.assertEqual(published, {"unit": slice_name, "path": relative,
                                            "device": run_slice.stat().st_dev, "inode": run_slice.stat().st_ino})
                assert process_stop.is_slice_identity(published)
                # The command scope has ended. The sibling step still runs.
                (proc / "701" / "stat").unlink()
                (proc / "701" / "cgroup").unlink()
                _ = (command_scope / "cgroup.procs").write_text("")
                if outcome != "waiter lost before finish":
                    self.update_record(path, exit_code=143)
                if outcome == "scan error":
                    _ = (step / "cgroup.procs").write_text("unreadable\n")
                if outcome == "resume":
                    self.update_record(path, stop_reason="fixture stop", run_stop_committed=True)
                if outcome == "gate during Builds recovery":
                    self.update_record(path, stop_reason=detached_runs.BUILDS_STOP_REASON_PREFIX + 'fixture"',
                                       stop_pass_requested=True, pending_hold_stop_requests=[hold_request])
                    _ = step_command.write_bytes(b"python3\0/fixture/gate.py\0--affected\0")
                if outcome == "hold already owns stop":
                    self.update_record(path, stop_reason="fixture hold", stop_pass_requested=True,
                                       pending_hold_stop_requests=[hold_request])
                now = 0.0
                interrupted = False

                def open_pidfd(pid: int) -> int:
                    self.assertEqual(pid, 702)
                    read, write = os.pipe()
                    _ = descriptors.callback(os.close, write)
                    return read

                def send_signal(_descriptor: int, number: int) -> None:
                    nonlocal interrupted
                    if number == signal.SIGKILL:
                        self.assertIn(outcome, ("Builds KILL", "gate joins after the KILL check"))
                        self.assertEqual(freezer.read_text(), "1\n")
                        self.assertIn("frozen 1", events.read_text())
                        if outcome == "Builds KILL":
                            _ = events.write_text("populated 0\nfrozen 1\n")
                        return
                    self.assertEqual(number, signal.SIGTERM)
                    saved = worker_lifecycle.read_json_object(path)
                    self.assertNotIn("finished_at", saved)
                    if outcome in ("natural", "cleanup interrupted", "waiter lost before finish"):
                        self.assertEqual(saved["exit_code"], 0)
                        self.assertIs(saved["slice_cleanup_pending"], True)
                        self.assertIs(saved["slice_leftovers"], True)
                        self.assertNotIn("stop_reason", saved)
                    else:
                        self.assertEqual(saved["stop_reason"], "fixture stop")
                        self.assertIs(saved["run_stop_committed"], True)
                    if outcome == "cleanup interrupted" and not interrupted:
                        interrupted = True
                        raise SystemExit("fixture supervisor died during cleanup")
                    self.assertEqual(kill.read_text(), "0\n")
                    if outcome in ("Builds KILL", "gate before Builds KILL", "gate joins after the KILL check"):
                        self.assertEqual(freezer.read_text(), "1\n")
                        self.assertIn("frozen 1", events.read_text())
                    if outcome == "EPERM":
                        raise PermissionError("fixture denies TERM")
                    if outcome in ("natural", "TERM", "unreadable", "waiter lost before finish"):
                        _ = events.write_text("populated 0\n")

                def advance(_descriptor: int, seconds: float) -> None:
                    nonlocal now
                    now += seconds
                    with path.with_suffix(".record.lock").open("a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if outcome == "gate before Builds KILL":
                        self.assertEqual(freezer.read_text(), "0\n")
                        _ = step_command.write_bytes(b"python3\0/fixture/gate.py\0--affected\0")
                    if outcome in ("KILL", "scan error", "resume", "cleanup interrupted") and kill.read_text() == "1\n":
                        self.assertNotIn("finished_at", worker_lifecycle.read_json_object(path))
                        _ = events.write_text("populated 0\n")

                write = os.write
                kill_stat = kill.stat()
                freezer_stat = freezer.stat()

                def write_kill(descriptor: int, data: bytes) -> int:
                    identity = os.fstat(descriptor)
                    if os.path.samestat(identity, freezer_stat):
                        populated = events.read_text().splitlines()[0]
                        _ = events.write_text(f"{populated}\nfrozen {data.decode()}")
                        if data == b"1\n" and outcome == "gate at Builds freeze":
                            _ = step_command.write_bytes(b"python3\0/fixture/gate.py\0--affected\0")
                    if os.path.samestat(identity, kill_stat):
                        self.assertGreaterEqual(now, 2.0)
                        if outcome == "EPERM":
                            raise PermissionError("fixture denies KILL")
                    return write(descriptor, data)

                pread = os.pread
                events_stat = events.stat()
                kill_reads = 0

                def read_events(descriptor: int, size: int, offset: int) -> bytes:
                    nonlocal kill_reads
                    data = pread(descriptor, size, offset)
                    if (now >= 2.0 and b"frozen 1\n" in data
                            and os.path.samestat(os.fstat(descriptor), events_stat)):
                        kill_reads += 1
                        # Let a gate join after the last check of the frozen slice.
                        if kill_reads == 2:
                            late_gate = proc / "703"
                            late_gate.mkdir()
                            _ = (late_gate / "cmdline").write_bytes(b"python3\0/fixture/gate.py\0--affected\0")
                            _ = (step / "cgroup.procs").write_text("702\n703\n")
                    return data

                if outcome == "gate joins after the KILL check":
                    _ = descriptors.enter_context(patch.object(os, "pread", side_effect=read_events))
                with (patch.object(detached_run_process, "supervises", return_value=False),
                      patch.object(process_stop, "PROC", proc),
                      patch.object(process_stop, "CGROUP_ROOT", cgroups),
                      patch.object(process_stop, "release_slice"),
                      patch.object(detached_runs, "_scope_stop_graces", return_value=(2.0, 3.0)),
                      patch.object(limit_stops, "record") as limit_stop,
                      patch.object(time, "monotonic", side_effect=lambda: now),
                      patch.object(process_stop, "_wait_slice_event", side_effect=advance),
                      patch.object(os, "pidfd_open", side_effect=open_pidfd),
                      patch.object(signal, "pidfd_send_signal", side_effect=send_signal) as send_term,
                      patch.object(os, "write", side_effect=write_kill),
                      contextlib.redirect_stdout(io.StringIO()),
                      contextlib.redirect_stderr(io.StringIO()) as stderr):
                    if outcome == "hold already owns stop":
                        self.assertFalse(detached_runs.stop_command(path, "fixture stop", stop_notice_id="notice"))
                        saved = worker_lifecycle.read_json_object(path)
                        self.assertEqual(saved["stop_reason"], "fixture hold")
                        self.assertEqual(saved["pending_hold_stop_requests"], [hold_request])
                        self.assertNotIn("stop_notice_id", saved)
                        send_term.assert_not_called()
                        continue
                    if outcome == "gate joins after the KILL check":
                        with self.assertRaisesRegex(detached_runs.BuildsSliceProcessSurvived, "Still running after Kill: pid 703"):
                            _ = detached_runs.stop_command(path, "fixture stop", stop_notice_id="notice")
                        self.assertEqual(send_term.call_args_list,
                                         [call(ANY, signal.SIGTERM), call(ANY, signal.SIGKILL)])
                        self.assertEqual(limit_stop.call_args_list, grace_stop)
                        self.assertEqual(kill.read_text(), "0\n")
                        self.assertIn("703\n", (step / "cgroup.procs").read_text())
                        self.assertEqual(freezer.read_text(), "0\n")
                        self.assertNotIn("run_stop_committed", worker_lifecycle.read_json_object(path))
                        continue
                    if outcome in ("Builds KILL", "gate at Builds freeze", "gate before Builds KILL",
                                   "gate during Builds recovery"):
                        if outcome == "Builds KILL":
                            self.assertTrue(detached_runs.stop_command(path, "fixture stop", stop_notice_id="notice"))
                            self.assertEqual(send_term.call_args_list,
                                             [call(ANY, signal.SIGTERM), call(ANY, signal.SIGKILL)])
                            self.assertEqual(limit_stop.call_args_list, grace_stop)
                            self.assertEqual(kill.read_text(), "0\n")
                            self.assertTrue(process_stop.slice_has_ended(published))
                        elif outcome == "gate at Builds freeze":
                            self.assertEqual(step_command.read_bytes(), b"python3\0-m\0unittest\0")
                            with self.assertRaises(detached_runs.BuildsSliceStopRefused):
                                _ = detached_runs.stop_command(path, "fixture stop", stop_notice_id="notice")
                            send_term.assert_not_called()
                        elif outcome == "gate before Builds KILL":
                            with self.assertRaises(detached_runs.BuildsSliceStopRefused):
                                _ = detached_runs.stop_command(path, "fixture stop", stop_notice_id="notice")
                            send_term.assert_called_once_with(ANY, signal.SIGTERM)
                            # The TERM grace ran out before the freeze check refused the KILL.
                            limit_stop.assert_called_once()
                        else:
                            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
                            send_term.assert_not_called()
                        if outcome != "Builds KILL":
                            self.assertEqual(kill.read_text(), "0\n")
                            self.assertFalse(process_stop.slice_has_ended(published))
                            saved = worker_lifecycle.read_json_object(path)
                            self.assertEqual(saved["scope_error"], detached_runs.BUILDS_SLICE_STOP_REFUSAL)
                            self.assertIn("frozen 0\n", events.read_text())
                            if outcome == "gate during Builds recovery":
                                self.assertIs(saved["stop_pass_requested"], True)
                                self.assertEqual(saved["pending_hold_stop_requests"], [hold_request])
                                self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
                                _ = events.write_text("populated 0\n")
                                self.assertEqual(detached_runs.reap_orphans(str(self.session)), [path.stem])
                                finished = worker_lifecycle.read_json_object(path)
                                self.assertEqual(finished["status"], "finished")
                                self.assertEqual(finished["hold_stop_requests"], [hold_request])
                                self.assertNotIn("pending_hold_stop_requests", finished)
                                self.assertNotIn("stop_pass_requested", finished)
                                send_term.assert_not_called()
                            else:
                                self.assertNotIn("run_stop_committed", saved)
                        self.assertEqual(freezer.read_text(), "0\n")
                        continue
                    if outcome in ("missing", "replaced"):
                        _ = events.write_text("populated 0\n")
                        _ = run_slice.rename(run_slice.with_name(slice_name + ".old"))
                        if outcome == "missing":
                            self.assertTrue(process_stop.slice_has_ended(published))
                            self.assertFalse(detached_runs.stop_command(path, "fixture stop"))
                            self.assertNotIn("stop_reason", worker_lifecycle.read_json_object(path))
                        else:
                            run_slice.mkdir()
                            _ = events.write_text("populated 0\n")
                            with self.assertRaisesRegex(process_stop.SliceStopFailed, "the directory identity changed"):
                                _ = process_stop.slice_has_ended(published)
                        send_term.assert_not_called()
                        continue
                    if outcome == "waiter lost before finish":
                        self.update_record(path, pid=DEAD_PID, shell_waiter=True)
                        self.assertNotIn("slice_cleanup_pending", worker_lifecycle.read_json_object(path))
                        write_text_atomic(path.with_suffix(".exit"), "0\n")
                        self.assertEqual(detached_runs.reap_orphans(str(self.session)), [path.stem])
                        send_term.assert_called_once_with(ANY, signal.SIGTERM)
                        self.assertFalse(path.with_suffix(".exit").exists())
                        self.assertIn("the waiter ended before it finished the run", self.sent.pop())
                        continue
                    if outcome == "cleanup interrupted":
                        self.assertEqual(finish(path, 0), detached_runs.FINISH_RETRY)
                        saved = worker_lifecycle.read_json_object(path)
                        self.assertEqual(saved["status"], "running")
                        self.assertEqual(saved["exit_code"], 0)
                        self.assertIs(saved["slice_cleanup_pending"], True)
                        self.assertNotIn("scope_error", saved)
                        self.assertNotIn("finished_at", saved)
                        self.assertEqual(events.read_text(), "populated 1\n")
                        with patch.object(detached_run_process, "supervises", return_value=True):
                            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
                        self.assertEqual(send_term.call_count, 1)
                        self.assertEqual(detached_runs.reap_orphans(str(self.session)), [path.stem])
                        self.assertEqual(send_term.call_count, 2)
                        self.assertEqual(kill.read_text(), "1\n")
                        self.assertEqual(events.read_text(), "populated 0\n")
                        saved = worker_lifecycle.read_json_object(path)
                        self.assertEqual(saved["status"], "finished")
                        self.assertEqual(saved["exit_code"], 0)
                        self.assertTrue(saved["finished_at"])
                        self.assertNotIn("slice_cleanup_pending", saved)
                        self.assertIn("Result: PASS (exit 0)", self.sent.pop())
                        continue
                    if outcome in ("natural", "unreadable"):
                        if outcome == "unreadable":
                            events.unlink()
                        with patch.object(waiter_fixture, "run_command", return_value=0):
                            status = run_and_finish(path)
                        self.assertEqual(status, 0 if outcome == "natural" else detached_runs.FINISH_RETRY)
                        if outcome == "natural":
                            result = self.sent.pop()
                            self.assertIn("Result: PASS (exit 0)", result)
                            self.assertIn("Cleanup stopped the processes that remained in the run slice.", result)
                            self.assertTrue(worker_lifecycle.read_json_object(path)["finished_at"])
                        else:
                            self.assertEqual(path.with_suffix(".exit").read_text(), "0\n")
                            saved = worker_lifecycle.read_json_object(path)
                            self.assertEqual(saved["status"], "running")
                            self.assertEqual(saved["exit_code"], 0)
                            self.assertIs(saved["slice_cleanup_pending"], True)
                            self.assertNotIn("finished_at", saved)
                            self.assertIn("cannot read cgroup.events", stderr.getvalue())
                            self.assertNotIn("scope_error", saved)
                            self.assertEqual(self.sent, [])
                            send_term.assert_not_called()
                            _ = events.write_text("populated 1\n")
                            self.assertEqual(detached_runs.main(["stop", "--reason", "fixture stop", str(path)]), 0)
                            self.assertTrue(process_stop.slice_has_ended(published))
                            self.assertEqual(finish(path, 0), 0)
                            self.assertIn("Result: STOPPED (exit 0)", self.sent.pop())
                            self.assertTrue(worker_lifecycle.read_json_object(path)["finished_at"])
                        continue
                    args = ["stop", "--reason", "fixture stop", str(path)]
                    if outcome in ("TERM", "KILL", "scan error", "resume"):
                        if outcome == "resume":
                            with patch.object(detached_run_process, "supervises", return_value=True):
                                self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
                            self.assertEqual(kill.read_text(), "1\n")
                            self.assertTrue(process_stop.slice_has_ended(published))
                        else:
                            self.assertEqual(detached_runs.main(args), 0)
                        self.assertEqual(detached_runs.main(args), 0)
                        self.assertTrue(process_stop.slice_has_ended(published))
                        self.assertEqual(finish(path, 143), 0)
                        self.assertIn("Result: STOPPED (exit 143)", self.sent.pop())
                        self.assertTrue(worker_lifecycle.read_json_object(path)["finished_at"])
                    else:
                        self.assertEqual(detached_runs.main(args), 1)
                        detail = "cgroup.kill failed" if outcome == "EPERM" else "populated after KILL"
                        self.assertIn(detail, stderr.getvalue())
                        saved = worker_lifecycle.read_json_object(path)
                        self.assertEqual(saved["stop_reason"], "fixture stop")
                        self.assertIs(saved["run_stop_committed"], True)
                        self.assertNotIn("scope_error", saved)
                        self.assertNotIn("finished_at", saved)
                if outcome == "scan error":
                    send_term.assert_not_called()
                else:
                    send_term.assert_called_once_with(ANY, signal.SIGTERM)
                killed = outcome in ("KILL", "scan error", "resume", "still populated")
                self.assertEqual(kill.read_text(), "1\n" if killed else "0\n")

    # On 2026-11-29 natedev held 4862 empty run slices: no end path stopped the slice unit.
    @unittest.skipUnless(process_stop.supported(), "pidfd stop needs Linux")
    def test_each_end_path_releases_the_empty_run_slice(self) -> None:
        for end in ("pass", "failure", "stop", "lost client"):
            with self.subTest(end=end):
                shutil.rmtree(self.root / "cgroups", ignore_errors=True)
                path, cgroups, events = self.record_populated_slice()
                saved_slice = worker_lifecycle.read_json_object(path)["command_slice"]
                released: list[tuple[object, object, str]] = []

                def release(run_slice: process_stop.RunSliceIdentity) -> None:
                    released.append((run_slice, worker_lifecycle.read_json_object(path)["status"], events.read_text()))

                def end_slice(_slice: process_stop.RunSliceIdentity, _grace: float, _kill_grace: float) -> None:
                    _ = events.write_text("populated 0\n")

                with (patch.object(process_stop, "CGROUP_ROOT", cgroups),
                      patch.object(detached_run_process, "supervises", return_value=False),
                      patch.object(process_stop, "stop_slice", side_effect=end_slice),
                      patch.object(process_stop, "release_slice", side_effect=release)):
                    if end == "stop":
                        self.assertTrue(detached_runs.stop_command(path, "fixture stop"))
                        self.assertEqual(released, [])
                        self.assertEqual(finish(path, 143), 0)
                    else:
                        _ = events.write_text("populated 0\n")
                        if end == "lost client":
                            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [path.stem])
                        else:
                            with patch.object(waiter_fixture, "run_command", return_value=0 if end == "pass" else 1):
                                self.assertEqual(run_and_finish(path), 0)
                self.assertEqual(released, [(saved_slice, "finished", "populated 0\n")])
                self.sent.clear()

    @unittest.skipUnless(process_stop.supported(), "run slices need Linux")
    def test_start_retries_a_failed_slice_stop_after_the_run_files_move(self) -> None:
        record, cgroups, events = self.record_populated_slice()
        identity = worker_lifecycle.read_json_object(record)["command_slice"]
        assert process_stop.is_slice_identity(identity)
        _ = events.write_text("populated 0\n")
        index = self.root / "state/detached-runs/failed-slice-stops.json"
        systemctl = MagicMock(side_effect=[
            subprocess.CompletedProcess[str]([], 1, "", "fixture manager unavailable"),
            subprocess.CompletedProcess[str]([], 0, "", ""),
        ])
        stop = ["systemctl", "--user", "--no-block", "stop", "--", identity["unit"]]
        with (patch.object(process_stop, "CGROUP_ROOT", cgroups),
              patch.object(process_stop, "SYSTEM_CGROUP_ROOT", cgroups),
              patch.object(process_stop, "subprocess", SimpleNamespace(run=systemctl)),
              patch.object(waiter_fixture, "run_command", return_value=0),
              patch.object(detached_runs, "caller_from_environment", return_value=detached_runs.NotDetachedWorker()),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(self.supervise(record)["status"], "finished")
            systemctl.assert_called_once_with(stop, capture_output=True, text=True, check=False, env=ANY)
            self.assertIn("fixture manager unavailable", errors.getvalue())
            self.assertTrue(index.is_file(), "the failed stop must survive outside the run folder")
            self.assertEqual(cast(object, json.loads(index.read_text())), [identity])

            _ = record.parent.rename(self.root / "old-run-files")
            supervisor, _ = self.start(["next command"])
            supervisor.assert_called_once()
            self.assertEqual(systemctl.call_args_list, [call(stop, capture_output=True, text=True, check=False, env=ANY)] * 2)
            self.assertEqual(cast(object, json.loads(index.read_text())), [])

    @unittest.skipUnless(process_stop.supported(), "run slices need Linux")
    def test_start_and_failed_stop_recover_from_an_invalid_slice_index(self) -> None:
        index = self.root / "state/detached-runs/failed-slice-stops.json"
        index.parent.mkdir(parents=True)
        depth = 20_000
        invalid = {"bad JSON": "[", "wrong shape": "{}", "deep nesting": "[" * depth + "]" * depth}
        systemctl = MagicMock(return_value=subprocess.CompletedProcess[str]([], 1, "", "manager unavailable"))
        for case, data in invalid.items():
            with (patch.object(process_stop, "subprocess", SimpleNamespace(run=systemctl)),
                  patch.object(detached_runs, "caller_from_environment", return_value=detached_runs.NotDetachedWorker()),
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                _ = index.write_text(data, encoding="utf-8")
                with self.subTest(case=case, operation="start"):
                    supervisor, _ = self.start(["next command", case])
                    supervisor.assert_called_once()
                    self.assertEqual(sum(str(index) in line for line in errors.getvalue().splitlines()), 1)

                _ = errors.seek(0)
                _ = errors.truncate()
                shutil.rmtree(self.root / "cgroups", ignore_errors=True)
                record, cgroups, events = self.record_populated_slice()
                identity = worker_lifecycle.read_json_object(record)["command_slice"]
                assert process_stop.is_slice_identity(identity)
                _ = events.write_text("populated 0\n")
                with (self.subTest(case=case, operation="save"),
                      patch.object(process_stop, "CGROUP_ROOT", cgroups),
                      patch.object(process_stop, "SYSTEM_CGROUP_ROOT", cgroups),
                      patch.object(waiter_fixture, "run_command", return_value=0)):
                    self.assertEqual(self.supervise(record)["status"], "finished")
                    saved = index.read_text()
                    self.assertTrue(saved != data, "the next failed stop must replace the invalid index")
                    self.assertEqual(cast(object, json.loads(saved)), [identity])
                    self.assertEqual(sum(str(index) in line for line in errors.getvalue().splitlines()), 1)

    @unittest.skipUnless(process_stop.supported(), "run slices need Linux")
    def test_slice_retry_releases_the_index_lock_and_keeps_new_entries(self) -> None:
        record, cgroups, events = self.record_populated_slice()
        identity = worker_lifecycle.read_json_object(record)["command_slice"]
        assert process_stop.is_slice_identity(identity)
        self.update_record(record, status="finished")
        _ = events.write_text("populated 0\n")
        index = self.root / "state/detached-runs/failed-slice-stops.json"
        index.parent.mkdir(parents=True)
        _ = index.write_text(json.dumps([identity]), encoding="utf-8")
        new_unit = "builds-detached-r2.slice"
        new_entry: process_stop.RunSliceIdentity = {
            **identity, "unit": new_unit, "path": str(Path(identity["path"]).with_name(new_unit)),
        }

        def stop(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(command[-1], identity["unit"])
            with index.with_suffix(".record.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self.fail("systemctl ran with the index lock held")
                _ = index.write_text(json.dumps([identity, new_entry]), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "", "")

        with (patch.object(process_stop, "CGROUP_ROOT", cgroups),
              patch.object(process_stop, "SYSTEM_CGROUP_ROOT", cgroups),
              patch.object(process_stop, "subprocess", SimpleNamespace(run=stop)),
              patch.object(detached_runs, "caller_from_environment", return_value=detached_runs.NotDetachedWorker())):
            supervisor, _ = self.start(["next command"])
        supervisor.assert_called_once()
        self.assertEqual(cast(object, json.loads(index.read_text())), [new_entry])

    @unittest.skipUnless(process_stop.supported(), "pidfd stop needs Linux")
    def test_reap_finishes_a_run_whose_waiter_died_before_its_finish_step(self) -> None:
        # One waiter died after the gate wrote its cleanup receipt. Another saved its exit.
        invocation = "a" * 32
        for populated in ("0", "1"):
            with (self.subTest(populated=populated), tempfile.TemporaryDirectory(dir=self.root) as runtime,
                  tempfile.TemporaryDirectory(dir=self.root) as gate_folder,
                  patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime})):
                shutil.rmtree(self.root / "cgroups", ignore_errors=True)
                path, cgroups, events = self.record_populated_slice()
                _ = events.write_text(f"populated {populated}\n")
                record = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
                del record["exit_code"]
                record.update(pid=DEAD_PID, shell_waiter=True, completion_after_slice_cleanup=True)
                _ = path.write_text(json.dumps(record), encoding="utf-8")
                controller = Path(gate_folder) / ("c" * 32 + ".controller")
                _ = controller.write_text(json.dumps({"unit": "cloud-gate-" + "b" * 32, "timeout": 10,
                                                      "folder": gate_folder, "slice": events.parent.name}))
                for suffix in (".started", ".clean"):
                    _ = controller.with_suffix(suffix).write_text(invocation + "\n")
                registry = Path(runtime) / "claude-gate-controllers" / events.parent.name
                registry.mkdir(parents=True)
                (registry / controller.name).symlink_to(controller)
                gone = process_stop.UserUnitReading(process_stop.UserUnitState.GONE, "", "")
                with (patch.object(process_stop, "CGROUP_ROOT", cgroups),
                      patch.object(process_stop, "read_user_unit", return_value=gone) as unit_read,
                      patch.object(detached_runs.OrphanReapResult, "complete", autospec=True) as complete,
                      contextlib.redirect_stderr(io.StringIO())):
                    reaped = detached_runs.reap_orphans(str(self.session))
                complete.assert_called_once()
                pending = list(cast(detached_runs.OrphanReapResult, complete.call_args.args[0]).pending_completions)
                saved = worker_lifecycle.read_json_object(path)
                if populated == "1":
                    # A command that still runs keeps its run and its controller.
                    self.assertEqual(reaped, [])
                    self.assertEqual(pending, [])
                    self.assertEqual(saved["status"], "running")
                    self.assertTrue((registry / controller.name).is_symlink())
                    unit_read.assert_not_called()
                else:
                    self.assertEqual(reaped, [path.stem])
                    self.assertEqual(pending, [path])
                    self.assertEqual(saved["status"], "finished")
                    self.assertEqual(saved["ended"], "supervisor gone")
                    self.assertNotIn("slice_leftovers", saved)
                    self.assertEqual(list(registry.glob("*.controller")), [])
                    self.assertFalse(controller.exists())

    def record_populated_slice(self) -> tuple[Path, Path, Path]:
        path = self.record(["fixture command"])
        cgroups = self.root / "cgroups"
        scope = cgroups / "builds.slice/builds-detached.slice/builds-detached-r1.slice"
        scope.mkdir(parents=True)
        identity: process_stop.RunSliceIdentity = {
            "unit": scope.name, "path": "/" + str(scope.relative_to(cgroups)),
            "device": scope.stat().st_dev, "inode": scope.stat().st_ino,
        }
        self.update_record(path, command_slice=identity, exit_code=143, pane_dispatch_id="")
        events = scope / "cgroup.events"
        _ = events.write_text("populated 1\n")
        return path, cgroups, events

    @unittest.skipUnless(process_stop.supported(), "run slices need Linux")
    def test_unit_gate_activity_reads_live_and_ended_command_slices(self) -> None:
        path, cgroups, events = self.record_populated_slice()
        self.update_record(path, command=["scripts/lib/py", "scripts/production/gate.py", "--affected"], pid=DEAD_PID)
        finished = datetime.fromisoformat(OLD_END).timestamp()
        log = path.with_suffix(".log")
        _ = log.write_text("Gate output\n")
        os.utime(log, (finished, finished))
        with (patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root / "runtime")}),
              patch.object(detached_runs, "director_run_folder", return_value=self.session),
              patch.object(worker_panes, "parent_run_index", return_value={}),
              patch.object(process_stop, "CGROUP_ROOT", cgroups)):
            self.assertEqual(detached_runs.unit_gate_activity(self.unit.id), detached_runs.GateActivity(live=True))
            _ = events.write_text("populated 0\n")
            self.assertEqual(detached_runs.unit_gate_activity(self.unit.id),
                             detached_runs.GateActivity(finished_at=finished))

    def empty_record(self, pid: int) -> Path:
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir(exist_ok=True)
        path = runs / f"20261118T055853-{pid}-30a2.json"
        _ = path.write_text("{}")
        path.with_suffix(".record.lock").touch()
        return path

    @unittest.skipUnless(sys.platform == "linux", "the proof reads the process table")
    def test_an_empty_record_of_an_ended_start_does_not_block(self) -> None:
        # List 5699: the start ended after it made the record, so no run exists.
        with patch.object(detached_run_process, "supervisor_records", return_value={}):
            path = self.empty_record(DEAD_PID)
            self.assertIs(detached_runs.run_execution_blocker(self.session), unit_runs.NoRunExecutionBlocker.IDLE)
            path.unlink()
            path = self.empty_record(os.getpid())
            os.utime(path, (0, 0))
            self.assertIs(detached_runs.run_execution_blocker(self.session), unit_runs.NoRunExecutionBlocker.IDLE)

    @unittest.skipUnless(sys.platform == "linux", "the proof reads the process table")
    def test_an_empty_record_blocks_without_proof_that_its_start_ended(self) -> None:
        def blocked(supervisors: object) -> None:
            with patch.object(detached_run_process, "supervisor_records", return_value=supervisors):
                self.assertIsInstance(detached_runs.run_execution_blocker(self.session), unit_runs.RunExecutionBlocker)

        path = self.empty_record(os.getpid())
        blocked({})
        path.unlink()
        path = self.empty_record(DEAD_PID)
        blocked({path.resolve(): frozenset({DEAD_PID})})
        blocked(detached_run_process.ProcessTableUnavailable())
        with detached_runs.record_lock(path):
            blocked({})
        with patch.object(process_start, "process_start", return_value=process_start.Unreadable("fixture")):
            blocked({})
        _ = path.write_text('{"status": "unknown"}')
        blocked({})

    def test_live_run_index_keeps_a_slice_after_its_supervisor_exits(self) -> None:
        path, cgroups, events = self.record_populated_slice()
        saved_slice = worker_lifecycle.read_json_object(path)["command_slice"]
        assert process_stop.is_slice_identity(saved_slice)
        scope = process_stop.ScopeUnit(saved_slice["unit"], "fixture.scope")
        identities = {self.session: frozenset({self.worker_id})}
        index = path.with_suffix(process_stop.RUN_SLICE_RECORD_SUFFIX)

        with (patch.object(process_stop, "command_slice", return_value=saved_slice),
              patch.object(process_stop, "CGROUP_ROOT", cgroups),
              patch.object(detached_run_process, "supervisor_records", return_value={}),
              patch.object(detached_run_process, "supervises", return_value=False)):
            process_stop.publish_run_slice(path, scope)
            self.assertTrue(index.is_file())
            run, = detached_runs.live_runs_in_folders(identities)
            self.assertEqual(run["run_id"], path.stem)
            self.assertEqual(run.get("command_slice"), saved_slice)

            _ = events.write_text("populated 0\n")
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [path.stem])
            self.assertFalse(index.exists())
            self.assertEqual(detached_runs.live_runs_in_folders(identities), [])

    def test_live_run_reader_finds_a_legacy_slice_without_an_index(self) -> None:
        run_id = f"20261122T050535-2458258-a09b@{self.worker_id}"
        path = self.record(["fixture command"], run_id=run_id)
        cgroups = self.root / "cgroups"
        uid = os.getuid()
        scope = (cgroups / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service"
                 / "builds.slice" / "builds-detached.slice" / "builds-detached-20261122T0505352458258a09b.slice")
        scope.mkdir(parents=True)
        saved_slice: process_stop.RunSliceIdentity = {
            "unit": scope.name, "path": "/" + str(scope.relative_to(cgroups)),
            "device": scope.stat().st_dev, "inode": scope.stat().st_ino,
        }
        self.update_record(path, command_slice=saved_slice)
        self.assertFalse(path.with_suffix(process_stop.RUN_SLICE_RECORD_SUFFIX).exists())
        events = scope / "cgroup.events"
        _ = events.write_text("populated 1\n")
        identities = {self.session: frozenset({self.worker_id})}

        with (patch.object(process_stop, "CGROUP_ROOT", cgroups),
              patch.object(detached_run_process, "supervisor_records", return_value={})):
            run, = detached_runs.live_runs_in_folders(identities)
            self.assertEqual(run["run_id"], path.stem)
            self.assertEqual(run.get("command_slice"), saved_slice)
            _ = events.write_text("populated 0\n")
            self.assertEqual(detached_runs.live_runs_in_folders(identities), [])

    def test_live_run_reader_reports_an_index_with_a_missing_record(self) -> None:
        identities = frozenset({self.worker_id, staff.StaffId("another-worker")})
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir(exist_ok=True)
        missing = runs / f"missing@{self.worker_id}.json"
        missing.with_suffix(process_stop.RUN_SLICE_RECORD_SUFFIX).touch()
        cgroups = self.root / "cgroups"
        empty: dict[Path, frozenset[int]] = {}
        for supervisors in (empty, detached_run_process.ProcessTableUnavailable()):
            with (self.subTest(supervisors=supervisors),
                  patch.object(process_stop, "CGROUP_ROOT", cgroups),
                  patch.object(detached_run_process, "supervisor_records", return_value=supervisors)):
                evidence = detached_runs.live_run_evidence_in_folders({self.session: identities})
                self.assertEqual(evidence.runs, ())
                error, = evidence.read_errors
                self.assertEqual(error.path, missing)
                self.assertEqual(error.staff_ids, frozenset({self.worker_id}))
                with self.assertRaisesRegex(worker_lifecycle.WorkerStateUnreadable, "indexed run record is missing"):
                    _ = evidence.require_readable()
        self.assertEqual(detached_runs.live_run_evidence_for_staff(runs, identities).read_errors[0].path, missing)

    @unittest.skipUnless(process_stop.supported(), "pidfd stop needs Linux")
    def test_empty_stop_reason_refuses_before_configuration_or_lock(self) -> None:
        path, cgroups, _ = self.record_populated_slice()
        original = path.read_bytes()
        with (patch.object(process_stop, "CGROUP_ROOT", cgroups),
              patch.object(detached_runs, "_scope_stop_graces") as settings,
              patch.object(detached_runs, "_scope_stop_lock") as lock):
            self.assertFalse(detached_runs.stop_command(path, ""))
        settings.assert_not_called()
        lock.assert_not_called()
        self.assertEqual(path.read_bytes(), original)

    @unittest.skipUnless(process_stop.supported(), "pidfd stop needs Linux")
    def test_retry_and_reaper_sync_the_saved_stop_before_signaling(self) -> None:
        path, cgroups, events = self.record_populated_slice()
        original = path.read_bytes()
        reason = "Stop the private command."

        def end_slice(_slice: process_stop.RunSliceIdentity, _grace: float, _kill_grace: float) -> None:
            _ = events.write_text("populated 0\n")

        for recovery in ("retry", "reaper"):
            with (self.subTest(recovery=recovery),
                  patch.object(process_stop, "CGROUP_ROOT", cgroups),
                  patch.object(detached_run_process, "supervises", return_value=False),
                  patch.object(process_stop, "stop_slice", side_effect=end_slice) as stop):
                _ = path.write_bytes(original)
                _ = events.write_text("populated 1\n")
                with patch.object(atomic_file, "sync_folder", side_effect=OSError("fixture directory sync failed")) as sync:
                    with self.assertRaises(atomic_file.AtomicDurabilityUnconfirmed):
                        _ = detached_runs.stop_command(path, reason)
                    saved = path.read_bytes()
                    self.assertEqual(worker_lifecycle.read_json_object(path)["stop_reason"], reason)
                    if recovery == "retry":
                        with self.assertRaisesRegex(OSError, "fixture directory sync failed"):
                            _ = detached_runs.stop_command(path, reason)
                    else:
                        with contextlib.redirect_stderr(io.StringIO()) as errors:
                            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
                        self.assertIn("fixture directory sync failed", errors.getvalue())
                    self.assertEqual(sync.call_args_list, [call(path.parent), call(path.parent)])
                    self.assertEqual(path.read_bytes(), saved)
                    self.assertEqual(events.read_text(), "populated 1\n")
                    stop.assert_not_called()
                if recovery == "retry":
                    self.assertTrue(detached_runs.stop_command(path, reason))
                else:
                    self.assertEqual(detached_runs.reap_orphans(str(self.session)), [path.stem])
                stop.assert_called_once()
                self.assertEqual(events.read_text(), "populated 0\n")

    @unittest.skipUnless(process_stop.supported(), "pidfd stop needs Linux")
    def test_stop_refuses_when_prune_removes_the_run_during_a_lock_wait(self) -> None:
        path, cgroups, events = self.record_populated_slice()
        original = path.read_bytes()
        for suffix in (".scope-stop.lock", ".record.lock"):
            with self.subTest(lock=suffix):
                _ = path.write_bytes(original)
                lock_path = path.with_suffix(suffix)
                flock = fcntl.flock

                def prune_before_lock(descriptor: int | IO[str], operation: int) -> None:
                    fd = descriptor if isinstance(descriptor, int) else descriptor.fileno()
                    if lock_path.exists() and os.path.samestat(os.fstat(fd), lock_path.stat()):
                        path.unlink()
                    flock(descriptor, operation)

                with (patch.object(fcntl, "flock", side_effect=prune_before_lock),
                      patch.object(process_stop, "CGROUP_ROOT", cgroups),
                      patch.object(process_stop, "stop_slice") as stop):
                    self.assertFalse(detached_runs.stop_command(path, "fixture stop"))
                self.assertFalse(path.exists())
                self.assertEqual(events.read_text(), "populated 1\n")
                stop.assert_not_called()

    @unittest.skipUnless(process_stop.supported(), "pidfd stop needs Linux")
    def test_changed_kill_route_saves_no_stop(self) -> None:
        path, cgroups, events = self.record_populated_slice()
        original = path.read_bytes()
        checked = False

        def route_is_current() -> bool:
            nonlocal checked
            checked = True
            with path.with_suffix(".scope-stop.lock").open("a") as lock, self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(path.read_bytes(), original)
            return False

        with (patch.object(detached_run_process, "supervises", return_value=False),
              patch.object(process_stop, "CGROUP_ROOT", cgroups),
              patch.object(process_stop, "stop_slice") as stop):
            self.assertFalse(detached_runs.stop_command(path, "Kill route changed.", check=route_is_current))
            self.assertTrue(checked)
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
            stop.assert_not_called()
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(events.read_text(), "populated 1\n")

    @unittest.skipUnless(process_stop.supported(), "pidfd stop needs Linux")
    def test_natural_exit_after_stop_commit_reports_stopped(self) -> None:
        path, cgroups, events = self.record_populated_slice()
        self.update_record(path, exit_code=0)
        stop_slice = process_stop.stop_slice
        reason = "Stop the private command."

        def end_before_term(scope: process_stop.RunSliceIdentity, grace: float, kill_grace: float) -> None:
            self.assertEqual(worker_lifecycle.read_json_object(path).get("stop_reason"), reason)
            _ = events.write_text("populated 0\n")
            stop_slice(scope, grace, kill_grace)

        with (patch.object(process_stop, "CGROUP_ROOT", cgroups),
              patch.object(process_stop, "stop_slice", side_effect=end_before_term),
              patch.object(process_stop, "_term_slice") as term):
            self.assertTrue(detached_runs.stop_command(path, reason))
            self.assertEqual(finish(path, 0), 0)
            term.assert_not_called()
        (result,) = self.sent
        self.assertIn("Result: STOPPED (exit 0)", result)

    def test_start_rejects_an_unknown_kind(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as raised:
            _ = detached_runs.main(["start", "--kind", "unknown", "--", "true"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--kind", error.getvalue())

    # On 2026-11-17 a director sent TERM to a lint run's supervisor group. The supervisor died and its
    # verify.sh ran on for 3 hours with the cargo token. Each supervisor end now stops the command group.
    @contextlib.contextmanager
    def darwin_without_pidfds(self) -> Generator[None]:
        """Use Darwin dispatch with no Linux process APIs."""
        with contextlib.ExitStack() as stack:
            _ = stack.enter_context(patch.object(sys, "platform", "darwin"))
            for module, name in ((os, "pidfd_open"), (signal, "pidfd_send_signal")):
                if hasattr(module, name):
                    _ = stack.enter_context(patch.object(module, name))
                    delattr(module, name)
            _ = stack.enter_context(patch.object(
                process_start, "proc_table_start", side_effect=AssertionError("Darwin read a Linux PID")))
            yield

    def test_mac_stop_checks_the_saved_leader_signals_the_group_and_reaps(self) -> None:
        path = self.record(["fixture command"])
        leader = DEAD_PID
        self.update_record(path, command_pid=leader, command_group=leader, command_started="original")
        starts: dict[int, process_start.ProcessStart] = {leader: process_start.Started("replacement")}
        reason = "fixture stop"

        def read_start(pid: int, **_options: object) -> process_start.ProcessStart:
            return starts[pid]

        with (self.darwin_without_pidfds(),
              patch.object(process_start, "process_start", side_effect=read_start),
              patch.object(detached_run_process, "supervisor_match", return_value=True) as supervisor,
              patch.object(os, "killpg") as send,
              patch.object(detached_runs, "_group_is_live", return_value=False),
              patch.object(detached_runs, "_send_result")):
            self.assertFalse(detached_runs.stop_command(path, reason))
            send.assert_not_called()
            self.assertNotIn("stop_reason", worker_lifecycle.read_json_object(path))

            starts[leader] = process_start.Started("original")
            self.assertTrue(detached_runs.stop_command(path, reason))
            send.assert_called_once_with(leader, signal.SIGTERM)
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual(saved.get("stop_reason"), reason)
            self.assertIs(saved.get("run_stop_committed"), True)
            self.assertNotIn("self_stop", saved)
            self.assertNotIn("scope_error", saved)
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])

            starts[leader] = process_start.Gone()
            supervisor.return_value = False
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [path.stem])
            self.assertEqual(worker_lifecycle.read_json_object(path).get("status"), "finished")

    def test_the_stop_of_a_command_that_is_gone_ends_at_once(self) -> None:
        command = subprocess.Popen(["true"])
        identity = process_start.process_start(command.pid)
        self.assertEqual(command.wait(timeout=TEST_HANG_GUARD_SECS), 0)
        assert isinstance(identity, (process_start.Started, process_start.Zombie))
        path = self.record(["true"])
        self.update_record(path, command_pid=command.pid, command_group=command.pid, command_started=identity.start)
        retried = AssertionError("the stop tried again for a command that is gone")
        with patch.object(time, "sleep", side_effect=retried):
            self.assertEqual(detached_runs.main(["stop-waiter-command", str(path)]), 0)
        # The command can also end between TERM and KILL.
        self.assertEqual(detached_runs.main(["escalate-stop", str(path), str(command.pid)]), 0)

    def test_explicit_group_stop_finishes_with_its_saved_status_and_reason(self) -> None:
        path = self.record(["fixture command"])
        self.update_record(path, command_pid=DEAD_PID, command_group=DEAD_PID, command_started="original")
        reason = "stop this private command"
        with (self.darwin_without_pidfds(),
              patch.object(process_start, "process_start", return_value=process_start.Started("original")),
              patch.object(os, "killpg") as send_group):
            self.assertTrue(detached_runs.stop_command(path, reason, verify_waiter=False))
        send_group.assert_called_once_with(DEAD_PID, signal.SIGTERM)
        with patch.object(detached_runs, "_group_is_live", return_value=False):
            self.assertEqual(finish(path, 143), 0)
        result, = self.sent
        self.assertIn("Result: STOPPED (exit 143)", result)
        self.assertIn(f"Stop reason: {reason}", result)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual((saved["status"], saved["exit_code"], saved["stop_reason"]), ("finished", 143, reason))

    def test_reap_keeps_bad_exits_and_still_delivers_a_saved_exit(self) -> None:
        for name, malformed in (("bad", True), ("unreadable", False)):
            bad = self.record(["fixture command"], run_id=name)
            self.update_record(bad, pid=DEAD_PID)
            sidecar = bad.with_suffix(".exit")
            if malformed:
                write_text_atomic(sidecar, "not a status\n")
            else:
                sidecar.mkdir()
        recovered = self.record(["fixture command"], run_id="valid")
        self.update_record(recovered, pid=DEAD_PID)
        write_text_atomic(recovered.with_suffix(".exit"), "7\n")
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [recovered.stem])
        self.assertIn("bad: cannot recover the command exit", errors.getvalue())
        self.assertIn("unreadable: cannot recover the command exit", errors.getvalue())
        result, = self.sent
        self.assertIn("Result: FAIL (exit 7)", result)
        self.assertIn("the waiter ended before it finished the run", result)
        for name in ("bad", "unreadable"):
            self.assertEqual(worker_lifecycle.read_json_object(recovered.with_name(f"{name}.json"))["status"], "running")

    def test_scope_fallback_retries_if_the_launcher_exit_cannot_be_removed(self) -> None:
        path = self.record(["fixture command"])
        self.update_record(path, scope_attempted=True, shell_waiter=True)
        sidecar = path.with_suffix(".exit")
        write_text_atomic(sidecar, "125\n")
        unlink = Path.unlink

        def refuse_exit(candidate: Path, missing_ok: bool = False) -> None:
            if candidate == sidecar:
                raise PermissionError("fixture cannot remove the scope exit")
            unlink(candidate, missing_ok=missing_ok)

        with (patch.object(Path, "unlink", new=refuse_exit), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(finish(path, 125, first=True), detached_runs.FINISH_RETRY)
        self.assertEqual(sidecar.read_text(), "125\n")
        self.assertIs(worker_lifecycle.read_json_object(path)["scope_attempted"], True)
        self.assertEqual(finish(path, 125, first=True), detached_runs.FINISH_WITHOUT_SCOPE)
        self.assertFalse(sidecar.exists())
        saved = worker_lifecycle.read_json_object(path)
        self.assertNotIn("scope_attempted", saved)
        self.assertNotIn("exit_code", saved)

    def test_stop_names_the_private_root_for_an_outside_record_path_or_run_id(self) -> None:
        path = self.record(["true"], run_id="outside").resolve()
        _ = staff.set_run(self.unit.id, staff.OpenRun(self.session))
        root = self.root / "private"
        for argument in (str(path), path.stem):
            with (self.subTest(argument=argument),
                  patch.dict(os.environ, {"DEVTOOLS_TEST_RUN_FOLDER": str(root)}),
                  patch.object(subprocess, "Popen") as launch,
                  patch.object(detached_runs, "stop_command") as stop,
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(detached_runs.main(["stop", "--reason", "fixture stop", argument]), 1)
                self.assertEqual(errors.getvalue(), f"detached_runs: {path} is outside the private run root {root} "
                                 + "(set by DEVTOOLS_TEST_RUN_FOLDER). Started nothing.\n")
                launch.assert_not_called()
                stop.assert_not_called()

    def test_stop_finds_the_record_of_a_bare_run_id_supervised_from_a_scripts_copy(self) -> None:
        # List 1194: widget passed the bare run id of a run that verify.sh supervised from a session copy.
        run_id = "20261202T033446-1415667-f9b8"
        path = self.record([sys.executable, "-c", "pass"], run_id=run_id)
        _ = staff.set_run(self.unit.id, staff.OpenRun(self.session))
        copy = self.root / "tmp" / "verify-scripts.Lc8kjzG0" / "scripts" / "agents" / "detached_runs.py"
        supervisor = [sys.executable, str(copy), "supervise", str(path.resolve())]
        with patch.object(detached_run_process, "process_args", return_value=supervisor):
            self.assertIs(detached_run_process.supervisor_match(os.getpid(), path), True)

        for argument in (run_id, f"{run_id}.json"):
            with (self.subTest(argument=argument), patch.object(detached_runs, "stop_command", return_value=True) as stop,
                  contextlib.chdir(self.root), contextlib.redirect_stdout(io.StringIO()) as output):
                self.assertEqual(detached_runs.main(["stop", "--reason", "fixture stop", argument]), 0)
                stop.assert_called_once_with(path.resolve(), "fixture stop")
                self.assertIn(f"stopped {run_id}", output.getvalue())

    def test_stop_names_each_folder_it_searched_for_an_unknown_run_id(self) -> None:
        _ = staff.set_run(self.unit.id, staff.OpenRun(self.session))
        searched = self.session / detached_runs.DETACHED_RUNS_DIR
        cases = (
            ("unknown id", "20261202T000000-0-none",
             f"no record for run 20261202T000000-0-none in the open runs of the staff file; searched:\n  {searched}\n"),
            ("missing path", str(self.session / "missing.json"),
             f"no run record at {(self.session / 'missing.json').resolve()}\n"),
        )
        for name, argument, expected in cases:
            with (self.subTest(case=name), patch.object(detached_runs, "stop_command") as stop,
                  contextlib.chdir(self.root), contextlib.redirect_stderr(io.StringIO()) as error):
                self.assertEqual(detached_runs.main(["stop", "--reason", "fixture stop", argument]), 1)
                self.assertEqual(error.getvalue(), f"detached_runs: {expected}")
                stop.assert_not_called()

    def test_stop_refuses_a_record_without_a_current_command_group(self) -> None:
        path = self.record([sys.executable, "-c", "pass"])
        pending_stop = path.with_suffix(detached_runs.PENDING_STOP_SUFFIX)
        started = process_start.process_start(os.getpid())
        assert isinstance(started, process_start.Started)
        cases: tuple[tuple[str, dict[str, object]], ...] = (
            ("not published", {}),
            ("leader gone", {"command_group": DEAD_PID, "command_started": started.start}),
            ("finished", {"status": "finished", "command_group": DEAD_PID, "command_started": started.start}),
        )
        for name, fields in cases:
            # The supervisor check passes, so each refusal comes from the command group record.
            with (self.subTest(case=name), patch.object(detached_runs, "_signal_stopped_command") as send,
                  patch.object(detached_run_process, "supervisor_match", return_value=True)):
                self.update_record(path, pid=os.getpid(), **fields)
                with contextlib.redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(detached_runs.main(["stop", "--reason", "fixture stop", str(path)]), 1)
                self.assertIn("nothing stopped", error.getvalue())
                send.assert_not_called()
                self.assertNotIn("stop_reason", cast(dict[str, object], json.loads(path.read_text())))

        with self.subTest(case="supervisor check times out"):
            self.update_record(path, status="running", command_group=os.getpid(), command_started=started.start)
            with (patch.object(detached_run_process, "process_args",
                               return_value=detached_run_process.ProcessArgumentsUnavailable()),
                  patch.object(detached_runs, "_signal_stopped_command") as send):
                self.assertFalse(detached_runs.stop_command(path, "fixture stop"))
            send.assert_not_called()
            self.assertNotIn("stop_reason", cast(dict[str, object], json.loads(path.read_text())))

        with self.subTest(case="supervisor timeout never publishes a stop reason"):
            saved_bytes = path.read_bytes()

            def time_out(_pid: int) -> detached_run_process.ProcessArgumentsUnavailable:
                self.assertEqual(path.read_bytes(), saved_bytes)
                return detached_run_process.ProcessArgumentsUnavailable()

            with (patch.object(detached_run_process, "process_args", side_effect=time_out) as observe,
                  patch.object(detached_runs, "write_text_atomic", wraps=write_text_atomic) as write,
                  patch.object(detached_runs, "_signal_stopped_command") as send):
                self.assertFalse(detached_runs.stop_command(path, "fixture stop"))
            observe.assert_called_once_with(os.getpid())
            write.assert_not_called()
            send.assert_not_called()
            self.assertEqual(path.read_bytes(), saved_bytes)

        with self.subTest(case="supervisor changes after the stop reason is staged"):
            self.update_record(path, stop_reason="earlier stop")
            saved = cast(dict[str, object], json.loads(path.read_text()))
            staged_stop = path.with_suffix(".stop-staged")

            def same_supervisor(_pid: int, _record_path: Path) -> bool:
                self.assertEqual(cast(object, json.loads(path.read_text())), saved)
                if not staged_stop.exists():
                    return True
                staged = cast(dict[str, object], json.loads(staged_stop.read_text()))
                self.assertEqual(staged["stop_reason"], "new stop")
                self.assertIn("without a verified scope", str(staged["scope_error"]))
                self.assertFalse(pending_stop.exists())
                return False

            with (patch.object(detached_run_process, "supervisor_match", side_effect=same_supervisor) as observe,
                  patch.object(detached_runs, "_signal_stopped_command") as send):
                self.assertFalse(detached_runs.stop_command(path, "new stop"))
            self.assertEqual(observe.call_count, 2)
            send.assert_not_called()
            self.assertEqual(cast(object, json.loads(path.read_text())), saved)
            self.assertFalse(pending_stop.exists())
            self.assertFalse(staged_stop.exists())

        with self.subTest(case="directory sync fails after the stop reason is staged"):
            self.update_record(path, stop_reason="earlier stop")
            saved = cast(dict[str, object], json.loads(path.read_text()))
            with (patch.object(atomic_file, "sync_folder", side_effect=[OSError("fixture sync failure"), None]),
                  patch.object(detached_run_process, "supervisor_match", return_value=True),
                  patch.object(detached_runs, "_signal_stopped_command") as send,
                  self.assertRaisesRegex(atomic_file.AtomicDurabilityUnconfirmed, "fixture sync failure")):
                _ = detached_runs.stop_command(path, "new stop")
            send.assert_not_called()
            self.assertEqual(cast(object, json.loads(path.read_text())), saved)
            self.assertFalse(pending_stop.exists())

        with self.subTest(case="stop uses the command from the final identity check"):
            checks = 0
            read_record = worker_lifecycle.read_json_object

            def check_start(group: int) -> process_start.Started:
                nonlocal checks
                self.assertEqual(group, os.getpid())
                checks += 1
                return started

            def read_before_signal(record_path: Path) -> dict[str, object]:
                self.assertLess(checks, 2, "The final identity check must be the last operation before TERM")
                return read_record(record_path)

            with (patch.object(detached_run_process, "supervisor_match", return_value=True),
                  patch.object(process_start, "process_start", side_effect=check_start),
                  patch.object(worker_lifecycle, "read_json_object", side_effect=read_before_signal),
                  patch.object(detached_runs, "_signal_stopped_command") as send):
                self.assertFalse(detached_runs.stop_command(path, "new stop"))
            self.assertEqual(checks, 2)
            send.assert_called_once_with(detached_runs.CommandGroup(os.getpid(), started.start), signal.SIGTERM)
            self.assertFalse(pending_stop.exists())

    def test_failed_stop_sync_leaves_the_original_record_when_rollback_would_fail(self) -> None:
        path = self.record(["fixture command"])
        saved = path.read_bytes()
        replace = os.replace
        sync_failed = False

        def fail_sync(_folder: Path) -> None:
            nonlocal sync_failed
            sync_failed = True
            raise OSError("fixture sync failure")

        def fail_rollback(source: Path, target: Path) -> None:
            if sync_failed and target == path:
                raise OSError("fixture rollback failure")
            replace(source, target)

        with (patch.object(atomic_file, "sync_folder", side_effect=fail_sync),
              patch.object(os, "replace", side_effect=fail_rollback),
              patch.object(process_group, "send_process_group") as send,
              self.assertRaises(OSError)):
            _ = detached_runs.stop_with_reason(
                path, "fixture stop", verify_group=lambda: detached_runs.CommandGroup(DEAD_PID, "fixture start"),
                signal_group=process_group.send_process_group)
        self.assertTrue(sync_failed)
        send.assert_not_called()
        self.assertEqual(path.read_bytes(), saved)

    def test_stop_reason_becomes_visible_after_the_signal(self) -> None:
        replace = os.replace
        sync_folder = atomic_file.sync_folder
        for failure in ("none", "rename", "sync"):
            with self.subTest(failure=failure):
                path = self.record(["fixture command"])
                saved = path.read_bytes()
                signaled = False

                def signal_fixture(group: int, signum: int) -> None:
                    nonlocal signaled
                    self.assertEqual((group, signum), (DEAD_PID, signal.SIGTERM))
                    self.assertEqual(path.read_bytes(), saved)
                    signaled = True

                def rename_fixture(source: Path, target: Path) -> None:
                    if target == path:
                        self.assertTrue(signaled)
                        if failure == "rename":
                            raise OSError("fixture rename failure")
                    replace(source, target)

                def sync_fixture(folder: Path) -> None:
                    if signaled and failure == "sync":
                        raise OSError("fixture sync failure")
                    sync_folder(folder)

                errors = io.StringIO()
                with (patch.object(os, "replace", side_effect=rename_fixture),
                      patch.object(atomic_file, "sync_folder", side_effect=sync_fixture),
                      contextlib.redirect_stderr(errors)):
                    self.assertTrue(detached_runs.stop_with_reason(
                        path, "fixture stop", verify_group=lambda: detached_runs.CommandGroup(DEAD_PID, "fixture start"),
                        signal_group=signal_fixture))
                self.assertTrue(signaled)
                self.assertFalse(path.with_suffix(".stop-staged").exists())
                if failure == "none":
                    self.assertEqual(errors.getvalue(), "")
                else:
                    self.assertIn(str(path), errors.getvalue())
                    self.assertIn(f"fixture {failure} failure", errors.getvalue())
                if failure == "rename":
                    self.assertEqual(path.read_bytes(), saved)
                    with (patch.object(detached_runs, "scope_prefix", return_value=["fixture-scope"]),
                          patch.object(waiter_fixture, "run_command", return_value=143) as run):
                        record = self.supervise(path)
                    run.assert_called_once_with(["fixture-scope", "fixture command"], ANY, path.with_suffix(".log"))
                    self.assertEqual(record.get("stop_reason"), "fixture stop")
                    message, = cast(list[str], self.pending()["messages"])
                    self.assertIn("Result: STOPPED (exit 143)", message)
                    self.assertIn("Stop reason: fixture stop", message)
                else:
                    self.assertEqual(worker_lifecycle.read_json_object(path).get("stop_reason"), "fixture stop")

    def test_updates_do_not_write_missing_or_invalid_records(self) -> None:
        with self.subTest(update="stop after prune"):
            path = self.finished_run("pruned-before-stop")
            self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
            with patch.object(detached_runs, "_signal_stopped_command") as send:
                self.assertFalse(detached_runs.stop_command(path, "fixture stop"))
            send.assert_not_called()
            self.assertFalse(path.exists())

        with self.subTest(update="stop on a partial record"):
            path = self.record(["true"])
            partial = json.dumps({"run_id": path.stem})
            write_text_atomic(path, partial)
            with (patch.object(detached_runs, "write_text_atomic", wraps=write_text_atomic) as write,
                  patch.object(detached_runs, "_signal_stopped_command") as send):
                self.assertFalse(detached_runs.stop_command(path, "fixture stop"))
            write.assert_not_called()
            send.assert_not_called()
            self.assertEqual(path.read_text(), partial)

        with self.subTest(update="stop on a record named for another run"):
            path = self.record(["true"])
            started = process_start.process_start(os.getpid())
            assert isinstance(started, process_start.Started)
            self.update_record(path, run_id="other-run", command_group=os.getpid(), command_started=started.start)
            original = path.read_text()
            with (patch.object(detached_run_process, "supervisor_match", return_value=True),
                  patch.object(detached_runs, "write_text_atomic", wraps=write_text_atomic) as write,
                  patch.object(detached_runs, "_signal_stopped_command") as send):
                self.assertFalse(detached_runs.stop_command(path, "fixture stop"))
            write.assert_not_called()
            send.assert_not_called()
            self.assertEqual(path.read_text(), original)

        invalid_fields = (("command_group", "123"), ("exit_code", True), ("stop_pass_requested", "true"),
                          ("pane_dispatch_id", {"unavailable": 1}))
        for field, value in invalid_fields:
            with self.subTest(update="stop and reap on an invalid optional field", field=field):
                path = self.record(["true"])
                self.update_record(path, pid=0, started_at=0, **{field: value})
                original = path.read_bytes()
                with (patch.object(detached_runs, "write_text_atomic", wraps=write_text_atomic) as write,
                      patch.object(detached_runs, "_signal_stopped_command") as send,
                      contextlib.redirect_stderr(io.StringIO()) as errors):
                    self.assertFalse(detached_runs.stop_command(path, "fixture stop"))
                    self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
                write.assert_not_called()
                send.assert_not_called()
                self.assertFalse(path.with_suffix(detached_runs.PENDING_STOP_SUFFIX).exists())
                self.assertIn(f"{path} is not a run record", errors.getvalue())
                self.assertEqual(path.read_bytes(), original)

    def reserve_temp(self, path: Path) -> Path:
        with detached_runs.record_lock(path):
            record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
            detached_runs.prepare_command_temp(path, record)
        return self.temp_folder(path)

    @staticmethod
    def temp_folder(path: Path) -> Path:
        return detached_runs.command_temp_folder(path, cast(detached_runs.RunRecord, json.loads(path.read_text())))

    def test_private_temp_recovery_requires_an_empty_group(self) -> None:
        path = self.record(["fixture"])
        self.update_record(path, pid=DEAD_PID, shell_waiter=True, command_group=DEAD_PID)
        folder = self.reserve_temp(path)
        (folder / "data").touch()
        with (patch.object(detached_runs, "_supervisor_alive", return_value=False),
              patch.object(detached_runs, "_group_is_live", return_value=True) as live):
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
            self.assertTrue((folder / "data").is_file())
            live.return_value = False
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [path.stem])
            self.assertFalse(folder.parent.exists())
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])

    def killed_list_copy(self) -> list[str]:
        store = self.root / "store"
        store.mkdir()
        (store / "note").touch()
        return list_copy_test_support.command(store, self.root / "bases", list_copy_test_support.KILLED)

    def test_the_end_step_removes_the_list_copy_of_a_run_that_the_memory_limit_killed(self) -> None:
        path = self.record(self.killed_list_copy())
        record = self.supervise(path)
        self.assertEqual(record.get("exit_code"), 128 + signal.SIGKILL)
        copy = Path(Path(record["log"]).read_text().strip())
        self.assertEqual(copy.parent, self.temp_folder(path))
        self.assertFalse(copy.exists())

    def test_the_recovery_removes_the_list_copy_of_a_run_that_a_machine_restart_ended(self) -> None:
        path = self.record(["fixture"])
        path.with_suffix(detached_runs.COMMAND_ACTIVE_SUFFIX).touch()
        folder = self.reserve_temp(path)
        # A restart ends the run and its waiter. No end step runs, and the copy stays.
        killed = subprocess.run(self.killed_list_copy(), env={**os.environ, "TMPDIR": str(folder)},
                                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stderr)
        copy = Path(killed.stdout.strip())
        self.assertEqual(copy.parent, folder)
        self.assertTrue(copy.is_dir())
        self.update_record(path, pid=DEAD_PID, command_group=DEAD_PID)
        detached_runs.recover_lost_runs(self.session)
        self.assertFalse(copy.exists())

    def test_private_temp_prune_refuses_a_replacement(self) -> None:
        path = self.finished_run("old", pid=DEAD_PID)
        folder = self.reserve_temp(path)
        original = folder.rename(self.root / "original")
        folder.mkdir()
        (folder / "data").touch()
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(detached_runs.prune_finished(path.parent), [])
        self.assertIn("identity changed", errors.getvalue())
        self.assertTrue((folder / "data").exists())
        self.assertTrue(path.exists())
        _ = folder.rename(self.root / "replacement")
        _ = original.rename(folder)
        self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
        self.assertFalse(folder.parent.exists())

    def test_private_temp_prune_removes_read_only_folders_without_changing_link_targets(self) -> None:
        path = self.finished_run("backup", pid=DEAD_PID)
        private = self.reserve_temp(path)
        backup = private / "backup"
        nested = backup / "nested"
        nested.mkdir(parents=True)
        outside = self.root / "outside"
        outside.mkdir()
        _ = (outside / "keep").write_text("original")
        (nested / "link").symlink_to(outside, target_is_directory=True)
        for folder in (private, backup, nested):
            (folder / "data").touch()

        def restore(folder: Path) -> None:
            with contextlib.suppress(FileNotFoundError):
                folder.chmod(0o700)

        # Both descriptor walks need one open folder per level.
        limits = resource.getrlimit(resource.RLIMIT_NOFILE)
        if limits[0] < 2048:
            resource.setrlimit(resource.RLIMIT_NOFILE, (2048, limits[1]))
            self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, limits)

        def remove_deep_tree() -> None:
            with contextlib.suppress(FileNotFoundError):
                shutil.rmtree(private / "d")

        self.addCleanup(remove_deep_tree)
        bottom = private
        for _ in range(1100):
            bottom /= "d"
            bottom.mkdir()
        (bottom / "data").touch()
        closed = private / "closed"
        closed.mkdir()
        for mode in (0, 0o100, 0o300, 0o400):
            inner = closed / f"inner-{mode:o}"
            inner.mkdir()
            (inner / "data").touch()
            self.addCleanup(restore, inner)
            inner.chmod(mode)
        self.addCleanup(restore, closed)
        closed.chmod(0)
        for folder in (bottom, nested, backup, private, outside):
            self.addCleanup(restore, folder)
            folder.chmod(0o500)

        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem], errors.getvalue())
        self.assertEqual(list(private.parent.parent.iterdir()), [])
        self.assertEqual(outside.stat().st_mode & 0o7777, 0o500)
        self.assertEqual((outside / "keep").read_text(), "original")

    def test_private_temp_cleanup_stays_inside_reservation(self) -> None:
        bwrap = shutil.which("bwrap")
        if bwrap is None:
            self.skipTest("The cleanup test needs Bubblewrap (bwrap)")
        external = self.root / "external"
        outside = external / "outside"
        outside.mkdir(parents=True)
        _ = (outside / "keep").write_text("original")
        source = external / "source"
        source.mkdir()
        _ = (source / "keep").write_text("original")
        self.addCleanup(source.chmod, 0o700)
        source.chmod(0o500)
        mounted = self.finished_run("mounted", pid=DEAD_PID)
        target = self.reserve_temp(mounted) / "mount"
        target.mkdir()
        self.assertEqual(source.stat().st_dev, target.stat().st_dev)
        closed = external / "closed"
        closed.mkdir()
        _ = (closed / "keep").write_text("original")
        self.addCleanup(closed.chmod, 0o700)
        closed.chmod(0)
        blocked = self.finished_run("blocked", pid=DEAD_PID)
        mount = self.reserve_temp(blocked) / "mount"
        mount.mkdir()
        self.assertEqual(closed.stat().st_dev, mount.stat().st_dev)
        linked = self.finished_run("linked", pid=DEAD_PID)
        link = self.reserve_temp(linked)
        link.rmdir()
        link.symlink_to(outside, target_is_directory=True)
        changed = self.finished_run("changed", pid=DEAD_PID)
        reserved = self.reserve_temp(changed)
        self.update_record(changed, temp_folder=str(outside))
        child = self.finished_run("child", pid=DEAD_PID)
        private = self.reserve_temp(child)
        self.update_record(child, command=[
            "/bin/sh", "-ec", 'touch "$TMPDIR/private"; export TMPDIR="$1"; echo child > "$TMPDIR/data"',
            "child", str(outside),
        ])
        script = """
import json, os, subprocess, sys
from pathlib import Path
from scripts.agents import detached_runs
path = Path(sys.argv[1])
environment = os.environ.copy()
command = detached_runs.command_to_exec(json.loads(path.read_text()), path, environment, [])
subprocess.run(command, env=environment, check=True)
print(detached_runs.prune_finished(path.parent))
"""
        # Bind the parent so that the test can detect removal of the outside folder itself.
        command = [bwrap, "--ro-bind", "/", "/", "--bind", str(external), str(external),
                   "--bind", str(self.session), str(self.session)]
        for name in (CONF_READ_LOG, CONF_SHIFT_READ_LOG):
            if log := os.environ.get(name):
                folder = str(Path(log).absolute().parent)
                command.extend(["--bind", folder, folder])
        command.extend(["--bind", str(source), str(target), "--bind", str(closed), str(mount)])
        result = subprocess.run([*command, "--", sys.executable, "-c", script, str(child)],
                                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "['child']")
        self.assertEqual(source.stat().st_mode & 0o7777, 0o500)
        self.assertEqual((source / "keep").read_text(), "original")
        self.assertIn(str(mounted), result.stderr)
        self.assertEqual(closed.stat().st_mode & 0o7777, 0)
        closed.chmod(0o700)
        self.assertEqual((closed / "keep").read_text(), "original")
        self.assertIn(f"kept {blocked}: [Errno {errno.EXDEV}]", result.stderr)
        self.assertIn(str(linked), result.stderr)
        self.assertIn(str(changed), result.stderr)
        self.assertTrue(link.is_symlink())
        self.assertTrue(reserved.is_dir())
        self.assertFalse(private.parent.exists())
        self.assertEqual((outside / "keep").read_text(), "original")
        self.assertEqual((outside / "data").read_text(), "child\n")

    def test_private_temp_reservation_failure(self) -> None:
        path = self.record(["fixture"])
        with (patch.object(atomic_file, "write_text_atomic", side_effect=OSError("fixture")),
              self.assertRaisesRegex(OSError, "fixture")):
            _ = self.reserve_temp(path)
        parent = self.temp_folder(path).parent
        self.assertFalse(parent.exists())
        parent.mkdir()
        (parent / "data").touch()
        with self.assertRaises(FileExistsError):
            _ = self.reserve_temp(path)
        self.assertTrue((parent / "data").is_file())

    def test_private_temp_at_launch_and_normal_exit(self) -> None:
        script = """
import os, stat, tempfile
from pathlib import Path
import json
from scripts.agents import detached_runs
record = Path(os.environ["UNIT_DETACHED_RECORD"])
root = detached_runs.command_temp_folder(record, json.loads(record.read_text()))
for key in ("TMPDIR", "TEMP", "TMP"):
    print(os.environ.get(key))
print(oct(stat.S_IMODE(root.stat().st_mode)) if root.is_dir() else "missing")
if root.is_dir():
    Path(tempfile.mkdtemp(dir=root), "data").touch()
"""
        for inherited in (False, True):
            with self.subTest(inherited=inherited):
                path = self.record([sys.executable, "-c", script], run_id=f"normal-{inherited}")
                folder = self.temp_folder(path)
                with patch.dict(os.environ):
                    for key in ("TMPDIR", "TEMP", "TMP"):
                        if inherited:
                            os.environ[key] = str(self.root)
                        else:
                            _ = os.environ.pop(key, None)
                    record = self.supervise(path)
                self.assertEqual(record.get("exit_code"), 0)
                self.assertFalse(folder.exists())
                self.assertEqual(Path(record["log"]).read_text().splitlines(), [str(folder)] * 3 + ["0o700"])

    def test_private_temp_preserves_the_child_selected_folder(self) -> None:
        selected = self.root / "selected"
        script = """
import os, sys
from pathlib import Path
private = Path(os.environ["TMPDIR"])
selected = Path(sys.argv[1])
selected.mkdir()
os.environ["TMPDIR"] = str(selected)
(selected / "data").touch()
(private / "link").symlink_to(selected, target_is_directory=True)
print(private)
"""
        path = self.record([sys.executable, "-c", script, str(selected)])
        with patch.dict(os.environ, {"TMPDIR": str(self.root)}):
            record = self.supervise(path)
        self.assertEqual(record.get("exit_code"), 0)
        self.assertTrue((selected / "data").is_file())
        folder = self.temp_folder(path)
        self.assertFalse(folder.exists())
        self.assertEqual(Path(record["log"]).read_text().strip(), str(folder))

    def test_private_temp_of_a_nested_run(self) -> None:
        inner = self.record(["printenv", "TMPDIR"], run_id="inner")
        script = """
import os, sys
from pathlib import Path
from scripts.agents.detached_wait_test_support import run_and_finish
from scripts.message import review_hold
review_hold.request_kept_delivery = lambda identity: None
folder = Path(os.environ["TMPDIR"])
marker = folder / "outer"
marker.touch()
print(folder)
assert run_and_finish(Path(sys.argv[1])) == 0
assert marker.is_file()
"""
        outer = self.record([sys.executable, "-c", script, str(inner)], run_id="outer")
        with patch.dict(os.environ, {"TMPDIR": str(self.root)}):
            record = self.supervise(outer)
        self.assertEqual(record.get("exit_code"), 0, Path(record["log"]).read_text())
        for path in (inner, outer):
            with self.subTest(run=path.stem):
                folder = self.temp_folder(path)
                self.assertFalse(folder.exists())
                self.assertEqual(path.with_suffix(".log").read_text().strip(), str(folder))

    def test_private_temp_takes_a_socket_under_a_long_run_folder(self) -> None:
        script = """
import os, socket, tempfile
from pathlib import Path
with tempfile.TemporaryDirectory() as folder, socket.socket(socket.AF_UNIX) as listener:
    listener.bind(str(Path(folder, "herdr.sock")))
    print(os.environ["TMPDIR"])
"""
        short = Path(self.enterContext(short_socket_directory()))
        self.enterContext(patch.dict(os.environ, {"DEVTOOLS_TEST_RUN_FOLDER": str(short)}))
        unit = short / "unit"
        self.session = unit / "run" / ("a" * 120)
        self.session.mkdir(parents=True)
        run_id = "20261220T022650-4079591-e27e@01a2471c-47ad-79f1-944f-95790b395841"
        path = self.record([sys.executable, "-c", script], run_id=run_id)
        self.assertGreater(len(os.fsencode(path.with_suffix("") / "tmp")), 108)
        folder = self.temp_folder(path)
        self.assertEqual(folder.parent.parent, unit / detached_runs.SHORT_TEMP_ROOT)
        with patch.dict(os.environ, {"TMPDIR": str(self.root)}):
            record = self.supervise(path)
        self.assertEqual(record.get("exit_code"), 0, Path(record["log"]).read_text())
        self.assertEqual(Path(record["log"]).read_text().strip(), str(folder))
        self.assertFalse(folder.parent.exists())
        self.assertEqual(list((unit / detached_runs.SHORT_TEMP_ROOT).iterdir()), [])
        self.assertNotIn("temp_root", record)

    def test_command_keeps_the_caller_temp_folder_for_a_process_that_outlives_it(self) -> None:
        path = self.record(["printenv", process_stop.DETACHED_OUTER_TEMP_ENV])
        with patch.dict(os.environ, {"TMPDIR": str(self.root)}):
            _ = os.environ.pop(process_stop.DETACHED_OUTER_TEMP_ENV, None)
            record = self.supervise(path)
        self.assertEqual(record.get("exit_code"), 0)
        self.assertEqual(Path(record["log"]).read_text().strip(), str(self.root))

    def test_command_receives_the_recorded_staff_owner_without_a_session_environment(self) -> None:
        command = ["printenv", "BUILDLOG_OWNER_STAFF_ID"]
        path = self.record(command)
        _ = self.record_worker(WORKER, THREAD_TWO)
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "",
                                     "BUILDLOG_OWNER_STAFF_ID": "unrelated-owner"}):
            record = self.supervise(path)
        self.assertEqual(record.get("exit_code"), 0)
        self.assertEqual(Path(record["log"]).read_text().strip(), str(self.worker_id))

    def test_plain_python_command_uses_its_copy_and_keeps_startup_hooks(self) -> None:
        selected, other, startup = (self.root / name for name in ("copy", "other", "startup"))
        for root in (selected, other):
            (root / "scripts/lib").mkdir(parents=True)
            _ = (root / "scripts/lib/py").write_text("# Checkout marker.\n")
            _ = (root / "scripts/value.py").write_text("VALUE = 1\n")
        _ = (other / "scripts/__init__.py").write_text("")
        startup.mkdir()
        _ = (startup / "sitecustomize.py").write_text("import os; os.environ['COPY_STARTUP'] = 'loaded'\n")
        command = [sys.executable, "-c",
                   "import json, os; from scripts import value; "
                   + "print(json.dumps([value.__file__, os.environ['PYTHONPATH'], os.environ['COPY_STARTUP']]))"]
        path = self.record(command)
        with (contextlib.chdir(selected), patch.dict(os.environ, {
                "PYTHONPATH": os.pathsep.join((str(other), str(selected), str(startup))),
              })):
            record = self.supervise(path)
        self.assertEqual(record.get("exit_code"), 0, Path(record["log"]).read_text())
        self.assertEqual(json.loads(Path(record["log"]).read_text()),
                         [str(selected / "scripts/value.py"),
                          startup_pythonpath(str(startup)), "loaded"])

    def test_repeat_budget_hook_selects_the_test_copy_without_exporting_it(self) -> None:
        result = subprocess.run(
            [sys.executable, "-c", "import json, os; from scripts.message import repeat_guard; "
             + "print(json.dumps([repeat_guard.__file__, repeat_guard.GUARD_IO_CEILING_SECONDS, "
             + "os.environ['PYTHONPATH']]))"],
            cwd=self.root, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        filename, budget, inherited = cast(tuple[str, int, str], json.loads(result.stdout))
        root = Path(__file__).resolve().parents[2]
        self.assertEqual(Path(filename).resolve(), root / "scripts/message/repeat_guard.py")
        self.assertEqual(budget, TEST_HANG_GUARD_SECS)
        self.assertFalse(any((Path(entry or os.curdir) / "scripts/lib/py").is_file()
                             for entry in inherited.split(os.pathsep)))

    def test_a_scope_runs_the_command_once_and_a_failed_scope_runs_it_plainly(self) -> None:
        count = self.root / "count"
        command = ["/bin/sh", "-c", f'echo run >> "{count}"']
        path = self.record(command)
        scope = {"unit": "builds-detached-fixture.slice",
                 "path": "/builds.slice/builds-detached.slice/builds-detached-fixture.slice", "device": 0, "inode": 1}

        def run(_command: list[str], _environment: dict[str, str], _log: Path) -> int:
            self.update_record(path, command_slice=scope)
            _ = count.write_text("run\n")
            return 0

        with (patch.object(detached_runs, "scope_prefix", return_value=["fixture-scope"]),
              patch.object(process_stop, "CGROUP_ROOT", self.root / "cgroups"),
              patch.object(waiter_fixture, "run_command", side_effect=run) as launch):
            record = self.supervise(path)
        launch.assert_called_once_with(["fixture-scope", *command], ANY, path.with_suffix(".log"))
        self.assertEqual((record.get("exit_code"), count.read_text(encoding="utf-8")), (0, "run\n"))
        self.assertEqual(record.get("command_slice"), scope)
        count.unlink()
        (session_staff.inbox_path(self.worker_id)).unlink()
        # A failed launcher publishes no scope.
        with patch.object(detached_runs, "scope_prefix", return_value=["/bin/sh", "-c", "exit 1", "scope"]):
            record = self.supervise(self.record(command))
        self.assertEqual((record.get("exit_code"), count.read_text(encoding="utf-8")), (0, "run\n"))

    def test_orphan_reaping_removes_the_script_copy_of_a_run_without_its_waiter(self) -> None:
        source = self.root / "installed"
        pin = self.root / "verify-scripts.fixture"
        pin.mkdir()
        self.stamp_pin(pin, source)
        (pin / ".detached").touch()
        path = self.record(["bash", "verify.sh", "lint", "sample"])
        self.update_record(path, pid=DEAD_PID, supervisor_started="old-supervisor",
                           command_pid=DEAD_PID + 1, command_started="old-command", exit_code=0,
                           waiter_pin=verify_script_pin.VerifyScriptPin(pin, source, "a" * 40).environment())
        self.assertEqual(detached_runs.reap_orphans(str(self.session)), ["r1"])
        self.assertEqual(json.loads(path.read_text())["status"], "finished")
        self.assertFalse(pin.exists())

    def test_record_exit_keeps_the_run_pending_until_orphan_reaping(self) -> None:
        path = self.record(["bash", "verify.sh", "lint", "sample"])
        owner = os.getpid()
        started = process_start.process_start(owner)
        assert isinstance(started, process_start.Started)
        self.update_record(path, pid=DEAD_PID, stop_reason="fixture group stop",
                           command_pid=owner, command_started=started.start)
        with patch.object(os, "getppid", return_value=DEAD_PID):
            self.assertEqual(detached_runs.main(["record-exit", str(path), "143"]), 0)
        self.assertNotIn("exit_code", cast(detached_runs.RunRecord, json.loads(path.read_text())))
        with patch.object(os, "getppid", return_value=owner):
            self.assertEqual(detached_runs.main(["record-exit", str(path), "143"]), 0)
        record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
        self.assertEqual((record["status"], record.get("exit_code"), record.get("stop_reason")),
                         ("running", 143, "fixture group stop"))
        self.assertEqual(self.pending(), {})
        with patch.object(process_start, "process_start", return_value=process_start.Gone()):
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), ["r1"])
        self.assertEqual(json.loads(path.read_text())["status"], "finished")
        messages = cast(list[str], self.pending()["messages"])
        self.assertEqual(len(messages), 1)
        self.assertIn("Result: STOPPED (exit 143)", messages[0])
        self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])

        with self.subTest(state="dead supervisor and command with a saved stop"):
            path = self.record(["bash", "verify.sh", "lint", "stopped"], run_id="stopped")
            self.update_record(path, pid=DEAD_PID, supervisor_started="old-supervisor",
                               command_pid=DEAD_PID + 1, command_started="old-command",
                               stop_pass_requested=True, exit_code=143, stop_reason="Stop the orphan.")
            sent = len(self.sent)
            self.assertEqual(detached_runs.live_runs(path.parent, WORKER, identity=self.worker_id), [])
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), ["stopped"])
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
            self.assertEqual(len(self.sent), sent + 1)
            self.assertIn("Result: STOPPED (exit 143)", self.sent[-1])

        with self.subTest(state="dead supervisor with a live command"):
            path = self.record(["bash", "verify.sh", "lint", "orphan"])
            self.update_record(path, pid=DEAD_PID, command_pid=owner, command_started=started.start)
            identities = frozenset({self.worker_id})
            self.assertEqual(detached_runs.live_runs(path.parent, WORKER, identity=self.worker_id), [])
            with patch.object(detached_run_process, "supervisor_records", return_value={}):
                self.assertEqual(detached_runs.live_runs_in_folders({self.session: identities}), [])

    def test_record_exit_rejects_a_reused_pid_and_a_finished_record(self) -> None:
        path = self.record(["bash", "verify.sh"])
        owner = os.getpid()
        started = process_start.process_start(owner)
        assert isinstance(started, process_start.Started)
        self.update_record(path, command_pid=owner, command_started=started.start + "-previous")
        with patch.object(os, "getppid", return_value=owner):
            self.assertEqual(detached_runs.main(["record-exit", str(path), "0"]), 0)
            self.assertNotIn("exit_code", cast(detached_runs.RunRecord, json.loads(path.read_text())))
            self.update_record(path, status="finished", command_started=started.start, exit_code=143)
            saved = path.read_bytes()
            self.assertEqual(detached_runs.main(["record-exit", str(path), "0"]), 0)
        self.assertEqual(path.read_bytes(), saved)

    def test_a_nested_command_cannot_publish_the_owners_exit_status(self) -> None:
        script = self.root / "verify.sh"
        _ = script.write_text('''#!/bin/bash
if [ "${1:-}" = nested ]; then
    "$TEST_PYTHON" "$TEST_DETACHED_SCRIPT" record-exit "$UNIT_DETACHED_RECORD" 0
    cp "$UNIT_DETACHED_RECORD" "$TEST_NESTED_RECORD"
    exit 0
fi
bash "$0" nested
"$TEST_PYTHON" "$TEST_DETACHED_SCRIPT" record-exit "$UNIT_DETACHED_RECORD" 143
cp "$UNIT_DETACHED_RECORD" "$TEST_OWNER_RECORD"
exit 143
''')
        nested, owner = self.root / "nested.json", self.root / "owner.json"
        checkout = Path(__file__).resolve().parents[2]
        with patch.dict(os.environ, {
                "TEST_PYTHON": str(checkout / "scripts/lib/py"),
                "TEST_DETACHED_SCRIPT": str(checkout / "scripts/agents/detached_runs.py"),
                "TEST_NESTED_RECORD": str(nested), "TEST_OWNER_RECORD": str(owner)}):
            record = self.supervise(self.record(["bash", str(script)]))
        self.assertNotIn("exit_code", cast(detached_runs.RunRecord, json.loads(nested.read_text())))
        self.assertEqual(json.loads(owner.read_text())["exit_code"], 143)
        self.assertEqual(record.get("exit_code"), 143)

    def test_orphan_reaping_waits_for_live_group_members_and_ignores_zombies(self) -> None:
        path = self.record(["bash", "verify.sh"])
        self.update_record(path, pid=DEAD_PID, supervisor_started="fixture-start")
        _ = self.stack.enter_context(patch.object(process_start, "process_start",
                                                 return_value=process_start.Zombie("fixture-start")))
        listing = subprocess.CompletedProcess(["ps"], 0, f"{DEAD_PID} S\n", "")
        with patch.object(subprocess, "run", return_value=listing):
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
        self.assertEqual(self.pending(), {})
        self.assertEqual(json.loads(path.read_text())["status"], "running")
        listing = subprocess.CompletedProcess(["ps"], 0, f"{DEAD_PID} Z\n", "")
        with patch.object(subprocess, "run", return_value=listing):
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), ["r1"])
        self.assertEqual(json.loads(path.read_text())["status"], "finished")

    def test_orphan_reaping_recovers_after_an_interrupted_scan(self) -> None:
        path = self.record(["fixture command"])
        self.update_record(path, pid=DEAD_PID, supervisor_started="fixture-start")
        # An interrupted scan could leave this claim under the old reaper.
        path.with_suffix(".reap").touch()
        listing = subprocess.CompletedProcess(["ps"], 0, f"{DEAD_PID} Z\n", "")
        with (patch.object(process_start, "process_start", return_value=process_start.Zombie("fixture-start")),
              patch.object(subprocess, "run", return_value=listing)):
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [path.stem])
        self.assertEqual(worker_lifecycle.read_json_object(path)["status"], "finished")

    def test_orphan_reaping_keeps_the_run_pending_when_the_group_is_unreadable(self) -> None:
        path = self.record(["bash", "verify.sh"])
        self.update_record(path, pid=DEAD_PID, supervisor_started="fixture-start")
        _ = self.stack.enter_context(patch.object(process_start, "process_start",
                                                 return_value=process_start.Zombie("fixture-start")))
        for scan in (OSError("unreadable process table"),
                     subprocess.CalledProcessError(1, ["ps"], "", ""),
                     UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
                     subprocess.CompletedProcess(["ps"], 0, "", ""),
                     subprocess.CompletedProcess(["ps"], 0, "", "ps: fixture failure"),
                     subprocess.CompletedProcess(["ps"], 0, f"{DEAD_PID} Z\n", "ps: partial listing")):
            with self.subTest(scan=scan):
                with (patch.object(detached_run_process, "supervises", return_value=False),
                      patch.object(subprocess, "run", side_effect=[scan]) as group_scan):
                    self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
                group_scan.assert_called_once()
                self.assertEqual(self.pending(), {})
                self.assertEqual(worker_lifecycle.read_json_object(path)["status"], "running")

        with self.subTest(case="ps times out for both running and finished records"):
            finished = self.finished_run("recent", pid=DEAD_PID, finished_at=datetime.now(timezone.utc).isoformat())
            running = self.record(["pending supervisor"]).replace(path.with_name("pending-supervisor.json"))
            self.update_record(running, run_id=running.stem, pid=DEAD_PID)
            ready = self.record(["ready to reap"]).replace(path.with_name("ready-to-reap.json"))
            self.update_record(ready, run_id=ready.stem, pid=0, started_at=0)
            saved = (running.read_bytes(), finished.read_bytes())
            exists = Path.exists

            def exists_without_proc(file: Path) -> bool:
                return file != Path("/proc/self") and exists(file)

            with (patch.object(Path, "exists", exists_without_proc),
                  patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("ps", 5))):
                self.assertEqual(detached_runs.reap_orphans(str(self.session)), [ready.stem])
                popen, _ = self.start(["new command"])
                popen.assert_called_once()
            self.assertEqual((running.read_bytes(), finished.read_bytes()), saved)

    def test_orphan_reaping_waits_for_a_command_in_a_new_session(self) -> None:
        path = self.record(["bash", "verify.sh"])
        checkout = Path(__file__).resolve().parents[2]
        child = subprocess.Popen([
            sys.executable, "-c",
            "import os, subprocess, sys; os.setsid(); print('ready', flush=True); "
            + "sys.stdin.readline(); subprocess.run(sys.argv[1:], check=True); sys.exit(143)",
            str(checkout / "scripts/lib/py"), str(checkout / "scripts/agents/detached_runs.py"),
            "record-exit", str(path), "143"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        guard = LauncherHangGuard("command in a new session")
        self.addCleanup(child.wait, timeout=guard.remaining())
        self.addCleanup(child.kill)
        assert child.stdin is not None and child.stdout is not None
        self.addCleanup(child.stdin.close)
        self.addCleanup(child.stdout.close)
        self.assertTrue(select.select([child.stdout], [], [], guard.remaining())[0])
        self.assertEqual(child.stdout.readline(), "ready\n")
        started = process_start.process_start(child.pid)
        assert isinstance(started, process_start.Started)
        self.update_record(path, pid=DEAD_PID, command_pid=child.pid, command_started=started.start)
        self.assertNotEqual(os.getpgid(child.pid), DEAD_PID)
        self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
        self.assertEqual(self.pending(), {})
        self.assertEqual(json.loads(path.read_text())["status"], "running")
        output, _ = child.communicate("finish\n", timeout=guard.remaining())
        self.assertEqual(child.returncode, 143, output)
        self.assertEqual(detached_runs.reap_orphans(str(self.session)), ["r1"])
        finished = cast(detached_runs.RunRecord, json.loads(path.read_text()))
        self.assertEqual((finished["status"], finished.get("exit_code")), ("finished", 143))
        messages = cast(list[str], self.pending()["messages"])
        self.assertEqual(len(messages), 1)
        self.assertIn("FAIL (exit 143)", messages[0])
        self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])

    def test_a_dead_waiter_gives_one_late_notice_to_the_director_and_then_the_result(self) -> None:
        path = self.record(["bash", "verify.sh"])
        marker = path.with_suffix(detached_runs.COMMAND_ACTIVE_SUFFIX)
        marker.touch()
        damaged = path.with_name("a-damaged.json")
        _ = damaged.write_text("{", encoding="utf-8")
        damaged.with_suffix(detached_runs.COMMAND_ACTIVE_SUFFIX).touch()
        child = subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        guard = LauncherHangGuard("command without its waiter")
        self.addCleanup(child.wait, timeout=guard.remaining())
        self.addCleanup(child.kill)
        assert child.stdin is not None
        self.addCleanup(child.stdin.close)
        started = process_start.process_start(child.pid)
        assert isinstance(started, process_start.Started)
        self.update_record(path, pid=DEAD_PID, command_pid=child.pid, command_started=started.start)
        with (patch.object(send, "send", return_value=send.Result("sent", "fixture")) as sender,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            for _ in range(2):
                detached_runs.recover_lost_runs(self.session)
        # The damaged record comes first and does not stop the next run.
        self.assertIn("a-damaged", errors.getvalue())
        sender.assert_called_once()
        options = cast(send.Options, sender.call_args.args[0])
        self.assertEqual(options.to, f"staff:{self.unit.id}")
        self.assertEqual((options.key, options.once_per_key), ("late-result:r1", True))
        self.assertIn("The run program of verify.sh check died. The result is late.", send.body_text(options))
        self.assertEqual(self.pending(), {})
        self.assertEqual(worker_lifecycle.read_json_object(path)["status"], "running")

        child.stdin.close()
        self.assertEqual(child.wait(timeout=guard.remaining()), 0)
        with contextlib.redirect_stderr(io.StringIO()):
            for _ in range(2):
                detached_runs.recover_lost_runs(self.session)
        self.assertEqual(worker_lifecycle.read_json_object(path)["status"], "finished")
        self.assertEqual(len(cast(list[str], self.pending()["messages"])), 1)
        self.assertFalse(marker.exists())

    def test_a_failed_late_notice_is_sent_again_and_a_stopped_run_gets_none(self) -> None:
        path = self.record(["bash", "verify.sh"])
        path.with_suffix(detached_runs.COMMAND_ACTIVE_SUFFIX).touch()
        self.update_record(path, pid=DEAD_PID, staff_id=self.unit.id)
        results = [send.Result("failed", "fixture failure"), send.Result("kept", "fixture")]
        with (patch.object(detached_runs, "_command_has_ended", return_value=False),
              patch.object(send, "send", side_effect=results) as sender,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            for _ in range(3):
                detached_runs.recover_lost_runs(self.session)
            self.assertEqual(sender.call_count, 2)
            self.assertIn("late notice failed: fixture failure", errors.getvalue())
            for call in sender.call_args_list:
                self.assertEqual(cast(send.Options, call.args[0]).to, f"staff:{self.unit.id}")
            record = worker_lifecycle.read_json_object(path)
            del record["late_notice"]
            record.update(stop_reason="fixture stop", stop_pass_requested=True)
            _ = path.write_text(json.dumps(record), encoding="utf-8")
            detached_runs.recover_lost_runs(self.session)
            self.assertEqual(sender.call_count, 2)

    def test_lost_run_recovery_gives_the_finish_step_time_to_end(self) -> None:
        path = self.record(["true"])
        path.with_suffix(detached_runs.COMMAND_ACTIVE_SUFFIX).touch()
        self.update_record(path, pid=DEAD_PID)
        saved = path.with_suffix(".exit")
        _ = saved.write_text("0\n", encoding="utf-8")
        with patch.object(detached_runs, "_command_has_ended", return_value=True):
            detached_runs.recover_lost_runs(self.session)
            self.assertEqual(worker_lifecycle.read_json_object(path)["status"], "running")
            os.utime(saved, (0, 0))
            detached_runs.recover_lost_runs(self.session)
        finished = worker_lifecycle.read_json_object(path)
        self.assertEqual((finished["status"], finished["exit_code"]), ("finished", 0))

    def test_orphan_reaping_ignores_a_group_without_its_saved_owner(self) -> None:
        for observed in (process_start.Started("reused-start"), process_start.Gone()):
            with self.subTest(observed=type(observed).__name__):
                path = self.record(["bash", "verify.sh"])
                self.update_record(path, pid=DEAD_PID, supervisor_started="original-start",
                                   command_pid=DEAD_PID + 1, command_started="original-command-start")
                listing = subprocess.CompletedProcess(["ps"], 0, f"{DEAD_PID} S\n", "")
                with (patch.object(process_start, "process_start", return_value=observed),
                      patch.object(subprocess, "run", return_value=listing) as group_scan):
                    self.assertEqual(detached_runs.reap_orphans(str(self.session)), ["r1"])
                    group_scan.assert_not_called()
                self.assertEqual(json.loads(path.read_text())["status"], "finished")
                self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])

    def test_orphan_reaping_finishes_when_the_command_group_id_is_reused(self) -> None:
        group = DEAD_PID + 2
        reused = process_start.Started("reused-start")
        for before_scan in (reused, process_start.Gone()):
            with self.subTest(before_scan=type(before_scan).__name__):
                path = self.record(["bash", "verify.sh"])
                self.update_record(path, pid=DEAD_PID, command_pid=group, command_group=group,
                                   command_started="original-start")
                listing = subprocess.CompletedProcess(["ps"], 0, f"{group} S\n", "")
                with (patch.object(process_start, "process_start", side_effect=[before_scan, reused]),
                      patch.object(subprocess, "run", return_value=listing)):
                    self.assertEqual(detached_runs.reap_orphans(str(self.session)), [path.stem])
                self.assertEqual(worker_lifecycle.read_json_object(path)["status"], "finished")

    def test_orphan_reaping_waits_for_live_members_of_the_command_group(self) -> None:
        group = DEAD_PID + 2
        path = self.record(["bash", "verify.sh"])
        self.update_record(path, pid=DEAD_PID, supervisor_started="original-start", command_pid=group,
                           command_group=group, command_started="original-command-start")
        for members, reaped in ((f"{group} S\n{group} Z\n", []), (f"{group} Z\n{DEAD_PID} S\n", ["r1"])):
            with self.subTest(members=members):
                listing = subprocess.CompletedProcess(["ps"], 0, members, "")
                with (patch.object(process_start, "process_start", return_value=process_start.Gone()),
                      patch.object(subprocess, "run", return_value=listing) as group_scan):
                    self.assertEqual(detached_runs.reap_orphans(str(self.session)), reaped)
                    group_scan.assert_called_once()
        self.assertEqual(json.loads(path.read_text())["status"], "finished")

    def test_marker_removal_failure_still_sends_the_result_once(self) -> None:
        path = self.record(["true"])
        marker = path.with_suffix(detached_runs.COMMAND_ACTIVE_SUFFIX)
        marker.mkdir()
        with (patch.object(send, "send", return_value=send.Result("sent", "fixture")) as sender,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(finish(path, 0), 0)
            self.assertEqual(detached_runs.main(["finish", str(path)]), 0)
        self.assertIn(str(marker), errors.getvalue())
        sender.assert_called_once()
        self.assertNotIn("delivery", detached_run_record.read_detached_record(path))

    def test_invalid_utf8_in_the_completion_message_still_sends_once(self) -> None:
        done = self.root / "done.txt"
        _ = done.write_bytes(b"ready \xff now")
        path = self.record(["true"], done=str(done))
        self.assertEqual(finish(path, 0), 0)
        self.assertEqual(detached_runs.main(["finish", str(path)]), 0)
        self.assertEqual(self.pending()["messages"], ["ready \ufffd now"])

    def test_old_waiter_finishes_one_record_and_exits_without_a_record(self) -> None:
        source = self.root / "checkout"
        library = source / "scripts/lib"
        library.mkdir(parents=True)
        entry = source / "scripts/agents/detached_runs.py"
        entry.parent.mkdir()
        script = Path(detached_runs.__file__).resolve()
        entry.symlink_to(script)
        for name in ("package_root.py", "python_startup"):
            (library / name).symlink_to(script.parents[1] / "lib" / name)
        launcher = library / "py"
        _ = launcher.write_text(f"""#!{sys.executable} -IS
import sys
from pathlib import Path
from unittest.mock import patch
sys.argv = sys.argv[1:]
sys.argv[0] = str(Path(sys.argv[0]).resolve())
sys.path.insert(0, {str(script.parents[2])!r})
from scripts.agents import detached_runs
from scripts.message import review_hold, send

def accept(identity):
    entry, = send.read_queue(send.queue_path(send.staff_queue_key(identity)))
    print(entry["text"].splitlines()[0])

with patch.object(review_hold, "request_kept_delivery", side_effect=accept):
    sys.exit(detached_runs.main(sys.argv[1:]))
""")
        launcher.chmod(0o755)
        path = self.record(["true"], run_id="old-waiter")
        write_text_atomic(path.with_suffix(".exit"), "0\n")
        for record, watch, expected in ((str(path), "watch", "Detached run: old-waiter\n"), ("", "", "")):
            result = process_supervisor.run(
                [sys.executable, "-IS", "-c", OLD_FINISH_LAUNCH, str(launcher), str(entry), record, watch],
                timeout=TEST_HANG_GUARD_SECS,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, expected)
        saved = worker_lifecycle.read_json_object(path)
        self.assertNotIn("delivery", saved)

    def test_old_delivery_commands_exit_without_changing_the_record_or_sending(self) -> None:
        path = self.finished_run("legacy", completion_pending=True)
        original = path.read_bytes()
        for args in (["deliver-finished", str(path), "--automatic"], ["finish-folder", str(path.parent), "3"],
                     ["finish-pending"], ["finish-pending", "3"], ["drain-results"], ["deliver", str(path)],
                     ["deliver-deferred", str(path)], ["deliver-deferred", str(path), "--complete"]):
            with self.subTest(args=args):
                self.assertEqual(detached_runs.main(args), 0)
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(self.sent, [])

    def test_old_finish_and_reap_options_keep_normal_delivery(self) -> None:
        path = self.record(["true"])
        write_text_atomic(path.with_suffix(".exit"), "0\n")
        self.assertEqual(detached_runs.main(["finish", str(path), "--save-only"]), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(detached_runs.main(["reap", "--session-dir", str(self.session), "--completion", str(path)]), 0)
        self.assertEqual(len(self.sent), 1)

    def test_reap_drops_an_old_pending_result_once_without_sending_it(self) -> None:
        path = self.finished_run("legacy", completion_pending=True, exit_code=4)
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            _ = detached_runs.reap_orphans(str(self.session))
            saved = worker_lifecycle.read_json_object(path)
            self.assertNotIn("completion_pending", saved)
            self.assertNotIn("delivery", saved)
            self.assertEqual(saved["exit_code"], 4)
            self.assertEqual(errors.getvalue(), "detached_runs: legacy: old pending result dropped\n")
        with contextlib.redirect_stderr(io.StringIO()) as repeated:
            _ = detached_runs.reap_orphans(str(self.session))
        self.assertEqual(self.sent, [])
        self.assertEqual(repeated.getvalue(), "")
        self.assertEqual(worker_lifecycle.read_json_object(path), saved)

    def test_reap_skips_old_results_with_a_delivery_or_acceptance_time(self) -> None:
        _ = self.finished_run("sent", completion_pending=True, delivery="sent: worker")
        _ = self.finished_run("accepted", completion_pending=True, delivered_at=1.0)
        _ = detached_runs.reap_orphans(str(self.session))
        self.assertEqual(self.sent, [])

    def test_reap_removes_only_the_selected_finished_runs_old_queue_links(self) -> None:
        queue = self.root / "state" / "detached-run-results"
        queue.mkdir(parents=True)
        first = self.finished_run("first")
        second = self.finished_run("second", worker="other")
        for path in (first, second):
            for suffix in (".delivery-job", ".json", ".signaled"):
                (queue / path.with_suffix(suffix).name).symlink_to(path)
        _ = detached_runs.reap_orphans(str(self.session), WORKER)
        self.assertEqual(sorted(item.name for item in queue.iterdir()),
                         ["second.delivery-job", "second.json", "second.signaled"])
        detached_runs.reap_orphan(second)
        self.assertEqual(list(queue.iterdir()), [])
        self.assertEqual(self.sent, [])

    def test_reap_keeps_the_failed_delivery_without_a_retry(self) -> None:
        path = self.finished_run("retry", completion_pending=True, delivery="failed: offline")
        with contextlib.redirect_stderr(io.StringIO()):
            detached_runs.reap_orphan(path)
        self.assertEqual(self.sent, [])
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], "failed: offline")
        self.assertNotIn("completion_pending", saved)

    def test_prune_removes_an_expired_record_with_an_old_pending_flag(self) -> None:
        path = self.finished_run("expired", completion_pending=True)
        self.assertEqual(detached_runs.prune_finished(path.parent), ["expired"])
        self.assertFalse(path.exists())

    def test_unfinished_admission_retries_before_the_queue_write(self) -> None:
        path = self.record(["true"])
        with patch.object(send, "_write_queue", side_effect=OSError("disk full")), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(finish(path, 0), detached_runs.FINISH_RETRY)
        self.assertEqual(worker_lifecycle.read_json_object(path)["status"], "running")
        self.assertFalse(self.sent)
        self.assertEqual(finish(path, 0), 0)
        self.assertEqual(worker_lifecycle.read_json_object(path)["status"], "finished")
        self.assertEqual(len(self.sent), 1)

    def test_unfinished_admission_keeps_the_result_when_the_once_write_fails(self) -> None:
        path = self.record(["true"])
        queue = send.queue_path(send.staff_queue_key(self.worker_id))
        with patch.object(send, "record_once_locked", side_effect=OSError("disk full")), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(finish(path, 0), detached_runs.FINISH_RETRY)
        first, = send.read_queue(queue)
        self.assertEqual(worker_lifecycle.read_json_object(path)["status"], "running")
        with patch.object(detached_runs, "_send_result", side_effect=InterruptedError("lost finisher")):
            self.assertEqual(finish(path, 0), detached_runs.FINISH_RETRY)
        repeated, = send.read_queue(queue)
        self.assertEqual(send.required_kept_id(repeated), send.required_kept_id(first))
        self.assertEqual(send.deliver_kept(self.worker_id), 0)
        self.assertEqual(len(self.sent), 1)

    def test_queue_write_precedes_finish_and_a_write_failure_leaves_the_run_pending(self) -> None:
        path = self.record(["true"])
        queue = send.queue_run_result

        def save(identity: staff.StaffId, run_id: str, text: str, *, after_stop: bool = False,
                 result_details: str = "",
                 result_pass: send.LinkedResultPass | send.ResultWithoutLink = send.ResultWithoutLink.OUTSIDE_PASS) -> None:
            self.assertEqual(worker_lifecycle.read_json_object(path)["status"], "running")
            queue(identity, run_id, text, after_stop=after_stop, result_details=result_details, result_pass=result_pass)
            raise OSError("interrupted after the queue write")

        with patch.object(send, "queue_run_result", side_effect=save), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(finish(path, 0), detached_runs.FINISH_RETRY)
        self.assertEqual(worker_lifecycle.read_json_object(path)["status"], "running")
        self.assertEqual(finish(path, 0), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("delivery", worker_lifecycle.read_json_object(path))

    def test_result_queue_retries_after_refusal_failure_or_exception(self) -> None:
        for outcome in ("closed", "absent", "refused", "failed", "raised"):
            with self.subTest(outcome=outcome):
                path = self.record(["true"], run_id=outcome)
                error = OSError("offline") if outcome == "raised" else send.Result(cast(send.Outcome, outcome), "offline")
                with (patch.object(send, "send", side_effect=[error]) as sender,
                      contextlib.redirect_stderr(io.StringIO())):
                    self.assertEqual(finish(path, 0), 0)
                    detached_runs.reap_orphan(path)
                sender.assert_called_once()
                saved = worker_lifecycle.read_json_object(path)
                self.assertEqual(saved["status"], "finished")
                self.assertNotIn("delivery", saved)
                mailbox = send.queue_path(send.staff_queue_key(self.worker_id))
                entry, = send.read_queue(mailbox)
                self.assertEqual(entry["key"], "detached-run:" + outcome)
                self.assertTrue(send.active_kept(entry))
                self.assertEqual(send.deliver_kept(self.worker_id), 0)
                self.assertFalse(send.read_queue(mailbox))

    def test_result_records_a_stopped_or_replaced_run(self) -> None:
        for name, code, reason, stopped in (("finished", 1, "", False), ("canceled", 143, "canceled", True),
                                            ("replaced", detached_runs.SUPERSEDED_STATUS, "", True)):
            with self.subTest(name=name):
                path = self.record(["true"], run_id=name)
                if reason:
                    self.update_record(path, stop_reason=reason, run_stop_committed=True)
                with patch.object(detached_runs, "_send_result"):
                    _ = finish(path, code)
                entry = next(row for row in send.read_queue(send.queue_path(send.staff_queue_key(self.worker_id)))
                             if row["key"] == "detached-run:" + name)
                self.assertEqual(entry.get("run_stopped", False), stopped)

    def test_signal_to_the_waiter_is_no_stop_of_the_run(self) -> None:
        for name, reason, stopped in (("signaled", "", False), ("canceled", "canceled", True)):
            with self.subTest(name=name):
                path = self.record(["true"], run_id=name)
                if reason:
                    self.update_record(path, stop_reason=reason, run_stop_committed=True)
                path.with_suffix(".signaled").touch()
                with patch.object(detached_runs, "_send_result"):
                    _ = finish(path, 143)
                entry = next(row for row in send.read_queue(send.queue_path(send.staff_queue_key(self.worker_id)))
                             if row["key"] == "detached-run:" + name)
                self.assertEqual(entry.get("run_stopped", False), stopped)
                self.assertIn("Result: STOPPED (exit 143)", entry["text"])

    def test_legacy_delivery_text_cannot_suppress_a_stop_result(self) -> None:
        self.set_pass("active", time.time())
        progress_history.link_dispatch_state(self.worker_id, self.session)
        for name, delivery in (("finish", "deferred: worker busy"), ("orphan", "submission failed: offline")):
            with self.subTest(name=name):
                path = self.record(["true"], run_id=name)
                self.update_record(path, stop_reason="canceled", pane_dispatch_id="pass-1", delivery=delivery)
                if name == "finish":
                    self.assertEqual(finish(path, 143), 0)
                else:
                    self.update_record(path, pid=DEAD_PID)
                    write_text_atomic(path.with_suffix(".exit"), "143\n")
                    detached_runs.reap_orphan(path)
                saved = worker_lifecycle.read_json_object(path)
                self.assertEqual(saved["status"], "finished")
                detached_runs.reap_orphan(path)
                self.assertEqual(len(self.sent), 1)
                self.sent.clear()

    def test_reap_keeps_the_pass_after_queuing_the_orphan_result_once(self) -> None:
        self.set_pass("active", time.time())
        progress_history.link_dispatch_state(self.worker_id, self.session)
        path = self.record(["true"], run_id="canceled")
        self.update_record(path, pid=DEAD_PID, stop_reason="canceled", run_stop_committed=True,
                           pane_dispatch_id="pass-1", delivery="deferred: worker busy")
        write_text_atomic(path.with_suffix(".exit"), "143\n")
        self.assertEqual(detached_runs.reap_orphans(str(self.session)), ["canceled"])
        self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
        self.assertIsInstance(progress_history.active_dispatch(self.worker_id, self.session), progress_history.ActiveDispatch)
        self.assertEqual(len(self.sent), 1)

    def test_committed_run_stop_survives_finish(self) -> None:
        names = ("run_stop_committed", "stop_pass_requested")
        for source, name in itertools.product(("record", "staged", "confirmed"), names):
            with self.subTest(source=source, name=name):
                run_id = f"{source}-{name}"
                path = self.record(["true"], run_id=run_id)
                fields = {"run_id": run_id, name: True, "stop_reason": "Check replaced"}
                if source == "record":
                    self.update_record(path, **fields)
                else:
                    suffix = (detached_runs.STAGED_STOP_SUFFIX if source == "staged"
                              else detached_run_record.CONFIRMED_STOP_SUFFIX)
                    write_text_atomic(path.with_suffix(suffix), json.dumps(fields))
                path.with_suffix(detached_runs.PENDING_STOP_SUFFIX).touch()
                if source != "staged":
                    self.assertTrue(detached_run_record.stop_committed(detached_run_record.read_detached_record(path)))
                    self.check_second_stop(path)
                self.assertEqual(finish(path, 143), 0)
                saved = worker_lifecycle.read_json_object(path)
                self.assertEqual(saved["status"], "finished")
                self.assertEqual({key: saved[key] for key in names if key in saved}, {name: True})
                self.assertFalse(path.with_suffix(detached_runs.PENDING_STOP_SUFFIX).exists())
                self.assertFalse(path.with_suffix(detached_runs.STAGED_STOP_SUFFIX).exists())
                self.check_second_stop(path)
                text = self.sent.pop()
                self.assertIn("Result: STOPPED (exit 143)", text)
                self.assertIn("Stop reason: Check replaced", text)

    def test_finish_merges_the_stop_names_from_disk(self) -> None:
        path = self.record(["true"])
        self.update_record(path, stop_reason="Check replaced", stop_pass_requested=True)
        saved = worker_lifecycle.read_json_object(path)
        del saved["stop_pass_requested"]
        saved["run_stop_committed"] = True

        def save_new_name(*_args: object, **_kwargs: object) -> None:
            # Give the writer an older copy than the record on disk.
            write_text_atomic(path, json.dumps(saved))

        with (patch.object(send, "queue_run_result", side_effect=save_new_name),
              patch.object(review_hold, "request_kept_delivery")):
            self.assertEqual(finish(path, 143), 0)
        merged = worker_lifecycle.read_json_object(path)
        self.assertIs(merged["run_stop_committed"], True)
        self.assertNotIn("stop_pass_requested", merged)
        self.assertEqual(merged["status"], "finished")

    def check_second_stop(self, path: Path) -> None:
        verify = MagicMock(return_value=detached_runs.CommandGroup(42, "fixture"))
        signal_group = MagicMock()
        self.assertFalse(detached_runs.stop_with_reason(path, "Second stop", verify_group=verify,
                                                       signal_group=signal_group))
        verify.assert_not_called()
        signal_group.assert_not_called()

    def test_stop_fields_require_true_and_ignore_retired_fields(self) -> None:
        path = self.finished_run("old", worker_park_confirmed=False, self_stop=True)
        original = path.read_bytes()
        self.assertEqual(finish(path, 0), 0)
        self.assertEqual(path.read_bytes(), original)
        for value in (False, 1, "true", None):
            with self.subTest(value=value):
                self.update_record(path, run_stop_committed=value, stop_reason="fixture", stop_pass_requested=True)
                with self.assertRaises(SystemExit):
                    _ = detached_run_record.read_detached_record(path)
                with self.assertRaises(worker_lifecycle.WorkerStateUnreadable):
                    _ = detached_run_record.read_detached_stop_fields(path, path.stem)

    def test_builds_refusal_clears_both_stop_names(self) -> None:
        scope: process_stop.RunSliceIdentity = {"unit": "fixture.slice", "path": "/fixture.slice",
                                                "device": 4, "inode": 9}
        for pending in (False, True):
            with self.subTest(pending=pending):
                path = self.record(["true"])
                self.update_record(path, command_slice=scope, run_stop_committed=True, stop_notice_id="notice",
                                   stop_reason="fixture", completion_after_slice_cleanup=True)
                if pending:
                    self.update_record(path, pending_hold_stop_requests=["a" * 32])
                _ = detached_run_record.read_detached_record(path)
                self.update_record(path, stop_pass_requested=True)
                with (patch.object(process_stop, "supported", return_value=True),
                      patch.object(process_stop, "slice_has_ended", return_value=False),
                      patch.object(detached_runs, "stop_builds_slice", side_effect=detached_runs.BuildsSliceStopRefused),
                      self.assertRaises(detached_runs.BuildsSliceStopRefused)):
                    _ = detached_runs.stop_command(path, "fixture", stop_notice_id="notice")
                if pending:
                    with (patch.object(process_stop, "slice_has_ended", return_value=True),
                          patch.object(process_stop, "release_slice")):
                        self.assertEqual(finish(path, 143), 0)
                    self.assertTrue(detached_run_record.confirms_hold_stop(path, path.stem, "a" * 32))
                saved = worker_lifecycle.read_json_object(path)
                self.assertNotIn("stop_pass_requested", saved)
                self.assertNotIn("run_stop_committed", saved)

    def test_finish_records_the_stop_when_the_result_send_raises(self) -> None:
        path = self.record(["true"], run_id="stopped")
        self.update_record(path, stop_reason="canceled", run_stop_committed=True)
        with (patch.object(send, "send", side_effect=OSError("offline")) as sender,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(finish(path, 143), 0)
        saved = worker_lifecycle.read_json_object(path)
        self.assertIn("offline", errors.getvalue())
        self.assertNotIn("delivery", saved)
        sender.assert_called_once()
        self.assertEqual(saved["status"], "finished")

    def test_finish_logs_a_send_exception_once_and_reap_does_not_send_again(self) -> None:
        path = self.record(["true"], run_id="interrupted")
        with (patch.object(send, "send", side_effect=OSError("offline\nnow")) as sender,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(finish(path, 0), 0)
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual(saved["status"], "finished")
            self.assertNotIn("delivery", saved)
            self.assertFalse(any(key.endswith("_pending") for key in saved))
            self.assertEqual(detached_runs.main(["finish", str(path)]), 0)
            detached_runs.reap_orphan(path)
        self.assertIn("offline", errors.getvalue())
        sender.assert_called_once()
        options = cast(send.Options, sender.call_args.args[0])
        assert options.kept_entry is not None
        self.assertEqual(options.kept_entry["key"], "detached-run:interrupted")
        self.assertEqual(worker_lifecycle.read_json_object(path), saved)

    def test_one_failed_orphan_send_does_not_block_the_next_result(self) -> None:
        for name in ("first", "second"):
            path = self.record(["true"], run_id=name)
            self.update_record(path, pid=DEAD_PID)
            write_text_atomic(path.with_suffix(".exit"), "0\n")
        attempts = [OSError("offline"), send.Result("sent", "fixture")]
        first = self.session / detached_runs.DETACHED_RUNS_DIR / "first.json"
        with (patch.object(send, "send", side_effect=attempts) as sender,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), ["first", "second"])
            self.assertNotIn("delivery", worker_lifecycle.read_json_object(first))
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
        self.assertIn("offline", errors.getvalue())
        self.assertEqual([(cast(send.Options, call.args[0]).text or "").splitlines()[0] for call in sender.call_args_list],
                         ["Detached run: first", "Detached run: second"])
        self.assertNotIn("delivery", detached_run_record.read_detached_record(first.with_name("second.json")))

    def test_failure_and_done_message_rules(self) -> None:
        path = self.record(["/bin/sh", "-c", "exit 4"], run_id="failed")
        record = self.supervise(path)
        self.assertIn("Result: FAIL (exit 4)", cast(list[str], self.pending()["messages"])[0])
        self.assertEqual(record.get("exit_code"), 4)
        done = self.root / "done.txt"
        _ = done.write_text("Stage 2: go", encoding="utf-8")
        reason = "stopped for service deploy; run again after the release"
        (session_staff.inbox_path(self.worker_id)).unlink()
        path = self.record([
            sys.executable, "-c",
            "import json, sys; from pathlib import Path; path = Path(sys.argv[1]); "
            + "record = json.loads(path.read_text()); record['stop_reason'] = sys.argv[2]; "
            + "path.write_text(json.dumps(record)); raise SystemExit(143)",
            str(self.session / detached_runs.DETACHED_RUNS_DIR / "r1.json"), reason,
        ], done=str(done))
        record = self.supervise(path)
        message, = cast(list[str], self.pending()["messages"])
        self.assertIn("Result: STOPPED (exit 143)", message)
        self.assertIn(f"Stop reason: {reason}", message)
        self.assertEqual(record.get("stop_reason"), reason)
        (session_staff.inbox_path(self.worker_id)).unlink()
        record = self.supervise(self.record(["false"], run_id="fail-done", done=str(done)))
        self.assertIn("Result: FAIL", cast(list[str], self.pending()["messages"])[0])
        session_staff.inbox_path(self.worker_id).unlink()
        _ = self.supervise(self.record(["true"], run_id="pass-done", done=str(done)))
        self.assertEqual(self.pending()["messages"], ["Stage 2: go"])

    def test_stop_reason_after_supervisor_completion_preserves_the_saved_result(self) -> None:
        path = self.record([sys.executable, "-c", "raise SystemExit(4)"])
        writer_progress, writer_finished = Event(), Event()
        guard = LauncherHangGuard("stop reason after supervisor completion")
        reason = "stopped for service deploy; run again after the release"
        flock = fcntl.flock
        completed = cast(dict[str, object], json.loads(path.read_text()))
        completed.update(status="finished", exit_code=4, finished_at="2026-11-10T21:00:00+00:00", delivery="fixture")

        def observe_lock(descriptor: int, operation: int) -> None:
            if current_thread().name.startswith("stop-reason"):
                writer_progress.set()
            flock(descriptor, operation)

        def save_reason() -> None:
            try:
                self.assertTrue(detached_runs.stop_with_reason(
                    path, reason, verify_group=lambda: detached_runs.CommandGroup(10, "2000"),
                    signal_group=lambda _group, _signum: None))
            finally:
                writer_finished.set()
                writer_progress.set()

        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="stop-reason") as executor:
            with detached_runs.record_lock(path), patch.object(fcntl, "flock", side_effect=observe_lock):
                writer = executor.submit(save_reason)
                self.assertTrue(writer_progress.wait(timeout=guard.remaining()))
                self.assertFalse(writer_finished.is_set())
                self.assertFalse(writer.done())
                write_text_atomic(path, json.dumps(completed))
                self.assertFalse(writer_finished.is_set())
            writer.result(timeout=guard.remaining())
        saved = cast(dict[str, object], json.loads(path.read_text()))
        self.assertEqual(saved["status"], "finished")
        self.assertEqual(saved["stop_reason"], reason)
        for field in ("exit_code", "finished_at", "delivery"):
            with self.subTest(field=field):
                self.assertEqual(saved[field], completed[field])

    def test_cancelled_stop_reason_is_absent_from_the_delivered_result(self) -> None:
        reason = "stopped for service deploy; run again after the release"
        record_lock = detached_runs.record_lock
        for timing, previous in (("before publication", ""), ("before publication", "stopped for an earlier hold"),
                                 ("during recheck", ""), ("during scope retry", "")):
            with self.subTest(cancellation=timing, previous=previous):
                session_staff.inbox_path(self.worker_id).unlink(missing_ok=True)
                path = self.record(["true"], run_id=f"cancel-{timing}-{bool(previous)}".replace(" ", "-"))
                cancelled = Event()
                if timing == "before publication":
                    if previous:
                        self.assertTrue(detached_runs.stop_with_reason(
                            path, previous, verify_group=lambda: detached_runs.CommandGroup(10, "2000"),
                            signal_group=lambda _group, _signum: None))

                    @contextlib.contextmanager
                    def cancel_before_save(path: Path) -> Generator[None]:
                        if not cancelled.is_set():
                            cancelled.set()
                            self.assertFalse(detached_runs.stop_with_reason(
                                path, reason, verify_group=detached_runs.CommandGroupUnverified,
                                signal_group=lambda _group, _signum: self.fail("a cancelled stop must not signal")))
                        with record_lock(path):
                            yield

                    with patch.object(detached_runs, "record_lock", side_effect=cancel_before_save):
                        record = self.supervise(path)
                else:
                    done = self.root / "done.txt"
                    _ = done.write_text("Result: PASS (exit 0)\nStage 2: go")
                    self.update_record(path, done_message_file=str(done), command_group=10, command_started="2000")
                    proc = self.root / f"proc-{timing.replace(' ', '-')}"
                    for pid, parent, start in ((100, 1, "1000"), (10, 100, "2000")):
                        directory = proc / str(pid)
                        directory.mkdir(parents=True)
                        _ = (directory / "stat").write_text(
                            f"{pid} (gate) S {parent} " + "0 " * 17 + start)
                    supervisor = build_hold.AuditProcess(
                        build_hold.ProcessIdentity(100, "1000"), 1, "python3",
                        ("python3", "detached_runs.py", "supervise", str(path)), str(self.root), {}, False)
                    gate = build_hold.AuditProcess(
                        build_hold.ProcessIdentity(10, "2000"), 100, "bash",
                        ("bash", "verify.sh", "check"), str(self.root), {}, False)
                    holder = build_hold.Holder("holder", datetime.now(timezone.utc), "service deploy",
                                               build_hold.UnknownReleaseEta(), "holder")
                    run = hold_enforcer.WaitingRun(gate, NoOwningSession())
                    guard = LauncherHangGuard("cancelled stop blocks supervisor publication")
                    rechecking, supervisor_record_section = Event(), Event()
                    write_attempted, supervisor_blocked = Event(), Event()
                    flock = fcntl.flock
                    read_start = build_hold.process_start_time

                    @contextlib.contextmanager
                    def observe_record_lock(path: Path) -> Generator[None]:
                        if current_thread().name.startswith("supervisor-race"):
                            supervisor_record_section.set()
                        with record_lock(path):
                            yield

                    def observe_flock(descriptor: int, operation: int) -> None:
                        if (current_thread().name.startswith("supervisor-race")
                                and supervisor_record_section.is_set()):
                            try:
                                flock(descriptor, operation | fcntl.LOCK_NB)
                            except BlockingIOError:
                                supervisor_blocked.set()
                                write_attempted.set()
                                flock(descriptor, operation)
                            else:
                                write_attempted.set()
                        else:
                            flock(descriptor, operation)

                    def reuse_at_recheck(pid: int, proc_root: Path = build_hold.PROC_ROOT) -> str:
                        if pid == 10 and path.with_suffix(".stop-staged").exists():
                            rechecking.set()
                            self.assertTrue(write_attempted.wait(timeout=guard.remaining()))
                            self.assertTrue(supervisor_blocked.is_set(), "the drain must hold the record lock")
                            _ = (proc / "10/stat").write_text("10 (reused) S 100 " + "0 " * 17 + "3000")
                            cancelled.set()
                        return read_start(pid, proc_root)

                    def supervise_at_recheck() -> detached_runs.RunRecord:
                        self.assertTrue(rechecking.wait(timeout=guard.remaining()))
                        return self.supervise(path)

                    prefix = ["fixture-scope"] if timing == "during scope retry" else []
                    hold_paths = {
                        "BUILD_HOLD_DIR": str(self.root / "holders"),
                        "BUILD_HOLD_RELEASE_DIR": str(self.root / "release"),
                        "BUILD_HOLD_ENFORCER_DIR": str(self.root / "enforcer"),
                        "BUILDLOG_DIR": str(self.root / "buildlog"),
                    }
                    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="supervisor-race") as executor, \
                         patch.dict(os.environ, hold_paths), \
                         patch.object(build_hold, "home_holds", return_value=build_hold.HomeHolds((holder,))), \
                         patch.object(detached_runs, "record_lock", side_effect=observe_record_lock), \
                         patch.object(fcntl, "flock", side_effect=observe_flock), \
                         patch.object(build_hold, "process_start_time", side_effect=reuse_at_recheck), \
                         patch.object(build_hold, "home_holds", return_value=build_hold.HomeHolds((holder,))), \
                         patch.object(hold_enforcer, "record_build"), patch.object(hold_enforcer, "set_stop_status"), \
                         patch.object(detached_runs, "scope_prefix", return_value=prefix), \
                         patch.object(waiter_fixture, "run_command", side_effect=[1, 0] if prefix else [0]) as run_command:
                        publication = executor.submit(supervise_at_recheck)
                        try:
                            result = hold_enforcer.stop_waiting_run(
                                run, holder, {10: gate, 100: supervisor}, proc,
                                supervisor_args=lambda pid, proc_root: supervisor.argv,
                                signal_process=lambda pid, signum: self.fail("a cancelled stop must not signal"),
                                signal_group=lambda pid, signum: self.fail("a cancelled stop must not signal"))
                            self.assertIsInstance(result, hold_enforcer.RunIdentityChanged)
                        finally:
                            rechecking.set()
                        record = publication.result(timeout=guard.remaining())
                        self.assertEqual(run_command.call_count, 2 if prefix else 1)
                        if prefix:
                            run_command.assert_called_with(["true"], ANY, Path(record["log"]))
                message, = cast(list[str], self.pending()["messages"])
                self.assertTrue(cancelled.is_set())
                self.assertNotIn(reason, message)
                if previous:
                    self.assertIn("Result: STOPPED (exit 0)", message)
                    self.assertEqual(record.get("stop_reason"), previous)
                    self.assertIn("Stop reason: " + previous, message)
                else:
                    self.assertIn("Result: PASS (exit 0)", message)
                    self.assertNotIn("stop_reason", record)
                if timing == "during recheck":
                    self.assertIn("Stage 2: go", message)

    def test_a_superseded_run_delivers_a_result_that_is_not_a_failure(self) -> None:
        done = self.root / "done.txt"
        _ = done.write_text("Stage 2: go", encoding="utf-8")
        record = self.supervise(self.record(["/bin/sh", "-c", "exit 76"], done=str(done)))
        message = cast(list[str], self.pending()["messages"])[0]
        self.assertIn("Result: SUPERSEDED (exit 76)", message)
        self.assertIn("nothing needs a repair", message)
        self.assertNotIn("FAIL", message)
        self.assertNotIn("Stage 2: go", message)
        self.assertEqual(record.get("exit_code"), 76)

    def test_a_gate_with_no_test_is_not_shown_as_a_pass(self) -> None:
        record = cast(detached_runs.RunRecord, json.loads(self.record(["true"]).read_text()))
        log = Path(record["log"])
        _ = log.write_text("affected: 0 of 9 modules\nNO TESTS: no test ran. This is not a pass.\n\n", encoding="utf-8")
        message = detached_runs.result_text(record, detached_runs.CompletedCommand(0))
        self.assertIn("Result: NO TESTS (exit 0; no test ran, not a pass)", message)
        self.assertNotIn("PASS (exit 0)", message)
        _ = log.write_text("NO TESTS: an earlier line\nGate passed\n", encoding="utf-8")
        self.assertIn("Result: PASS (exit 0)", detached_runs.result_text(record, detached_runs.CompletedCommand(0)))

    def test_stopped_results_keep_the_exit_instructions(self) -> None:
        record = cast(detached_runs.RunRecord, json.loads(self.record(["true"]).read_text()))
        record["stop_reason"] = "Build hold."
        cancellation = "verify.sh: cancelled — The worktree changed."
        _ = Path(record["log"]).write_text(cancellation + "\n" + "cleanup\n" * 30, encoding="utf-8")

        for code, instruction in ((76, "Read the newer call's result."), (77, "Resubmit after your edits.")):
            with self.subTest(code=code):
                message = detached_runs.result_text(record, detached_runs.CompletedCommand(code))
                self.assertIn(f"Result: STOPPED (exit {code})", message)
                self.assertIn("Stop reason: Build hold.", message)
                self.assertIn(instruction, message)
                if code == 77:
                    self.assertIn(cancellation, message)

    def test_a_line_over_codexs_input_limit_delivers_cut_under_the_cap(self) -> None:
        _ = write_config_fixture(self.root / "config/detached_runs.conf",
                                 "result_line_chars=200\nresult_text_chars=1800\n")
        limits = conf.read("detached_runs")
        line_chars = limits.whole("result_line_chars")
        text_chars = limits.whole("result_text_chars")
        script = "print('x' * 1_100_000)\nfor n in range(30): print(str(n) * 5_000)\nprint('last line')"
        _ = self.supervise(self.record([sys.executable, "-c", script]))
        message = cast(list[str], self.pending()["messages"])[0]
        self.assertLessEqual(len(message), text_chars)
        self.assertIn(f"{'29' * (line_chars // 2)} [cut: {10_000 - line_chars} more characters]", message)
        self.assertTrue(message.endswith("\nlast line"))
        _ = self.supervise(self.record([sys.executable, "-c", "print('x' * 1_100_000)"], run_id="long-line"))
        message = cast(list[str], self.pending()["messages"])[-1]
        self.assertIn(f"{'x' * line_chars} [cut: {1_100_000 - line_chars} more characters]", message)
        self.assertLessEqual(len(message), text_chars)

    def test_result_text_caps_the_total_size_including_the_header(self) -> None:
        config = self.root / "config/detached_runs.conf"
        _ = write_config_fixture(config, "result_line_chars=200\nresult_text_chars=1800\n")
        record = cast(detached_runs.RunRecord, json.loads(self.record(["true"]).read_text()))
        record["label"] = "verification " * 1_000
        _ = Path(record["log"]).write_text("line " * 1_000 + "\n" + ("x" * 5_000 + "\n") * 20 + "last line\n")

        text = detached_runs.result_text(record, detached_runs.CompletedCommand(1))

        self.assertLessEqual(len(text), 1_800)
        self.assertIn("Result: FAIL (exit 1)", text)
        self.assertIn(f"Log: {record['log']}", text)
        self.assertTrue(text.endswith("\nlast line"))

        _ = write_config_fixture(config, "result_line_chars=100\nresult_text_chars=1200\n")
        text = detached_runs.result_text(record, detached_runs.CompletedCommand(1))
        self.assertLessEqual(len(text), 1_200)
        self.assertIn(f"{'x' * 100} [cut: {5_000 - 100} more characters]", text)
        self.assertIn("Result: FAIL (exit 1)", text)
        self.assertIn(f"Log: {record['log']}", text)
        self.assertTrue(text.endswith("\nlast line"))

    def test_result_text_collapses_consecutive_memory_wait_lines_before_taking_the_tail(self) -> None:
        record = cast(detached_runs.RunRecord, json.loads(self.record(["true"]).read_text()))
        lines = ["first diagnostic", *(f"still waiting for memory: {n}" for n in range(30)),
                 "second diagnostic", "still waiting for memory: retry", "still waiting for memory: ready", "last line"]
        _ = Path(record["log"]).write_text("\n".join(lines))

        text = detached_runs.result_text(record, detached_runs.CompletedCommand(0))

        self.assertIn("first diagnostic", text)
        self.assertIn("second diagnostic", text)
        self.assertEqual([line for line in text.splitlines() if line.startswith("still waiting for memory")],
                         ["still waiting for memory: 29", "still waiting for memory: ready"])
        self.assertTrue(text.endswith("\nlast line"))


    # Criterion 3: the server and thread change between start and finish.

    # Criterion 4: no launcher sends the result to the director; an attached launcher holds it.


    def test_a_record_without_a_pid_counts_as_live_only_at_first(self) -> None:
        path = self.record(["true"])
        record = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        record["pid"] = 0
        _ = path.write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
        record["started_at"] = time.time() - 120
        _ = path.write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(detached_runs.reap_orphans(str(self.session)), ["r1"])


@dataclass(frozen=True)
class StoppedDiagnosticFixture:
    agent: test_worker.DispatchAgent
    row: staff.StaffRow
    pane: str
    dispatch: str
    detached_record: Path
    diagnostics: Path


@dataclass(frozen=True)
class StoppedPanePass:
    agent: test_worker.DispatchAgent
    row: staff.StaffRow
    pane: str
    dispatch: str
    reply: Path
    detached_record: Path


class PaneRunDeliveryTests(unittest.TestCase):
    fixture: pane_support.WorkerPaneTests = pane_support.WorkerPaneTests()
    transport: contextlib.ExitStack  # pyright: ignore[reportUninitializedInstanceVariable]
    result_sender: contextlib.ExitStack  # pyright: ignore[reportUninitializedInstanceVariable]
    inputs: list[tuple[str, str]] = []
    notices: list[tuple[str, str]] = []
    interrupt_after_input: bool = False
    defer_transcript: bool = False
    pending_transcripts: list[tuple[Path, str]] = []
    real_request: staticmethod[[staff.StaffId], bool] = staticmethod(review_hold.request_kept_delivery)
    real_start: staticmethod[[staff.StaffId], bool] = staticmethod(review_hold.start_kept_delivery)

    @override
    def setUp(self) -> None:
        self.fixture = set_up_fixture(self.addCleanup, pane_support.WorkerPaneTests())
        self.enterContext(patch.dict(os.environ, {"DEVTOOLS_TEST_RUN_FOLDER": str(self.fixture.root)}))
        _ = self.enterContext(patch.object(detached_runs, "_launch_start_cleanup",
                                           side_effect=finish_fixture_start_cleanup))
        self.inputs = []
        self.notices = []
        self.defer_transcript = False
        self.pending_transcripts = []
        process_args = detached_run_process.process_args

        def fixture_arguments(pid: int) -> list[str] | detached_run_process.ProcessCommandText | detached_run_process.ProcessArgumentsUnavailable | detached_run_process.ProcessAbsent:
            if pid == DEAD_PID:
                return detached_run_process.ProcessAbsent()
            return process_args(pid)

        _ = self.enterContext(patch.object(detached_run_process, "process_args", side_effect=fixture_arguments))
        config = self.fixture.root / "conf"
        for name in ("detached_runs", "send", "postmaster", "codex_daemon", "shutdown"):
            _ = copy_config_file_fixture(Path(__file__).resolve().parents[2] / f"config/{name}.conf",
                                         config / f"{name}.conf")
        for name, keys in (("send", {"delivery_timeout", "kill_grace", "remote_transport_seconds",
                                     "waits_review_seconds", "caller_margin_seconds"}),
                           ("postmaster", {"wait_seconds", "claim_grace_seconds", "poll_seconds"}),
                           ("codex_daemon", {"timeout_seconds"})):
            path = config / f"{name}.conf"
            write_text_atomic(path, "\n".join(line.split("=", 1)[0] + "=0.001"
                                             if line.split("=", 1)[0] in keys else line
                                             for line in path.read_text().splitlines()) + "\n")
        self.run_dir.mkdir()
        write_text_atomic(self.run_dir / unit_runs.STATE_FILE, json.dumps({"owner_staff_id": self.fixture.parent.id}))
        _ = staff.set_run(self.fixture.parent.id, staff.OpenRun(self.run_dir))
        server_run = self.fixture.world.run

        def input_line(*arguments: str, deadline: float = math.inf) -> str:
            if arguments[:2] == ("agent", "prompt"):
                pane, text = arguments[2:4]
                pid = self.fixture.world.foreground[pane][0]
                identity = self.fixture.world.processes[pid].current_identity
                row = staff.snapshot().by_current_session(identity)
                assert row is not None
                backend = staff.backend(row)
                assert isinstance(backend, (staff.ClaudeBackend, staff.CodexBackend))
                source = worker_admission.transcript_source(row, backend)
                entry = json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"
                if self.defer_transcript:
                    self.pending_transcripts.append((source, entry))
                else:
                    write_text_atomic(source, source.read_text() + entry)
                self.inputs.append((pane, text))
                if self.interrupt_after_input:
                    raise SystemExit("delivery interrupted after pane input")
            return server_run(*arguments, deadline=deadline)

        _ = self.enterContext(patch.object(self.fixture.world, "run", input_line))
        _ = self.enterContext(patch.object(send, "STATE", self.fixture.root / "messages"))
        _ = self.enterContext(patch.object(review_hold, "request_kept_delivery", side_effect=send.deliver_kept))
        _ = self.enterContext(patch.object(review_hold, "start_kept_delivery"))
        self.transport = self.enterContext(contextlib.ExitStack())
        _ = self.transport.enter_context(patch.object(send, "_send", self.holder_notice))

        ordinary = send.send
        def send_fixture(options: send.Options) -> send.Result:
            if options.sender == "detached-runs":
                self.inputs.append((options.to.removeprefix("staff:"), options.text or ""))
                return send.Result("sent", "fixture")
            return ordinary(options)
        self.result_sender = self.enterContext(contextlib.ExitStack())
        _ = self.result_sender.enter_context(patch.object(send, "send", side_effect=send_fixture))

    def holder_notice(self, options: send.Options, *,
                      membership: staff.StaffSnapshot | None = None) -> send.Result:
        del membership
        self.notices.append((options.to, options.text or ""))
        return send.Result("sent", "holder received the result")

    @property
    def run_dir(self) -> Path:
        return self.fixture.root / "run"

    def record(self, row: staff.StaffRow, run_id: str = "pane-result") -> detached_runs.RunRecord:
        runs = self.run_dir / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir(exist_ok=True)
        log = runs / f"{run_id}.log"
        write_text_atomic(log, "private verification output\n")
        record: detached_runs.RunRecord = {"run_id": run_id, "status": "running", "session_dir": str(self.run_dir),
                "worker": row.name, "staff_id": row.id, "label": "fixture gate", "command": ["true"],
                "log": str(log), "started_at": time.time(), "pid": 0,
                "director_dir": str(self.run_dir), "done_message_file": ""}
        write_text_atomic(log.with_suffix(".json"), json.dumps(record))
        return record

    def record_confirmed_group_stop(
        self, path: Path, reason: str, *,
        signal_group: Callable[[detached_runs.CommandGroup, int], None] = lambda _group, _signal: None,
    ) -> bool:
        """Create the confirmed group record used by the delivery fixtures."""
        group = detached_runs.command_group(path)
        if group is None:
            self.fail("the fixture has no command group")
        return detached_runs.stop_with_reason(
            path, reason, verify_group=lambda: group,
            signal_group=lambda pid, number: signal_group(detached_runs.CommandGroup(pid, group.started), number),
            index_stop=True)
    def test_detached_callers_use_current_native_sessions_from_staff(self) -> None:
        families: tuple[tuple[Literal["claude", "codex"], str], ...] = (
            ("claude", "CLAUDE_CODE_SESSION_ID"), ("codex", "CODEX_THREAD_ID"))
        for family, variable in families:
            with self.subTest(family=family):
                row = self.fixture.worker("worker-" + family, family=family)
                before = self.fixture.staff_state()
                with patch.dict(os.environ, {"CODEX_THREAD_ID": row.current_session}), \
                        patch.object(staff, "local_snapshot", wraps=staff.local_snapshot) as read:
                    caller = detached_runs.caller_from_environment({variable: row.current_session, "UNIT_RUN_DIR": str(self.run_dir)})
                self.assertEqual(read.call_count, 1)
                self.assertEqual(self.fixture.staff_state(), before)
                self.assertIsInstance(caller, detached_runs.PaneCaller)
                assert isinstance(caller, detached_runs.PaneCaller)
                self.assertEqual((caller.session_dir, caller.name, caller.staff_id), (str(self.run_dir), row.name, row.id))
                with patch.dict(os.environ, {"CODEX_THREAD_ID": row.id}):
                    self.assertIsInstance(detached_runs.caller_from_environment({variable: row.id}), detached_runs.NotDetachedWorker)

    def begin_pane_pass(self, row: staff.StaffRow, *, history: Path | None = None) -> tuple[str, Path]:
        prompt = self.fixture.root / "assignment.txt"
        reply = self.fixture.root / "reply.txt"
        write_text_atomic(prompt, "Run the private command.")
        state = self.run_dir / unit_runs.STATE_FILE
        write_text_atomic(state, json.dumps({
            "owner_staff_id": self.fixture.parent.id,
            "history_file": str(history or self.fixture.root / "history.jsonl"),
            "open_phases": [{"id": "40", "instance_id": "private-phase", "status": "active"}],
        }))
        dispatch = progress_history.begin_dispatch(self.run_dir, slot=row.name, phase="40", role="impl",
            worker_name=row.name, worker_id=row.id, launcher_command=["private-launcher"], prompt=prompt,
            kind="impl", lens="")
        progress_history.save_dispatch_delivery(self.run_dir, dispatch,
            pass_recorder.DispatchDelivery(str(prompt), dispatch, str(reply)))
        return dispatch, reply

    def test_unknown_pass_ownership_keeps_the_result_out_of_the_open_pane(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        record = self.record(row, "unknown-owner")
        record.update(pid=DEAD_PID, pane_dispatch_id={"unavailable": "No dispatch evidence."})
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        self.assertEqual(finish(path, 23), 0)
        owner = send.staff_queue_key(row.id)
        queued, = send.read_queue(send.queue_path(owner))
        self.assertIs(queued.get("result_pass"), False)
        self.assertFalse(send.pending(owner))
        self.assertFalse(self.inputs)

    def test_prune_reads_each_worker_queue_once_for_multiple_finished_runs(self) -> None:
        runs = self.run_dir / detached_runs.DETACHED_RUNS_DIR
        queues: list[Path] = []
        for name in ("alpha", "beta"):
            row = self.fixture.worker(name, family="codex")
            queues.append(send.queue_path(send.staff_queue_key(row.id)))
            for suffix in ("pending", "accepted"):
                record = self.record(row, name + "-" + suffix)
                record.update(status="finished", pane_dispatch_id="pass-" + name,
                              finished_at="2000-01-01T00:00:00+00:00")
                write_text_atomic(Path(record["log"]).with_suffix(".json"), json.dumps(record))
            send.queue_run_result(row.id, name + "-pending", "Result: PASS",
                                  result_pass=send.LinkedResultPass("pass-" + name))
        with patch.object(send, "read_queue", wraps=send.read_queue) as read:
            self.assertEqual(detached_runs.prune_finished(runs), ["alpha-accepted", "beta-accepted"])
        self.assertCountEqual([item.args[0] for item in read.call_args_list], queues)

    def test_cancel_after_resume_keeps_the_result_until_the_director_accepts(self) -> None:
        for outcome in (send.DirectorHandoff.RETRY, send.DirectorHandoff.ACCEPTED):
            with self.subTest(outcome=outcome):
                name = outcome.name.lower()
                row = self.fixture.worker(name, family="codex")
                dispatch, _ = self.begin_pane_pass(row)
                record = self.record(row, name)
                record.update(status="finished", pane_dispatch_id=dispatch, finished_at="2000-01-01T00:00:00+00:00")
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))
                send.queue_run_result(row.id, name, "Result: PASS", result_pass=send.LinkedResultPass(dispatch))
                queue = send.queue_path(send.staff_queue_key(row.id))
                entry, = send.read_queue(queue)
                deadline = datetime.fromtimestamp(entry.get("kept_notice_at", 0), timezone.utc)
                with (patch.object(send, "now", return_value=deadline),
                      patch.object(send, "hand_off_kept", return_value=send.DirectorHandoff.RETRY) as first,
                      patch.object(send, "keep_for_reader", return_value=send.ReaderNoticeRequested("kept", "queued"))):
                    send.release_kept(row.id, {})
                    first.assert_called_once()
                parked, = send.read_queue(queue)
                self.assertFalse(send.active_kept(parked))
                with patch.object(review_hold, "request_kept_delivery"):
                    send.resume_run_results(row.id)
                resumed, = send.read_queue(queue)
                self.assertTrue(send.active_kept(resumed))
                self.assertEqual(progress_history.cancel_worker_passes(self.run_dir, row.id), 1)
                limit = datetime.fromtimestamp(resumed.get("kept_notice_at", 0), timezone.utc)
                with (patch.object(send, "hand_off_kept", return_value=outcome) as second,
                      patch.object(send, "keep_for_reader", return_value=send.ReaderNoticeRequested("kept", "queued"))):
                    _ = send.deliver_kept(row.id)
                    self.assertFalse(self.inputs)
                    self.assertEqual(send.read_queue(queue), [resumed])
                    second.assert_not_called()
                    retries: dict[staff.StaffId, float] = {}
                    with patch.object(send, "now", return_value=limit):
                        send.release_kept(row.id, retries)
                    assert "kept_receipt" in parked
                    second.assert_called_once_with(ANY, ANY, parked["kept_receipt"], 0)
                    self.assertNotIn(row.id, retries)
                if outcome is send.DirectorHandoff.ACCEPTED:
                    self.assertFalse(send.read_queue(queue))
                    self.assertIn(name, detached_runs.prune_finished(path.parent))
                else:
                    saved, = send.read_queue(queue)
                    self.assertFalse(send.active_kept(saved))
                    self.assertEqual(saved["text"], "Result: PASS")
                    self.assertNotIn(name, detached_runs.prune_finished(path.parent))

    def test_pass_end_releases_parked_results_for_pruning(self) -> None:
        for action in ("complete", "cancel", "replace", "failed", "resume"):
            with self.subTest(action=action):
                row = self.fixture.worker(action, family="codex")
                dispatch, _ = self.begin_pane_pass(row)
                record = self.record(row, action)
                record.update(status="finished", pane_dispatch_id=dispatch, finished_at="2000-01-01T00:00:00+00:00")
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))
                send.queue_run_result(row.id, action, "Result: PASS", result_pass=send.LinkedResultPass(dispatch))
                queue = send.queue_path(send.staff_queue_key(row.id))
                entry, = send.read_queue(queue)
                deadline = datetime.fromtimestamp(entry.get("kept_notice_at", 0), timezone.utc)
                handoff = send.DirectorHandoff.RETRY if action == "failed" else send.DirectorHandoff.ACCEPTED
                with (patch.object(send, "now", return_value=deadline), contextlib.redirect_stderr(io.StringIO()),
                      patch.object(send, "hand_off_kept", return_value=handoff), patch.object(send, "keep_for_reader")):
                    send.release_kept(row.id, {})
                parked, = send.read_queue(queue)
                self.assertFalse(send.active_kept(parked))
                self.assertNotIn(action, detached_runs.prune_finished(path.parent))
                if action == "failed":
                    progress_history.complete_dispatch(self.run_dir, row.name, dispatch)
                    self.assertEqual(send.read_queue(queue), [parked])
                    self.assertNotIn(action, detached_runs.prune_finished(path.parent))
                    continue
                if action == "resume":
                    def close_during_delivery(*_args: object) -> send.Result:
                        progress_history.complete_dispatch(self.run_dir, row.name, dispatch)
                        active, = send.read_queue(queue)
                        self.assertTrue(send.active_kept(active))
                        return send.Result("retry", "The worker closed.")

                    with patch.object(send, "send_worker_result", side_effect=close_during_delivery) as attempt:
                        send.resume_run_results(row.id)
                        attempt.assert_called_once()
                    resumed, = send.read_queue(queue)
                    limit = datetime.fromtimestamp(resumed.get("kept_notice_at", 0), timezone.utc)
                    with patch.object(send, "now", return_value=limit), patch.object(send, "hand_off_kept") as second:
                        send.release_kept(row.id, {})
                        second.assert_not_called()
                elif action == "complete":
                    progress_history.complete_dispatch(self.run_dir, row.name, dispatch)
                elif action == "cancel":
                    self.assertEqual(progress_history.cancel_worker_passes(self.run_dir, row.id), 1)
                else:
                    _ = self.begin_pane_pass(row)
                self.assertFalse(send.read_queue(queue))
                self.assertIn(action, detached_runs.prune_finished(path.parent))
                self.assertFalse(path.exists())

    def stopped_result(self, name: str) -> tuple[staff.StaffRow, str, Path, datetime]:
        """Queue the result of a stopped run for an open pass and return its notice time."""
        # A slow machine must not end a release before its last write.
        _ = self.enterContext(patch.object(review_hold, "batch_retry_seconds", return_value=3600))
        row = self.fixture.worker(name, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        record = self.record(row, name)
        record.update(status="finished", pane_dispatch_id=dispatch)
        write_text_atomic(Path(record["log"]).with_suffix(".json"), json.dumps(record))
        send.queue_run_result(row.id, name, "Detached run: " + name, run_stopped=True, result_pass=send.LinkedResultPass(dispatch))
        queue = send.queue_path(send.staff_queue_key(row.id))
        entry, = send.read_queue(queue)
        return row, dispatch, queue, datetime.fromtimestamp(entry.get("kept_notice_at", 0), timezone.utc)

    @contextlib.contextmanager
    def interrupt_after_notice(self, error: BaseException) -> Generator[None]:
        """Stop a release after the duty has the notice and before the row changes."""
        tell = send.give_result_to_duty

        def interrupted(entry: send.QueuedMessage, reason: str, membership: staff.StaffSnapshot) -> send.Result:
            _ = tell(entry, reason, membership)
            raise error

        with patch.object(send, "give_result_to_duty", interrupted):
            yield

    def duty_copies(self, name: str) -> int:
        """Count the saved notices of one result. This staff has no duty holder, so each notice waits for a reader."""
        path = send.queue_path(send.staff_queue_key(send.PENDING_READER))
        return sum("Detached run: " + name in entry["text"] for entry in send.read_queue(path)) if path.exists() else 0

    def test_pass_end_gives_the_stopped_result_to_the_duty_once(self) -> None:
        for action in ("complete", "replace", "stop"):
            with self.subTest(action=action):
                row, dispatch, queue, deadline = self.stopped_result(action)
                with (patch.object(send, "now", return_value=deadline), contextlib.redirect_stderr(io.StringIO()),
                      patch.object(send, "hand_off_kept") as parent):
                    if action == "stop":
                        with self.interrupt_after_notice(KeyboardInterrupt()), self.assertRaises(KeyboardInterrupt):
                            send.release_kept(row.id, {})
                        self.assertEqual([send.active_kept(entry) for entry in send.read_queue(queue)], [True])
                        self.assertEqual(self.duty_copies(action), 1)
                    send.release_kept(row.id, {}, ready=action == "stop")
                    parked, = send.read_queue(queue)
                    self.assertFalse(send.active_kept(parked))
                    self.assertEqual(self.duty_copies(action), 1)
                    if action == "replace":
                        _ = self.begin_pane_pass(row)
                    else:
                        progress_history.complete_dispatch(self.run_dir, row.name, dispatch)
                    parent.assert_not_called()
                self.assertFalse(send.read_queue(queue))
                self.assertEqual(self.duty_copies(action), 1)
                self.assertFalse(self.notices)

    def test_failed_duty_notice_keeps_the_stopped_result(self) -> None:
        for action in ("complete", "replace"):
            with self.subTest(action=action):
                row, dispatch, queue, deadline = self.stopped_result(action)
                with patch.object(send, "now", return_value=deadline), contextlib.redirect_stderr(io.StringIO()):
                    with patch.object(send, "save_failed_message", side_effect=OSError("disk")):
                        send.release_kept(row.id, {})
                    kept, = send.read_queue(queue)
                    self.assertTrue(send.active_kept(kept))
                    self.assertEqual(self.duty_copies(action), 0)
                    # The next release tries the notice again.
                    send.release_kept(row.id, {}, ready=True)
                    self.assertEqual(self.duty_copies(action), 1)
                    if action == "replace":
                        _ = self.begin_pane_pass(row)
                    else:
                        progress_history.complete_dispatch(self.run_dir, row.name, dispatch)
                self.assertFalse(send.read_queue(queue))
                self.assertEqual(self.duty_copies(action), 1)
                self.assertFalse(self.notices)

    def test_release_after_the_pass_end_removes_an_active_stopped_result(self) -> None:
        for action in ("complete", "replace"):
            with self.subTest(action=action):
                row, dispatch, queue, deadline = self.stopped_result(action)
                retries: dict[staff.StaffId, float] = {}
                with patch.object(send, "now", return_value=deadline), contextlib.redirect_stderr(io.StringIO()):
                    with self.interrupt_after_notice(TimeoutError("deadline passed")):
                        send.release_kept(row.id, retries)
                    self.assertIn(row.id, retries)
                    if action == "replace":
                        _ = self.begin_pane_pass(row)
                    else:
                        progress_history.complete_dispatch(self.run_dir, row.name, dispatch)
                    self.assertEqual([send.active_kept(entry) for entry in send.read_queue(queue)], [True])
                    send.release_kept(row.id, retries, ready=True)
                self.assertFalse(send.read_queue(queue))
                self.assertEqual(self.duty_copies(action), 1)
                self.assertFalse(self.notices)

    def test_stopped_result_without_its_pass_does_not_stop_the_next_result(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        send.queue_run_result(row.id, "stopped", "Detached run: stopped", run_stopped=True,
                              result_pass=send.LinkedResultPass("older-pass"))
        with contextlib.redirect_stderr(io.StringIO()) as error:
            _ = send.deliver_kept(row.id)
            record = self.record(row, "normal")
            record.update(status="finished", pane_dispatch_id=dispatch)
            write_text_atomic(Path(record["log"]).with_suffix(".json"), json.dumps(record))
            send.queue_run_result(row.id, "normal", "Detached run: normal", result_pass=send.LinkedResultPass(dispatch))
            _ = send.deliver_kept(row.id)
            self.assertEqual([body for _, body in self.inputs], ["Detached run: normal"])
            for _ in range(2):
                send.release_kept(row.id, {}, ready=True)
        self.assertEqual(error.getvalue().count("deliver-kept: stopped: the worker pass does not match the detached result\n"), 1)
        waiting, = send.read_queue(send.queue_path(send.staff_queue_key(row.id)))
        self.assertEqual(waiting["key"], "detached-run:stopped")
        self.assertFalse(self.notices)

    def test_canceled_pass_gives_its_active_stopped_result_to_the_duty(self) -> None:
        row, _, queue, _ = self.stopped_result("canceled-pass")
        self.assertEqual(progress_history.cancel_worker_passes(self.run_dir, row.id), 1)
        entry, = send.read_queue(queue)
        self.assertTrue(send.active_kept(entry))
        with patch.object(send, "hand_off_kept") as parent:
            _ = send.deliver_kept(row.id)
            parent.assert_not_called()
        self.assertFalse(send.read_queue(queue))
        self.assertFalse(self.inputs)
        self.assertEqual(self.duty_copies("canceled-pass"), 1)
        self.assertFalse(self.notices)

    def test_notifier_finds_worker_results_without_wake_records(self) -> None:
        inbox = self.fixture.root / "restart"
        inbox.mkdir()
        with (patch.object(review_hold, "release_inbox", return_value=inbox),
              patch.object(review_hold, "start_kept_delivery", self.real_start),
              (inbox / "owner").open("a") as owner):
            fcntl.flock(owner, fcntl.LOCK_EX)
            for name in ("active", "parked", "stopped"):
                row = self.fixture.worker(name, family="codex")
                send.queue_run_result(row.id, name, "Detached run: " + name, after_stop=name == "stopped")
                if name == "parked":
                    path = send.queue_path(send.staff_queue_key(row.id))
                    entry, = send.read_queue(path)
                    _ = entry.pop("kept_after_busy", None)
                    write_text_atomic(path, json.dumps({"run_result_v1": entry}) + "\n")
                review_hold.clear_kept_mark(row.id)
            self.assertEqual(send.release_entry(["check-reply-timers"]), 0)
            _ = send.drain_release_requests(inbox, retries={})
            with self.subTest(name="active"):
                self.assertEqual([body for _, body in self.inputs], ["Detached run: active"])
            for name in ("parked", "stopped"):
                with self.subTest(name=name):
                    self.assertTrue(any("Detached run: " + name in body for _, body in self.notices))

    def test_a_successful_second_result_does_not_delay_the_first(self) -> None:
        row = self.fixture.worker("pair", family="codex")
        retries: dict[staff.StaffId, float] = {}
        at = send.now()
        with patch.object(send, "now", return_value=at) as clock:
            send.queue_run_result(row.id, "A", "Detached run: A")
            deliver = send.send_worker_result

            def arrive(member: staff.StaffRow, entry: send.QueuedMessage, receipt: str) -> send.Result:
                send.queue_run_result(row.id, "B", "Detached run: B")
                clock.return_value = at + timedelta(seconds=3)
                return deliver(member, entry, receipt)

            with (worker_panes.worker_lock(self.fixture.parent.id, staff.WorkerName.parse(row.name)),
                  patch.object(send, "send_worker_result", arrive),
                  patch.object(detached_results, "retry_pane_change", return_value=False)):
                send.release_kept(row.id, retries, ready=True)
            clock.return_value = at + timedelta(seconds=65)
            send.release_kept(row.id, retries, ready=True)
            self.assertCountEqual([body for _, body in self.inputs], ["Detached run: B", "Detached run: A"])

    def test_parked_result_retries_when_the_parent_pane_returns(self) -> None:
        for case in ("unowned", "launch", "restored-launch", "retry-launch", "changing", "interrupted", "parent-absent", "lost-report", "repeat", "lock", "refusal",
                     "staff-expiry", "staff-outage", "copy-limit", "custom", "active", "unlinked",
                     "write-error", "parked-queue", "early-outage", "partial-staff", "notice-write",
                     "worker-back", "director-back", "duty-failed", "duty-saved", "old-park"):
            with self.subTest(case=case):
                self.check_parked_retry(case)

    def check_parked_retry(self, case: str) -> None:
        self.inputs.clear()
        self.notices.clear()
        row = self.fixture.worker(case, family="codex")
        record = self.record(row, case)
        record["pid"] = DEAD_PID
        if case not in ("unowned", "launch", "retry-launch", "unlinked", "early-outage", "partial-staff", "notice-write",
                     "worker-back", "director-back", "duty-failed", "duty-saved"):
            dispatch, _ = self.begin_pane_pass(row)
            record["pane_dispatch_id"] = dispatch
            if case != "active":
                launch = progress_history.ParkedWorkerLaunch(row.current_session, "codex", "fixture-model", "", "", "", "")
                self.assertTrue(progress_history.record_worker_park(self.run_dir, row.id, dispatch, dispatch, launch=launch))
        path = Path(record["log"]).with_suffix(".json")
        if case == "custom":
            done = path.with_suffix(".done")
            write_text_atomic(done, "The custom check passed.")
            record["done_message_file"] = str(done)
        write_text_atomic(path, json.dumps(record))
        if case == "lock":
            with patch.object(detached_runs, "_send_result", side_effect=InterruptedError("lost finisher")):
                self.assertEqual(finish(path, 23), detached_runs.FINISH_RETRY)
            peers = [self.fixture.worker(name, family="codex") for name in ("east", "west")]
            for peer in peers:
                send.queue_run_result(peer.id, peer.name, "Detached run: " + peer.name)
            peer_retries: dict[staff.StaffId, float] = {}
            at = send.now()
            with patch.object(send, "now", return_value=at) as clock:
                with worker_panes.worker_lock(self.fixture.parent.id, staff.WorkerName.parse(row.name)):
                    clock.return_value = at + timedelta(seconds=3)
                    send.release_kept(row.id, peer_retries, ready=True)
                    for peer in peers:
                        send.release_kept(peer.id, peer_retries, ready=True)
                    self.assertCountEqual([target for target, _ in self.inputs], [peer.id for peer in peers])
                    pending, = send.read_queue(send.queue_path(send.staff_queue_key(row.id)))
                    self.assertFalse(pending.get("resume_failure"))
                    self.assertFalse(pending.get("result_director_accepted"))
                    self.assertFalse(self.notices)
                clock.return_value = datetime.fromtimestamp(peer_retries[row.id], timezone.utc)
                send.release_kept(row.id, peer_retries)
                self.assertEqual([target for target, _ in self.inputs].count(row.id), 1)
                self.assertFalse(self.notices)
            return
        if case == "unowned":
            inbox = self.fixture.root / case
            inbox.mkdir()
            with ((inbox / "owner").open("a") as owner,
                  patch.object(review_hold, "release_inbox", return_value=inbox),
                  patch.object(review_hold, "request_kept_delivery", self.real_request),
                  patch.object(review_hold, "start_kept_delivery", self.real_start),
                  patch.object(review_hold, "_start_release", return_value=False),
                  patch.object(send, "restore_release_request", side_effect=OSError("restore failed")),
                  patch.object(review_hold, "arm_kept_timer", return_value=False),
                  patch.object(send, "send_worker_result", return_value=send.Result("retry", "offline")),
                  patch.object(send, "queue_run_result", wraps=send.queue_run_result) as admit,
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                fcntl.flock(owner, fcntl.LOCK_EX)
                self.assertEqual(finish(path, 23), 0, errors.getvalue())
                admit.assert_called_once()
                for trigger in ("repeat", "restore"):
                    with self.subTest(trigger=trigger), contextlib.redirect_stderr(io.StringIO()) as diagnostic:
                        if trigger == "repeat":
                            send.request_queued_run_result(row.id, record["run_id"])
                        else:
                            send.resume_run_results(row.id)
                        self.assertIn("wake failed; result remains queued", diagnostic.getvalue())
                self.assertIn(f"{path.stem}: result queued but wake failed", errors.getvalue())
            with ((inbox / "owner").open("a") as owner,
                  patch.object(review_hold, "release_inbox", return_value=inbox),
                  patch.object(review_hold, "start_kept_delivery", self.real_start),
                  patch.object(send, "now", return_value=send.now() + timedelta(seconds=241))):
                fcntl.flock(owner, fcntl.LOCK_EX)
                self.assertEqual(send.release_entry(["check-reply-timers"]), 0)
                _ = send.drain_release_requests(inbox, retries={})
                self.assertEqual([target for target, _ in self.inputs], [row.id])
            return
        if case in ("launch", "restored-launch", "retry-launch"):
            inbox = self.fixture.root / case
            inbox.mkdir()
            at = send.now()
            deliver = send.send_worker_result

            def attempt(member: staff.StaffRow, entry: send.QueuedMessage, receipt: str) -> send.Result:
                if case == "retry-launch" and send.now() == at:
                    return send.Result("retry", "temporarily offline")
                return deliver(member, entry, receipt)

            def advance(seconds: float) -> list[object]:
                clock.return_value = send.now() + timedelta(seconds=seconds)
                return []

            launches = MagicMock(side_effect=OSError("worker launch failed"))
            processes = SimpleNamespace(**{**vars(subprocess), "Popen": launches})
            with (patch.object(review_hold, "request_kept_delivery", self.real_request),
                  patch.object(review_hold, "start_kept_delivery", self.real_start),
                  patch.object(review_hold, "release_inbox", return_value=inbox),
                  patch.object(review_hold, "arm_kept_timer", return_value=False),
                  patch.object(review_hold, "subprocess", processes),
                  patch.object(send, "now", return_value=at) as clock,
                  patch.object(selectors.DefaultSelector, "select", side_effect=advance),
                  patch.object(send, "send_worker_result", side_effect=attempt),
                  patch.object(send, "queue_run_result", wraps=send.queue_run_result) as admit):
                self.assertEqual(finish(path, 23), 0)
                admit.assert_called_once()
                self.assertGreaterEqual(len(launches.call_args_list), 4 if case == "retry-launch" else 2)
            (recipient, body), = self.inputs
            self.assertEqual(recipient, row.id)
            self.assertIn(record["run_id"], body)
            self.assertIn(record["log"], body)
            return
        if case in ("lock", "refusal", "repeat", "staff-expiry", "staff-outage", "copy-limit", "custom", "active", "unlinked",
                     "write-error", "parked-queue", "early-outage", "partial-staff", "notice-write",
                     "worker-back", "director-back", "duty-failed", "duty-saved", "old-park"):
            with contextlib.ExitStack() as faults:
                if case == "early-outage":
                    _ = faults.enter_context(patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("staff unavailable")))
                _ = faults.enter_context(patch.object(detached_runs, "_send_result", side_effect=InterruptedError("lost finisher")))
                self.assertEqual(finish(path, 0 if case == "custom" else 23), detached_runs.FINISH_RETRY)
            queue = send.queue_path(send.staff_queue_key(row.id))
            if case in ("write-error", "parked-queue"):
                original = queue.read_bytes()
                # Keep the timer retry after the simulated write failure ends.
                with (patch.object(send, "now", return_value=send.now()),
                      patch.object(review_hold, "arm_kept_timer", return_value=True),
                      patch.object(review_hold, "request_kept_delivery", self.real_request),
                      patch.object(review_hold, "start_kept_delivery", self.real_start),
                      patch.object(review_hold, "release_inbox", return_value=self.fixture.root / "failed-inbox"),
                      patch.object(review_hold, "write_text_atomic", side_effect=OSError("request write failed"))):
                    self.assertEqual(detached_runs.main(["finish", str(path)]), 0)
                if case == "parked-queue":
                    self.assertEqual(queue.read_bytes(), original)
                    return
                self.assertEqual(detached_runs.main(["finish", str(path)]), 0)
                self.assertEqual(len(self.inputs), 1)
                return
            if case in ("active", "unlinked"):
                self.assertEqual(detached_runs.main(["finish", str(path)]), 0)
                (recipient, body), = self.inputs
                self.assertEqual(recipient, row.id)
                self.assertIn(f"Detached run: {case}\n", body)
                return
            if case in ("worker-back", "director-back", "duty-failed", "duty-saved", "old-park"):
                queued, = send.read_queue(queue)
                expiry = datetime.fromtimestamp(queued.get("kept_notice_at", 0), timezone.utc)
                director = self.fixture.parent.id
                address = send.staff_queue_key(director)
                send.queue_path(address).unlink(missing_ok=True)
                def request(identity: staff.StaffId) -> bool:
                    review_hold.mark_kept(identity)
                    return True

                with (patch.object(send, "now", return_value=expiry),
                      patch.object(review_hold, "request_kept_delivery", side_effect=request)):
                    if case == "old-park":
                        _ = queued.pop("director_id", None)
                        _ = queued.pop("result_origin", None)
                        queued["result_director_accepted"] = True
                        _ = queued.pop("kept_after_busy")
                        _ = queued.pop("kept_notice_at")
                        write_text_atomic(queue, json.dumps(queued) + "\n")
                        review_hold.clear_kept_mark(row.id)
                    elif case.startswith("duty-"):
                        duty = self.fixture.worker(case + "-reader", family="codex")
                        with (patch.object(send, "queued_reader", return_value=""),
                              patch.object(send, "notice_reader", return_value=(duty, "owner")),
                              patch.object(review_hold, "request_kept_delivery", return_value=case == "duty-saved")):
                            _ = send.report_late_kept(row, [queued])
                        with (patch.object(staff, "authority_snapshot", side_effect=staff.StaffUnreadable("outage")),
                              self.assertRaises(staff.StaffUnreadable)):
                            _ = send.deliver_kept(row.id)
                        notice, = send.read_queue(send.queue_path(address))
                        self.assertIn(record["run_id"], notice["text"])
                    else:
                        present = row if case == "director-back" else self.fixture.parent
                        partial = staff.StaffSnapshot((present,), completeness=staff.StaffCompleteness.INCOMPLETE)
                        with patch.object(send, "_send", return_value=send.Result("retry", "busy")):
                            with patch.object(staff, "authority_snapshot", return_value=partial):
                                _ = send.deliver_kept(row.id)
                            if case == "worker-back":
                                _ = send.deliver_kept(row.id)
                    retained, = send.read_queue(queue)
                    self.assertFalse(retained.get("result_director_accepted"))
                    mailboxes: set[staff.StaffId] = set()
                    _ = send.restore_kept_notices(mailboxes)
                    self.assertIn(row.id, mailboxes)
                    if case.startswith("duty-"):
                        self.assertIn(director, mailboxes)
                        self.assertEqual(send.deliver_kept(director), 0)
                    self.assertEqual(send.deliver_kept(row.id), 0)
                    (target, body), = self.notices
                    self.assertEqual(target, address)
                    self.assertIn(record["run_id"], body)
                    self.assertFalse(self.inputs)
                return
            if case in ("partial-staff", "notice-write"):
                queued, = send.read_queue(queue)
                expiry = datetime.fromtimestamp(queued.get("kept_notice_at", 0), timezone.utc)
                director = self.fixture.parent.id
                address = send.staff_queue_key(director)
                send.queue_path(address).unlink(missing_ok=True)
                if case == "partial-staff":
                    partial = staff.StaffSnapshot((self.fixture.parent,), completeness=staff.StaffCompleteness.INCOMPLETE)
                    with (patch.object(staff, "authority_snapshot", return_value=partial),
                          patch.object(review_hold, "request_kept_delivery", return_value=True),
                          patch.object(send, "now", return_value=expiry)):
                        with patch.object(send, "_send", return_value=send.Result("retry", "director busy")):
                            self.assertEqual(send.deliver_kept(row.id), send.EXIT["failed"])
                        retained, = send.read_queue(queue)
                        self.assertTrue(send.active_kept(retained))
                        self.assertEqual(send.deliver_kept(row.id), 0)
                    (target, body), = self.notices
                    self.assertEqual(target, address)
                    self.assertIn(record["run_id"], body)
                    self.assertFalse(send.read_queue(queue))
                    return
                inbox = self.fixture.root / "notice-inbox"
                inbox.mkdir()
                with (patch.object(send, "now", return_value=expiry),
                      patch.object(staff, "authority_snapshot", side_effect=staff.StaffUnreadable("staff unavailable")),
                      patch.object(review_hold, "request_kept_delivery", self.real_request),
                      patch.object(review_hold, "start_kept_delivery", self.real_start),
                      patch.object(review_hold, "release_inbox", return_value=inbox),
                      process_stop.run_file_lock(path, inbox / "owner") as held):
                    self.assertTrue(held)
                    request_folder, _ = review_hold.release_request(review_hold.kept_command(director))
                    request_folder.mkdir()
                    with self.assertRaises(staff.StaffUnreadable):
                        _ = send.deliver_kept(row.id)
                    request_folder.rmdir()
                    self.assertFalse(send.take_kept_request(director))
                    with self.assertRaises(staff.StaffUnreadable):
                        _ = send.deliver_kept(row.id)
                    self.assertTrue(send.take_kept_request(director))
                    with self.assertRaises(staff.StaffUnreadable):
                        _ = send.deliver_kept(row.id)
                    self.assertFalse(send.take_kept_request(director))
                notice, = send.read_queue(send.queue_path(address))
                self.assertIn(record["run_id"], notice["text"])
                return
            if case in ("staff-outage", "early-outage"):
                queued, = send.read_queue(queue)
                expiry = datetime.fromtimestamp(queued.get("kept_notice_at", 0), timezone.utc)
                retries: dict[staff.StaffId, float] = {}
                director = self.fixture.parent.id
                send.queue_path(send.staff_queue_key(director)).unlink(missing_ok=True)
                with (patch.object(staff, "authority_snapshot", side_effect=staff.StaffUnreadable("staff unavailable")),
                      patch.object(review_hold, "request_kept_delivery", side_effect=review_hold.mark_kept)):
                    for _ in range(2):
                        with patch.object(send, "now", return_value=expiry):
                            send.release_kept_mailbox(row.id, retries, ready=False)
                        self.assertGreater(retries[row.id], expiry.timestamp())
                        expiry = datetime.fromtimestamp(retries[row.id], timezone.utc)
                retained, = send.read_queue(queue)
                self.assertEqual(retained["key"], queued["key"])
                notice, = send.read_queue(send.queue_path(send.staff_queue_key(director)))
                self.assertIn("staff unavailable", notice["text"])
                self.assertIn(record["run_id"], notice["text"])
                self.assertTrue(review_hold.kept_marker(director).is_file())
                self.assertEqual(send.deliver_kept(director), 0)
                (target, body), = self.notices
                self.assertEqual(target, send.staff_queue_key(director))
                self.assertIn("staff unavailable", body)
                self.assertIn(record["log"], body)
                return
            if case == "staff-expiry":
                queued, = send.read_queue(queue)
                expiry = datetime.fromtimestamp(queued.get("kept_notice_at", 0), timezone.utc)
                with (patch.object(send, "now", return_value=expiry),
                      patch.object(send, "hand_off_kept", side_effect=staff.StaffUnreadable("staff unavailable"))):
                    self.assertEqual(send.deliver_kept(row.id), send.EXIT["failed"])
                self.assertTrue(review_hold.kept_marker(row.id).is_file())
                retained, = send.read_queue(queue)
                self.assertEqual(retained["key"], queued["key"])
                with patch.object(send, "now", return_value=expiry):
                    self.assertEqual(send.deliver_kept(row.id), 0)
                self.assertEqual(len(self.notices), 1)
                return
            if case == "repeat":
                review_hold.clear_kept_mark(row.id)
                self.fixture.world.remove_pane("w1:p0")
                self.assertEqual(detached_runs.main(["finish", str(path)]), 0)
                self.assertTrue(review_hold.kept_marker(row.id).is_file())
                self.fixture.world.add(self.fixture.parent, "w1:p0")
            else:
                with patch.object(detached_results, "resume_result_worker", return_value="pane launch failed"):
                    if case in ("refusal", "copy-limit"):
                        with patch.object(send, "_send", return_value=send.Result("retry", "director unavailable")):
                            _ = send.deliver_kept(row.id)
                        refused, = send.read_queue(queue)
                        self.assertIn("pane launch failed", refused.get("resume_failure", ""))
                        self.assertFalse(refused.get("result_director_accepted"))
                    if case != "copy-limit":
                        paths, entries, receipt = send.claim_kept(row)
                        _ = send.deliver_kept_group(row, paths, entries, receipt)
                        self.assertTrue(entries[0].get("result_director_accepted"))
                if case == "copy-limit":
                    pending, = send.read_queue(queue)
                    attempts: list[str] = []

                    def refuse(options: send.Options, *, membership: staff.StaffSnapshot) -> send.Result:
                        del membership
                        attempts.append(options.key or "")
                        return send.Result("retry", "director unavailable")

                    uncertain = send.WorkerMessageUnconfirmed("retry", "no worker receipt")
                    with (patch.object(send, "_send", refuse), patch.object(send, "delivery_copy_limit", return_value=1),
                          patch.object(send, "send_kept", return_value=uncertain), patch.object(send, "keep_for_reader", return_value=send.ReaderNoticeRequested("kept", "queued"))):
                        self.assertEqual(send.deliver_kept(row.id), 0)
                    self.assertEqual(attempts, ["kept-handoff:" + send.kept_attempt_key(pending)])
                    return
                if case == "custom":
                    for detail in ("exit 0", record["log"], "The custom check passed."):
                        self.assertIn(detail, self.notices[0][1])
                saved, = send.read_queue(queue)
                self.assertTrue(saved.get("result_director_accepted"))
                self.assertIn("pane launch failed", self.notices[0][1])
                deadline = datetime.fromtimestamp(saved.get("kept_notice_at", 0), timezone.utc)
                with patch.object(send, "now", return_value=deadline):
                    _ = send.deliver_kept(row.id)
                send.resume_run_results(row.id)
            self.assertEqual(send.deliver_kept(row.id), 0)
            self.assertEqual(len(self.notices), 1)
            (target, body), = self.inputs
            self.assertEqual(target, row.id)
            self.assertIn(record["run_id"], body)
            return
        if case == "changing":
            world = self.fixture.world
            pane = "w1:p9"
            world.add(self.fixture.parent, pane, live=False, label="sibling")
            world.activate(self.fixture.parent.current_session, pane, "claude")
            world.foreground[pane] = (world.foreground[pane][0], "claude", [])
            initial = world.foreground[pane]
            read = world.result

            def change(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
                reply = read(*arguments, deadline=deadline)
                if arguments == ("pane", "process-info", "--pane", pane) and world.foreground.get(pane) == initial:
                    _ = world.foreground.pop(pane, None)
                return reply

            with patch.object(world, "result", side_effect=change):
                self.assertEqual(finish(path, 23), 0)
            self.assertFalse(self.notices)
            self.assertFalse(progress_history.parked_worker_pass(worker_panes.worker_pass(row, self.run_dir)))
            self.assertEqual(len(self.inputs), 1)
            return
        if case == "interrupted":
            with patch.object(detached_runs, "_send_result", side_effect=InterruptedError("lost finisher")):
                self.assertEqual(finish(path, 23), detached_runs.FINISH_RETRY)
            self.assertEqual(send.deliver_kept(row.id), 0)
            self.assertFalse(progress_history.parked_worker_pass(worker_panes.worker_pass(row, self.run_dir)))
            self.assertEqual(len(self.inputs), 1)
            self.assertFalse(self.notices)
            return
        self.fixture.world.remove_pane("w1:p0")
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            if case == "lost-report":
                with patch.object(detached_runs, "_send_result", side_effect=InterruptedError("lost finisher")):
                    self.assertEqual(finish(path, 23), detached_runs.FINISH_RETRY)
                _ = send.deliver_kept(row.id)
            else:
                self.assertEqual(finish(path, 23), 0)
        reason = "parent pane is unavailable or duplicated"
        with self.subTest("first failure"):
            self.assertIn(reason, errors.getvalue())
            self.assertEqual(len(self.notices), 1)
            target, text = self.notices[0]
            self.assertEqual(target, send.staff_queue_key(self.fixture.parent.id))
            for detail in (reason, record["run_id"], "exit 23", record["log"]):
                self.assertIn(detail, text)
            self.assertEqual(text.count("exit 23"), 1)
            self.assertEqual(text.count(record["log"]), 1)
            self.assertEqual(self.inputs, [])
        with contextlib.redirect_stderr(io.StringIO()) as manual:
            self.assertEqual(worker.restore(self.fixture.parent.id, only=frozenset({row.id})), worker.ExitCode.UNCERTAIN)
        self.assertEqual(manual.getvalue().count(reason), 1)
        with contextlib.redirect_stderr(io.StringIO()):
            _ = send.deliver_kept(row.id)
        self.assertEqual(len(self.notices), 1)
        self.fixture.world.add(self.fixture.parent, "w1:p0")
        self.assertEqual(send.deliver_kept(row.id), 0)
        self.assertFalse(progress_history.parked_worker_pass(worker_panes.worker_pass(row, self.run_dir)))
        (recipient, result), = self.inputs
        self.assertEqual(recipient, row.id)
        self.assertIn(record["run_id"], result)
        self.assertEqual(send.deliver_kept(row.id), 0)
        self.assertEqual(len(self.notices), 1)

    def test_parked_result_follows_only_its_linked_dispatch_after_a_move(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        record = self.record(row, "moved")
        record.update(pid=DEAD_PID, pane_dispatch_id=dispatch)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        with patch.object(review_hold, "request_kept_delivery"):
            self.assertEqual(finish(path, 23), 0)
        queue = send.queue_path(send.staff_queue_key(row.id))
        queued, = send.read_queue(queue)
        deadline = datetime.fromtimestamp(queued.get("kept_notice_at", 0), timezone.utc)
        retries: dict[staff.StaffId, float] = {}
        with (patch.object(send, "now", return_value=deadline), contextlib.redirect_stderr(io.StringIO())):
            send.release_kept(row.id, retries)
            send.release_kept(row.id, retries)
        self.assertNotIn(row.id, retries)
        self.assertFalse(self.inputs)
        self.assertFalse(send.pending(send.staff_queue_key(row.id)))
        saved, = send.read_queue(queue)
        self.assertFalse(send.active_kept(saved))
        moved = self.run_dir.rename(self.fixture.root / "moved-run")
        passed = worker_panes.worker_pass(row, moved)
        ownership = detached_results.result_pass_ownership
        self.assertEqual(ownership(record, row, moved, passed), detached_results.ResultPassOwnership.OTHER_PASS)
        progress_history.link_dispatch_state(row.id, moved)
        self.assertEqual(ownership(record, row, moved, passed), detached_results.ResultPassOwnership.CURRENT)
        self.assertEqual(ownership(record, row, moved, dict(passed, instance_id="other")),
                         detached_results.ResultPassOwnership.OTHER_PASS)
        self.fixture.world.add(row, "w1:p1", family="codex")
        with worker_panes.worker_lock(self.fixture.parent.id, staff.WorkerName.parse(row.name)) as hold:
            assert isinstance(hold, worker_panes.WorkerLockHold)
            worker_panes.wake_worker_results(hold, row.id)
            self.assertFalse(self.inputs)
        send.resume_run_results(row.id)
        (target, text), = self.inputs
        self.assertEqual(target, row.id)
        self.assertIn(f"Log: {moved / detached_runs.DETACHED_RUNS_DIR / 'moved.log'}", text)
        self.assertFalse(send.read_queue(send.queue_path(send.staff_queue_key(row.id))))

    def test_another_pass_cannot_take_a_finished_worker_result(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        record = self.record(row, "old")
        record.update(pid=DEAD_PID, pane_dispatch_id=dispatch)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        with patch.object(review_hold, "request_kept_delivery"):
            self.assertEqual(finish(path, 23), 0)
        self.fixture.world.add(row, "w1:p1", family="codex")
        other, _ = self.begin_pane_pass(row)
        self.assertNotEqual(other, dispatch)
        send.release_kept(row.id, {}, ready=True)
        self.assertEqual(self.inputs, [])
        self.assertFalse(send.pending(send.staff_queue_key(row.id)))
        saved, = send.read_queue(send.queue_path(send.staff_queue_key(row.id)))
        self.assertIn("Detached run: old", saved["text"])
        deadline = datetime.fromtimestamp(saved.get("kept_notice_at", 0), timezone.utc)
        with patch.object(send, "now", return_value=deadline), contextlib.redirect_stderr(io.StringIO()):
            send.release_kept(row.id, {})
        self.assertFalse(send.read_queue(send.queue_path(send.staff_queue_key(row.id))))
        self.assertEqual(self.inputs, [])

    def test_worker_timeout_removes_the_verify_pin_before_the_next_finish(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        launch = progress_history.ParkedWorkerLaunch(row.current_session, "codex", "fixture-model", "", "", "", "")
        self.assertTrue(progress_history.record_worker_park(self.run_dir, row.id, dispatch, dispatch, launch=launch))
        source = self.fixture.root / "installed"
        pin = self.fixture.root / "verify-scripts.fixture"
        pin.mkdir()
        DetachedRunsTests.stamp_pin(pin, source)
        (pin / ".detached").touch()
        record = self.record(row)
        record.update(pane_dispatch_id=dispatch, finish_source_root=str(source),
                      waiter_pin=verify_script_pin.VerifyScriptPin(pin, source, "a" * 40).environment())
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        path.with_suffix(".signaled").touch()
        _ = write_config_fixture(self.fixture.root / "conf/staff.conf", "operation_lock_seconds=0.1\n")
        with (worker_panes.worker_lock(self.fixture.parent.id, staff.WorkerName.parse(row.name)) as hold,
              patch.object(review_hold, "request_kept_delivery") as request):
            self.assertIsInstance(hold, worker_panes.WorkerLockHold)
            self.assertEqual(finish(path, 143), detached_runs.FINISH_RETRY)
            self.assertFalse(path.with_suffix(".exit").exists())
            self.assertFalse(path.with_suffix(".signaled").exists())
            self.assertFalse(pin.exists())
            saved = detached_run_record.read_detached_record(path)
            self.assertEqual((saved["status"], saved.get("exit_code")), ("finished", 143))
            self.assertTrue(saved.get("waiter_stop_requested"))
            request.assert_called_once_with(row.id)

        # Another restore opened the pane before the launcher repeated finish.
        self.fixture.world.add(row, "w1:p1", family="codex")
        self.assertTrue(worker.clear_result_park(row, worker_panes.ParkWaitingPass(self.run_dir, dispatch, dispatch)))
        self.assertEqual(detached_runs.main(["finish", str(path)]), 0)
        _ = send.deliver_kept(row.id)
        _ = send.deliver_kept(row.id)
        (recipient, text), = self.inputs
        self.assertEqual(recipient, row.id)
        self.assertIn("Detached run: pane-result", text)

    def test_aws_gate_reports_after_account_move(self) -> None:
        self.check_aws_gate_delivery(move=True)

    def test_aws_gate_reports_after_session_restart(self) -> None:
        self.check_aws_gate_delivery(move=False)

    def check_aws_gate_delivery(self, *, move: bool) -> None:
        from scripts.accounts import pane_moves, role_map
        from scripts.agents import restart, stop_results
        from scripts.herdr import herdr
        from scripts.message import roster, sessions
        from scripts.message.codex_test_support import write_codex_account
        from scripts.production import unit_lookup
        from scripts.whoami import account

        self.result_sender.close()
        self.transport.close()
        _ = self.enterContext(patch.object(roster, "roster", return_value=roster.Roster([], [])))
        _ = self.enterContext(patch.object(unit_lookup, "checked_conversation",
                                           return_value=unit_lookup.ProvedAbsentUnit()))
        _ = self.enterContext(patch.object(sessions, "read_registry", return_value=sessions.RegistryRead((), ())))
        _ = self.enterContext(patch.object(sessions, "live_sessions", return_value=[]))
        world = self.fixture.world
        row = staff.set_worker_role(self.fixture.worker("impl", family="codex").id, staff.KnownWorkerRole("impl"))
        old_pane = "w1:p1"
        world.add(row, old_pane, family="codex")
        pane_support.idle_transcript(row)
        dispatch, _ = self.begin_pane_pass(row)
        progress_history.confirm_assignment_submission(self.run_dir, dispatch, dispatch)
        test_worker.DispatchAgent(self.fixture).append(old_pane, "user", f"End your final reply with DONE {dispatch}.")
        original = staff.backend(row)
        assert isinstance(original, staff.CodexBackend)
        previous = worker_admission.transcript_source(row, original)
        destination = original.codex_home
        if move:
            destination = Path.home() / ".codex2"
            write_codex_account(destination, Path(os.environ["AGENT_NOTES_DIR"]), "codex2")
            write_text_atomic(destination / "sessions" / previous.name, previous.read_text())
            role_map.write_role_map(role_map.RoleMapChange(
                "workers", "codex2", "fixture selection", datetime.now(timezone.utc).isoformat()))

        def conversation(identity: str, kind: str = "") -> herdr.LiveConversation | herdr.StoppedConversation:
            for pid, family, _ in world.foreground.values():
                if family == "codex" and kind in ("", "codex") and world.processes[pid].current_identity == identity:
                    return herdr.LiveConversation("codex", (pid,))
            return herdr.StoppedConversation()

        with self.running_aws_gate(row, dispatch) as (path, check_live):
            def stop_worker(worker: staff.StaffRow, client: herdr.Herdr, *, deadline: float = math.inf) -> bool:
                stopped = world.stop(worker, client, deadline=deadline)
                world.remove_pane(old_pane)
                check_live()
                return stopped

            with (patch.object(herdr, "read_conversation", side_effect=conversation),
                  patch.object(account, "process_codex_home", return_value=account.ProcessCodexHome(original.codex_home)),
                  patch.object(restart, "stop_row", side_effect=stop_worker),
                  patch.dict(os.environ, {"CODEX_THREAD_ID": self.fixture.parent.current_session}),
                  contextlib.redirect_stdout(io.StringIO())):
                if move:
                    moved = pane_moves.move_worker(row, staff.snapshot(), "codex2", "quota", self.run_dir)
                    assert isinstance(moved, stop_results.ClaudeUp), moved
                    self.assertEqual(moved.account, "codex2")
                    resumed = moved.pane_id
                else:
                    self.assertTrue(restart.stop_row(row, world))
                    resumed = restart.start_row(row, staff.snapshot(), world,
                                                worker_scope=restart.WorkerRestartScope.SELECTED_ROWS)
            self.assertEqual(world.requests[-1][2]["CODEX_HOME"], str(destination))
            self.assertNotEqual(resumed, old_pane)
            self.assertEqual(len(self.inputs), 1)
            pane, message = self.inputs.pop()
            self.assertEqual(pane, resumed)
            self.assertIn(f"Detached run {path.stem} remains live", message)
        saved = detached_run_record.read_detached_record(path)
        self.assertEqual((saved["status"], saved.get("exit_code"), saved["staff_id"]), ("finished", 0, row.id))
        self.assertFalse(send.read_queue(send.queue_path(send.staff_queue_key(row.id))))
        self.assertEqual(len(self.inputs), 1)
        (pane, text), = self.inputs
        self.assertEqual(pane, resumed)
        self.assertIn(path.stem, text)
        self.assertIn("Result: PASS (exit 0)", text)
        self.assertIn("AWS gate passed", text)
        recipient = staff.by_id(row.id)
        assert recipient is not None
        self.assertEqual(recipient.home, staff.SessionHome(destination))
        backend = staff.backend(recipient)
        assert isinstance(backend, staff.CodexBackend)
        self.assertIn(f"Detached run: {path.stem}", worker_admission.transcript_source(recipient, backend).read_text())
        self.assertEqual(backend.codex_home, destination)
        if move:
            self.assertNotIn(path.stem, previous.read_text())

    @contextlib.contextmanager
    def running_aws_gate(self, row: staff.StaffRow, dispatch: str) -> Generator[tuple[Path, Callable[[], None]]]:
        root = self.fixture.root
        gate = root / "copies.py"
        events, release = root / "events", root / "release"
        os.mkfifo(events)
        os.mkfifo(release)
        write_text_atomic(gate, r"""import os, select
from pathlib import Path
root = Path(__file__).parent
with (root / "release").open() as command:
    (root / "events").write_text(str(os.getpid()) + "\n")
    assert select.select([command], [], [], 10)[0] and command.readline() == "go\n"
    print("AWS gate passed")
""")
        command = [sys.executable, "-IS", str(gate), "run", "--repo", str(root),
                   "--commit", "a" * 40, "--item", "L770", "--", "gate.py", "--tests-only"]
        # Run the waiter's finish command here so it uses the private pane and staff records.
        entry = ["/bin/sh", "-c", 'echo "$2 $3" > "$1"', "fixture", str(events)]
        guard = LauncherHangGuard("AWS gate and finish command")
        with (os.fdopen(os.open(events, os.O_RDWR), "r") as messages,
              os.fdopen(os.open(release, os.O_RDWR), "w") as control):
            with (patch.dict(os.environ, {"CODEX_THREAD_ID": row.current_session, "UNIT_RUN_DIR": str(self.run_dir)}),
                  patch.object(process_stop, "user_scope_available", return_value=False),
                  patch.object(detached_runs, "_waiter_entry", return_value=entry),
                  contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out)):
                status = detached_runs.main(["start", "--kind", "python-tests", "--", *command])
                self.assertEqual(status, 0, out.getvalue())
            path, = (self.run_dir / detached_runs.DETACHED_RUNS_DIR).glob(f"*@{row.id}.json")
            self.assertTrue(select.select([messages], [], [], guard.remaining())[0])
            ready = messages.readline().strip()
            self.assertTrue(ready.isdecimal(), path.with_suffix(".log").read_text())
            pid = int(ready)
            running = detached_run_record.read_detached_record(path)

            def check_live() -> None:
                runs = detached_runs.live_runs(path.parent, row.name)
                self.assertEqual(len(runs), 1)
                live = runs[0]
                self.assertIs(detached_run_process.supervisor_match(live["pid"], path), True)
                self.assertEqual((live["run_id"], live["pid"], live.get("command_pid")),
                                 (path.stem, running["pid"], pid))
                self.assertEqual((live["status"], live.get("pane_dispatch_id")), ("running", dispatch))
                self.assertFalse(detached_runs._orphaned(path, live, time.time()))  # pyright: ignore[reportPrivateUsage]

            try:
                check_live()
                yield path, check_live
                check_live()
            finally:
                _ = control.write("go\n")
                control.flush()
                self.assertTrue(select.select([messages], [], [], guard.remaining())[0])
                action, record = messages.readline().rstrip().split(" ", 1)
            self.assertEqual((action, record), ("finish", str(path)))
            self.assertEqual(detached_runs.main([action, record]), 0)

    def test_finish_sends_one_ordinary_message_to_the_worker(self) -> None:
        self.check_one_send("open")

    def test_failed_release_request_still_delivers_the_finished_result(self) -> None:
        for retry in (False, True):
            with self.subTest(retry=retry):
                self.inputs.clear()
                name = f"wake-{int(retry)}"
                row = self.fixture.worker(name, family="codex")
                record = self.record(row, name)
                record["pid"] = DEAD_PID
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))
                with patch.object(review_hold, "request_kept_delivery", return_value=False):
                    if retry:
                        with patch.object(detached_runs, "_send_result", side_effect=InterruptedError("lost finisher")):
                            self.assertEqual(finish(path, 23), detached_runs.FINISH_RETRY)
                        self.assertEqual(detached_runs.main(["finish", str(path)]), 0)
                    else:
                        self.assertEqual(finish(path, 23), 0)
                (recipient, body), = self.inputs
                self.assertEqual(recipient, row.id)
                self.assertIn(f"Detached run: {name}", body)

    def test_a_result_that_ended_before_done_reaches_the_worker_once(self) -> None:
        # Use the real sender and its key store. Simulate only the transport.
        self.result_sender.close()
        agent = test_worker.DispatchAgent(self.fixture)
        row = self.fixture.worker("impl", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        delivery = pass_recorder.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent.append(pane, "user", delivery.line)
        record = self.record(row, "before-done")
        record.update(pid=DEAD_PID, pane_dispatch_id=dispatch)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        done = f"DONE {dispatch}"

        send_result = detached_runs._send_result  # pyright: ignore[reportPrivateUsage]

        def complete_before_send(path: Path, record: detached_runs.RunRecord, *, retry: bool) -> None:
            agent.append(pane, "assistant", done)
            self.fixture.world.locations[pane]["agent_status"] = "done"
            event = turn_end.WorkerEvent(str(row.current_session), reply=done)
            self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.DONE)
            self.assertEqual(reply.read_text().strip(), done)
            saved = detached_run_record.read_detached_record(path)
            self.assertEqual((saved["status"], saved.get("exit_code")), ("finished", 23))
            self.assertNotIn("delivery", saved)
            queued, = send.read_queue(send.queue_path(send.staff_queue_key(row.id)))
            self.assertEqual(queued["key"], "detached-run:before-done")
            send_result(path, record, retry=retry)

        with patch.object(send, "send", wraps=send.send) as sender:
            with patch.object(detached_runs, "_send_result", new=complete_before_send):
                self.assertEqual(finish(path, 23), 0)
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            self.assertEqual(detached_runs.main(["finish", str(path)]), 0)
        calls = [cast(send.Options, call.args[0]) for call in sender.call_args_list]
        options, = [item for item in calls if item.sender == "detached-runs"]
        self.assertEqual(options.to, send.staff_queue_key(row.id))
        assert options.kept_entry is not None
        self.assertEqual(options.kept_entry["key"], "detached-run:before-done")
        assert "kept_receipt" in options.kept_entry
        self.assertEqual(options.key, options.kept_entry["kept_receipt"])
        self.assertTrue(options.once_per_key)
        self.assertTrue(send.once_accepted("detached-run:before-done"))
        self.assertNotIn("delivery", detached_run_record.read_detached_record(path))
        self.assertEqual(send.read_queue(send.queue_path(send.staff_queue_key(row.id))), [])
        results = [(target, text) for target, text in self.notices if "Detached run: before-done\n" in text]
        self.assertEqual(results, [(options.to, options.text)])
        self.assertIn("Detached run: before-done\n", options.text or "")
        self.assertIn("Result: FAIL (exit 23)", options.text or "")

    def test_finish_sends_once_when_the_pane_is_gone(self) -> None:
        self.check_one_send("gone")

    def test_finish_sends_once_when_the_worker_is_parked(self) -> None:
        self.check_one_send("parked")

    def test_finish_sends_once_when_the_worker_is_closed(self) -> None:
        self.check_one_send("closed")

    def check_one_send(self, state: str) -> None:
        row = self.fixture.worker("impl", family="codex")
        pane = "w2:p1"
        if state != "closed":
            self.fixture.world.add(row, pane, family="codex", workspace="w2", tab="w2:t0")
        dispatch, _ = self.begin_pane_pass(row)
        if state == "parked":
            launch = progress_history.ParkedWorkerLaunch(row.current_session, "codex", "fixture-model", "", "", "", "")
            self.assertTrue(progress_history.record_worker_park(self.run_dir, row.id, dispatch, dispatch, launch=launch))
        if state in ("gone", "parked"):
            self.fixture.world.remove_pane(pane)
        record = self.record(row)
        path = Path(record["log"]).with_suffix(".json")
        record["pane_dispatch_id"] = dispatch
        write_text_atomic(path, json.dumps(record))
        outcome = "sent" if state == "open" else "failed"
        with patch.object(send, "send", return_value=send.Result(outcome, "fixture")) as sender:
            self.assertEqual(finish(path, 23), 0)
            self.assertEqual(detached_runs.main(["finish", str(path)]), 0)
            sender.assert_called_once()
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        sender.assert_called_once()
        options = cast(send.Options, sender.call_args.args[0])
        self.assertEqual(options.to, send.staff_queue_key(row.id))
        self.assertEqual(options.sender, "detached-runs")
        self.assertIn("Detached run: pane-result", options.text or "")
        self.assertIn("Result: FAIL (exit 23)", options.text or "")
        self.assertIn("private verification output", options.text or "")
        self.assertNotIn("delivery", detached_run_record.read_detached_record(path))
        self.assertFalse(path.with_suffix(".delivery-wait").exists())
        self.assertFalse(list(self.fixture.root.rglob("*.delivery-job")))
        self.assertEqual(self.notices, [])

    def test_director_stop_delivers_the_reason_and_keeps_the_pass(self) -> None:
        cases: tuple[tuple[Literal["claude", "codex"], bool, str], ...] = (
            ("claude", False, "w1:p1"), ("codex", False, "w1:p2"), ("codex", True, "w1:p3"))
        reason = "The director replaced the check."
        for family, parked, pane in cases:
            with self.subTest(family=family, parked=parked):
                self.inputs.clear()
                self.notices.clear()
                name = "parked" if parked else "active-" + family
                row = self.fixture.worker(name, family=family)
                self.fixture.world.add(row, pane, family=family)
                dispatch, reply = self.begin_pane_pass(row)
                if parked:
                    launch = progress_history.ParkedWorkerLaunch(row.current_session, family, "fixture-model", "", "", "", "")
                    self.assertTrue(progress_history.record_worker_park(
                        self.run_dir, row.id, dispatch, dispatch, launch=launch))
                    self.fixture.world.remove_pane(pane)
                active = progress_history.active_dispatch(row.id, self.run_dir)
                self.assertIsInstance(active, progress_history.ActiveDispatch)
                record = self.record(row, name)
                record.update(pid=DEAD_PID, command_group=DEAD_PID, command_started="private-start",
                              pane_dispatch_id=dispatch)
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))
                if family == "claude":
                    with (patch.object(process_stop, "supported", return_value=True),
                          patch.object(detached_runs, "_waiter_matches_record", return_value=True),
                          patch.object(process_start, "process_start", return_value=process_start.Started("private-start")),
                          patch.object(detached_runs, "_signal_stopped_command") as signal_command):
                        self.assertFalse(detached_runs.stop_command(path, reason))
                        signal_command.assert_called_once_with(
                            detached_runs.CommandGroup(DEAD_PID, "private-start"), signal.SIGTERM)
                else:
                    self.assertTrue(self.record_confirmed_group_stop(path, reason))
                self.assertEqual(finish(path, 143), 0)
                if parked and not self.inputs:
                    self.fixture.world.add(row, pane, family=family)
                    send.resume_run_results(row.id)
                (target, text), = self.inputs
                self.assertEqual(target, row.id)
                self.assertIn("Result: STOPPED (exit 143)", text)
                self.assertIn(f"Stop reason: {reason}", text)
                if family == "claude":
                    self.assertIn("without a verified scope", text)
                self.assertEqual(progress_history.active_dispatch(row.id, self.run_dir), active)
                self.assertEqual(self.notices, [])
                self.assertFalse(reply.exists())

    def test_a_worker_stop_delivers_the_result_and_keeps_its_pass(self) -> None:
        reason = "The newer check replaces this run."
        cases = (("command group", "impl", "w1:p1", self.assert_worker_group_stop),
                 ("run slice", "slice-owner", "w1:p2", self.assert_worker_slice_stop))
        for stop, worker_name, pane, stop_and_supervise in cases:
            with self.subTest(stop=stop):
                if stop == "run slice" and not process_stop.supported():
                    self.skipTest("pidfd stop needs Linux")
                self.inputs.clear()
                self.notices.clear()
                row = self.fixture.worker(worker_name, family="codex")
                self.fixture.world.add(row, pane, family="codex")
                dispatch, reply = self.begin_pane_pass(row)
                active = progress_history.active_dispatch(row.id, self.run_dir)
                self.assertIsInstance(active, progress_history.ActiveDispatch)
                record = self.record(row, run_id=worker_name)
                record.update(pid=DEAD_PID, pane_dispatch_id=dispatch)
                path = Path(record["log"]).with_suffix(".json")
                stop_and_supervise(path, record, reason)

                (target, text), = self.inputs
                self.assertEqual(target, row.id)
                self.assertIn("Result: STOPPED (exit 143)", text)
                self.assertIn(f"Stop reason: {reason}", text)
                self.assertEqual(progress_history.active_dispatch(row.id, self.run_dir), active)
                self.assertIn(pane, self.fixture.world.locations)
                self.assertEqual(self.notices, [])
                self.assertFalse(reply.exists())

    def assert_worker_group_stop(self, path: Path, record: detached_runs.RunRecord, reason: str) -> None:
        record.update(command_group=DEAD_PID, command_started="private-start", worker="former-worker-name")
        write_text_atomic(path, json.dumps(record))
        with (patch.object(detached_run_process, "supervisor_match", return_value=True),
              patch.object(process_start, "process_start", return_value=process_start.Started("private-start")),
              patch.object(detached_runs, "_signal_stopped_command") as signal_group,
              contextlib.redirect_stdout(io.StringIO())):
            self.assertTrue(self.record_confirmed_group_stop(
                path, reason, signal_group=signal_group))
            signal_group.assert_called_once_with(detached_runs.CommandGroup(DEAD_PID, "private-start"), signal.SIGTERM)
        stopped = worker_lifecycle.read_json_object(path)
        self.assertEqual(stopped.get("stop_reason"), reason)
        self.assertNotIn("self_stop", stopped)
        self.assertIs(stopped.get("run_stop_committed"), True)
        self.assertNotIn("stop_pass_requested", stopped)
        self.assertTrue(path.with_suffix(detached_runs.PENDING_STOP_SUFFIX).exists())
        group_live = True

        def group_is_live(_group: int, **_options: object) -> bool:
            return group_live

        def finish_group(_seconds: float) -> None:
            nonlocal group_live
            running = worker_lifecycle.read_json_object(path)
            self.assertEqual((running.get("status"), running.get("exit_code")), ("running", 143))
            self.assertEqual(self.inputs, [])
            self.assertEqual(self.notices, [])
            group_live = False

        with (patch.object(waiter_fixture, "run_command", return_value=143),
              patch.object(detached_runs, "_group_is_live", side_effect=group_is_live),
              patch.object(time, "sleep", side_effect=finish_group) as wait_for_group,
              patch.object(detached_runs, "scope_prefix", return_value=[])):
            self.assertEqual(run_and_finish(path), 0)
        wait_for_group.assert_called_once()
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual((saved.get("status"), saved.get("exit_code")), ("finished", 143))
        self.assertFalse(path.with_suffix(detached_runs.PENDING_STOP_SUFFIX).exists())

    def assert_worker_slice_stop(self, path: Path, record: detached_runs.RunRecord, reason: str) -> None:
        cgroups = self.fixture.root / "cgroups"
        scope = cgroups / "builds.slice/builds-detached.slice/builds-detached-workerstop.slice"
        scope.mkdir(parents=True)
        events = scope / "cgroup.events"
        _ = events.write_text("populated 1\n")
        identity: process_stop.RunSliceIdentity = {
            "unit": scope.name, "path": "/" + str(scope.relative_to(cgroups)),
            "device": scope.stat().st_dev, "inode": scope.stat().st_ino,
        }
        record["command_slice"] = identity
        write_text_atomic(path, json.dumps(record))

        def finish_scope(_directory: int, _scope: process_stop.RunSliceIdentity) -> None:
            _ = events.write_text("populated 0\n")

        with (patch.object(process_stop, "CGROUP_ROOT", cgroups),
              patch.object(process_stop, "_term_slice", side_effect=finish_scope),
              patch.object(process_stop, "release_slice"),
              patch.object(detached_run_process, "supervises", return_value=True)):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(detached_runs.stop_command(path, reason))
            with self.subTest("saved owner stop"):
                stopped = detached_run_record.read_detached_record(path)
                self.assertEqual(stopped.get("stop_reason"), reason)
                self.assertIs(stopped.get("run_stop_committed"), True)
                self.assertNotIn("stop_pass_requested", stopped)
                self.assertNotIn("self_stop", stopped)
            with (patch.object(waiter_fixture, "run_command", return_value=143),
                  patch.object(detached_runs, "scope_prefix", return_value=[])):
                self.assertEqual(run_and_finish(path), 0)

        saved = detached_run_record.read_detached_record(path)
        self.assertNotIn("finished: the pane pass", saved.get("delivery", ""))

    def test_unreadable_stop_preserves_the_normal_result_after_empty_slice(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        record = self.record(row)
        cgroups = self.fixture.root / "cgroups"
        scope = cgroups / "builds.slice/builds-detached.slice/builds-detached-emptystop.slice"
        scope.mkdir(parents=True)
        events = scope / "cgroup.events"
        identity: process_stop.RunSliceIdentity = {
            "unit": scope.name, "path": "/" + str(scope.relative_to(cgroups)),
            "device": scope.stat().st_dev, "inode": scope.stat().st_ino,
        }
        record.update(pid=DEAD_PID, pane_dispatch_id=dispatch, exit_code=0, command_slice=identity)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        original = path.read_bytes()
        with (patch.object(process_stop, "CGROUP_ROOT", cgroups),
              patch.object(process_stop, "_term_slice") as term,
              patch.object(detached_run_process, "supervises", return_value=True)):
            reason = "Stop the private command."
            with self.assertRaisesRegex(process_stop.SliceStopFailed, "cannot read cgroup.events"):
                _ = detached_runs.stop_command(path, reason)
            self.assertEqual(path.read_bytes(), original)
            _ = events.write_text("populated 0\n")
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            self.assertEqual(finish(path, 0), 0)
            (target, text), = self.inputs
            self.assertEqual(target, row.id)
            self.assertIn("Result: PASS (exit 0)", text)
            self.assertNotIn("FAIL (cleanup", text)
            with (patch.object(waiter_fixture, "run_command", return_value=0),
                  patch.object(detached_runs, "scope_prefix", return_value=[])):
                self.assertEqual(run_and_finish(path), 0)
            term.assert_not_called()
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(self.notices, [])
        self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir), progress_history.ActiveDispatch)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["status"], "finished")
        self.assertNotIn("stop_reason", saved)
        self.assertNotIn("run_stop_committed", saved)
        self.assertNotIn("scope_error", saved)

    def test_director_stop_keeps_the_owning_pass_without_done(self) -> None:
        self.assert_committed_stop_keeps_owning_pass(interrupted=False)

    def test_stop_commit_survives_stopper_exit_after_signal(self) -> None:
        self.assert_committed_stop_keeps_owning_pass(interrupted=True)

    def assert_committed_stop_keeps_owning_pass(self, *, interrupted: bool) -> None:
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        record = self.record(row)
        cgroups = self.fixture.root / "cgroups"
        scope = cgroups / "builds.slice/builds-detached.slice/builds-detached-directorstop.slice"
        scope.mkdir(parents=True)
        events = scope / "cgroup.events"
        _ = events.write_text("populated 1\n")
        identity: process_stop.RunSliceIdentity = {
            "unit": scope.name, "path": "/" + str(scope.relative_to(cgroups)),
            "device": scope.stat().st_dev, "inode": scope.stat().st_ino,
        }
        record.update(pid=DEAD_PID, command_slice=identity, pane_dispatch_id=dispatch)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        reason = "Stop the private command."

        signals = 0

        def finish_scope(_directory: int, saved_scope: process_stop.RunSliceIdentity) -> None:
            nonlocal signals
            self.assertEqual(saved_scope, identity)
            pending = worker_lifecycle.read_json_object(path)
            self.assertEqual(pending.get("stop_reason"), reason)
            self.assertIs(pending.get("run_stop_committed"), True)
            self.assertNotIn("finished_at", pending)
            signals += 1
            if interrupted and signals == 1:
                raise SystemExit("fixture stopper died after TERM")
            _ = events.write_text("populated 0\n")

        if not process_stop.supported():
            original = path.read_bytes()
            with patch.object(process_stop, "_term_slice") as term:
                self.assertFalse(detached_runs.stop_command(path, reason))
                term.assert_not_called()
            self.assertEqual(path.read_bytes(), original)
            self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir), progress_history.ActiveDispatch)
            return

        _ = self.enterContext(patch.object(process_stop, "CGROUP_ROOT", cgroups))
        with patch.object(process_stop, "_term_slice", side_effect=finish_scope):
            if interrupted:
                with self.assertRaisesRegex(SystemExit, "fixture stopper died after TERM"):
                    _ = detached_runs.stop_command(path, reason)
                self.assertEqual(events.read_text(), "populated 1\n")
                pending = worker_lifecycle.read_json_object(path)
                self.assertNotIn("finished_at", pending)
                self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir),
                                      progress_history.ActiveDispatch)
                with patch.object(detached_run_process, "supervises", return_value=False):
                    self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [path.stem])
            else:
                self.assertTrue(detached_runs.stop_command(path, reason))
                self.assertTrue(detached_runs.stop_command(path, "A repeat."))
                self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir),
                                      progress_history.ActiveDispatch)
        self.assertEqual(signals, 2 if interrupted else 1)
        saved = cast(detached_runs.RunRecord, json.loads(path.read_text()))
        self.assertEqual(saved.get("stop_reason"), reason)
        self.assertIs(saved.get("run_stop_committed"), True)
        self.assertTrue(process_stop.slice_has_ended(identity))
        self.assertNotIn("self_stop", saved)
        if interrupted:
            self.assertTrue(saved.get("finished_at"))
            self.assertIn("Result: STOPPED (no exit status)", detached_runs.result_text(
                saved, detached_runs.command_result(saved)))
        else:
            saved["exit_code"] = 143
            write_text_atomic(path, json.dumps(saved))
        self.assertEqual(finish(path, 143), 0)
        active = progress_history.active_dispatch(row.id, self.run_dir)
        assert isinstance(active, progress_history.ActiveDispatch)
        self.assertEqual(active.instance_id, dispatch)
        passed = worker_panes.worker_pass(row, self.run_dir)
        self.assertEqual(passed.get("status"), "active")
        self.assertNotIsInstance(progress_history.hook_completion(passed), progress_history.HookCompletion)
        self.assertIn("w1:p1", self.fixture.world.locations)
        member = staff.snapshot().by_id(row.id)
        assert member is not None
        self.assertEqual(member.current_session, row.current_session)
        self.assertIsInstance(worker_panes.worker_dispatch_state(row, self.run_dir), worker_panes.DispatchHoldsWorker)
        self.assertEqual(finish(path, 143), 0)
        final_record = path.read_bytes()
        self.assertFalse(detached_runs.stop_command(path, reason))
        self.assertEqual(path.read_bytes(), final_record)
        self.assertFalse(reply.exists())
        (target, text), = self.inputs
        self.assertEqual(target, row.id)
        self.assertIn("Result: STOPPED", text)
        self.assertIn(f"Stop reason: {reason}", text)
        self.assertEqual(self.notices, [])

    def test_explicit_stop_keeps_a_pass_when_ownership_or_end_is_unproved(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        original = (self.run_dir / unit_runs.STATE_FILE).read_bytes()
        cases = (
            ("no pane pass", "", False),
            ("different pass", "older-pass", False),
            ("live group", dispatch, True),
        )
        for run_id, linked, live in cases:
            with self.subTest(run=run_id):
                record = self.record(row, run_id.replace(" ", "-"))
                record.update(pid=DEAD_PID, command_group=DEAD_PID, command_started="private-start",
                              pane_dispatch_id=linked)
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))
                with (patch.object(detached_run_process, "supervisor_match", return_value=True),
                      patch.object(process_start, "process_start", return_value=process_start.Started("private-start")),
                      patch.object(detached_runs, "_signal_stopped_command"),
                      contextlib.redirect_stdout(io.StringIO())):
                    self.assertTrue(self.record_confirmed_group_stop(path, "Private stop."))
                saved = cast(detached_runs.RunRecord, json.loads(path.read_text()))
                saved["exit_code"] = 143
                write_text_atomic(path, json.dumps(saved))
                with (patch.object(detached_runs, "_group_is_live", return_value=live),
                      contextlib.redirect_stderr(io.StringIO()) as error):
                    if live:
                        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
                        continue
                    self.assertEqual(finish(path, 143), 0)
                reason = ("the worker pass does not match the detached result" if linked
                          else "no finished run matches the worker pass")
                self.assertEqual(error.getvalue(), f"deliver-kept: {path.stem}: {reason}\n")
                self.assertEqual((self.run_dir / unit_runs.STATE_FILE).read_bytes(), original)
                self.assertFalse(reply.exists())
        self.assertFalse(self.inputs)
        queued = send.read_queue(send.queue_path(send.staff_queue_key(row.id)))
        self.assertCountEqual([entry["key"] for entry in queued],
                              ["detached-run:no-pane-pass", "detached-run:different-pass"])
        # The message-owner duty gets each result when the last try ends. The director gets nothing.
        due = datetime.fromtimestamp(max(entry.get("kept_notice_at", 0) for entry in queued), timezone.utc)
        with patch.object(send, "now", return_value=due), contextlib.redirect_stderr(io.StringIO()):
            for _ in queued:
                _ = send.deliver_kept(row.id)
        for name in ("no-pane-pass", "different-pass"):
            self.assertEqual(self.duty_copies(name), 1)
        self.assertFalse([entry for entry in send.read_queue(send.queue_path(send.staff_queue_key(row.id))) if send.active_kept(entry)])
        self.assertFalse(self.notices)

    def cancel_pass_after_result(self, row: staff.StaffRow, dispatch: str, path: Path) -> None:
        """Exercise pass cancellation separately from delivery of a stopped run."""
        self.assertEqual(finish(path, 143), 0)
        parent = self.fixture.parent
        notice = progress_history.stop_dispatch(self.run_dir, row.name, dispatch, row, parent.id,
                                                run_id="", reason="Private stop.")
        self.assertIsInstance(notice, progress_history.StoppedPassNotice)
        passed = progress_history.pass_for_finalization(self.run_dir, dispatch)
        completion = progress_history.hook_completion(passed)
        assert isinstance(completion, progress_history.HookCompletion)
        decision = turn_end.stopped_notice(row, parent, self.run_dir, passed, completion)
        _ = turn_end.close_stopped_after_notice(row, parent, self.run_dir, dispatch, completion, decision,
                                                 turn_end.EventKind.RUN_FINISHED).send_notice()

    def create_stopped_run(self, row: staff.StaffRow, dispatch: str) -> Path:
        record = self.record(row)
        record.update(pid=DEAD_PID, command_group=DEAD_PID, exit_code=143, run_stop_committed=True,
                      stop_reason="Private stop.", pane_dispatch_id=dispatch)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        return path

    def linked_run(self) -> tuple[staff.StaffRow, Path]:
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        record = self.record(row)
        record.update(pid=DEAD_PID, pane_dispatch_id=dispatch)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        return row, path

    def test_interrupted_reply_ignores_a_consumed_result_with_a_pending_director(self) -> None:
        row, path = self.linked_run()
        with patch.object(detached_runs, "_send_result", side_effect=InterruptedError("lost finisher")):
            self.assertEqual(finish(path, 0), detached_runs.FINISH_RETRY)
        passed = dict(worker_panes.worker_pass(row, self.run_dir), status="interrupted")

        def observe() -> worker_panes.OpenWorker:
            return worker_panes.OpenWorker(row, "w1:p1", "", herdr.AgentStatus.IDLE)

        self.assertIs(worker.reply_wait(row, self.run_dir, passed, observe), worker.CompletionRecovery.WAITING_ON_REPLY)
        with patch.object(send, "_send", return_value=send.Result("retry", "busy")):
            self.assertFalse(send.report_resume_failure(row.id, path.stem, "pane closed", ""))
            _ = send.deliver_kept(row.id)
        self.assertEqual(len(self.inputs), 1)
        self.assertIs(worker.reply_wait(row, self.run_dir, passed, observe), worker.CompletionRecovery.NO_PENDING_NOTICE)
        _ = detached_runs.main(["finish", str(path)])
        _ = send.deliver_kept(row.id)
        self.assertEqual(len(self.inputs), 1)
        (target, body), = self.notices
        self.assertEqual(target, send.staff_queue_key(self.fixture.parent.id))
        self.assertIn(str(path.with_suffix(".log")), body)

    def test_parked_worker_restores_only_for_an_unread_sibling(self) -> None:
        row, path = self.linked_run()
        with patch.object(detached_runs, "_send_result", side_effect=InterruptedError("lost finisher")):
            self.assertEqual(finish(path, 0), detached_runs.FINISH_RETRY)
        with patch.object(send, "_send", return_value=send.Result("retry", "busy")):
            self.assertFalse(send.report_resume_failure(row.id, path.stem, "pane closed", ""))
            _ = send.deliver_kept(row.id)
            self.assertEqual(len(self.inputs), 1)
            self.fixture.world.remove_pane("w1:p1")
            dispatch = str(worker_panes.worker_pass(row, self.run_dir)["instance_id"])
            launch = progress_history.ParkedWorkerLaunch(row.current_session, "codex", "fixture-model", "", "", "", "")
            self.assertTrue(progress_history.record_worker_park(self.run_dir, row.id, dispatch, dispatch, launch=launch))
            _ = detached_runs.main(["finish", str(path)])
            self.assertTrue(progress_history.parked_worker_pass(worker_panes.worker_pass(row, self.run_dir)))
            self.assertEqual(len(self.inputs), 1)
        sibling = self.record(row, "sibling")
        sibling.update(pid=DEAD_PID, pane_dispatch_id=dispatch)
        second = Path(sibling["log"]).with_suffix(".json")
        write_text_atomic(second, json.dumps(sibling))
        self.assertEqual(finish(second, 0), 0)
        _ = send.deliver_kept(row.id)
        self.assertFalse(progress_history.parked_worker_pass(worker_panes.worker_pass(row, self.run_dir)))
        self.assertEqual(len(self.inputs), 2)
        self.assertIn("sibling", self.inputs[-1][1])

    def test_result_for_an_active_pass_reaches_only_the_worker(self) -> None:
        row, path = self.linked_run()
        self.assertEqual(finish(path, 0), 0)
        (target, body), = self.inputs
        self.assertEqual(target, row.id)
        self.assertIn("Result: PASS", body)
        self.assertFalse(self.notices)

    def test_pass_stage_cannot_change_during_result_check_send_and_save(self) -> None:
        self.result_sender.close()
        row, path = self.linked_run()
        stage = pass_recorder.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        dispatch = stage.completion_id
        following = replace(stage, completion_id=f"{dispatch}-second-stage")
        steps: list[str] = []

        def change_stage(step: str) -> None:
            steps.append(step)
            with self.assertRaises(BlockingIOError, msg=step), worker_panes.worker_id_lock(row.id):
                progress_history.save_dispatch_delivery(self.run_dir, dispatch, following)

        check, transport, deliver = (
            detached_results.matching_finished_result, send._send, send.send_kept)  # pyright: ignore[reportPrivateUsage]

        def checked(worker: staff.StaffRow, run: Path, passed: dict[str, object],
                    run_id: str) -> detached_run_record.RunRecord | None:
            record = check(worker, run, passed, run_id)
            change_stage("check")
            return record

        def sent(options: send.Options, *, membership: staff.StaffSnapshot) -> send.Result:
            change_stage("send")
            return transport(options, membership=membership)

        def saved(entry: send.QueuedMessage, receipt: str) -> send.Result:
            result = deliver(entry, receipt)
            self.assertTrue(send.once_accepted(receipt))
            change_stage("save")
            return result

        with (patch.object(detached_results, "matching_finished_result", new=checked),
              patch.object(send, "_send", new=sent), patch.object(send, "send_kept", new=saved)):
            self.assertEqual(finish(path, 0), 0)
        self.assertEqual(steps, ["check", "send", "save"])
        (target, body), = self.notices
        self.assertEqual(target, send.staff_queue_key(row.id))
        self.assertIn("Result: PASS", body)
        with worker_panes.worker_id_lock(row.id):
            progress_history.save_dispatch_delivery(self.run_dir, dispatch, following)
        passed = worker_panes.worker_pass(row, self.run_dir)
        self.assertEqual(pass_recorder.dispatch_delivery(passed).completion_id, following.completion_id)

    def test_result_after_pass_cancellation_reaches_the_director_at_once(self) -> None:
        row, path = self.linked_run()
        self.assertEqual(progress_history.cancel_worker_passes(self.run_dir, row.id), 1)
        self.assertEqual(finish(path, 0), 0)
        self.assertFalse(self.inputs)
        self.assertEqual(len(self.notices), 1)
        target, body = self.notices[0]
        self.assertEqual(target, send.staff_queue_key(self.fixture.parent.id))
        self.assertIn("Result: PASS", body)
        self.assertFalse(send.read_queue(send.queue_path(send.staff_queue_key(row.id))))

    def test_canceled_pass_result_never_goes_to_the_duty(self) -> None:
        row, path = self.linked_run()
        self.assertEqual(progress_history.cancel_worker_passes(self.run_dir, row.id), 1)
        with patch.object(send, "hand_off_kept", return_value=send.DirectorHandoff.RETRY):
            self.assertEqual(finish(path, 0), 0)
            queue = send.queue_path(send.staff_queue_key(row.id))
            saved, = send.read_queue(queue)
            deadline = datetime.fromtimestamp(saved.get("kept_notice_at", 0), timezone.utc)
            with (patch.object(send, "now", return_value=deadline),
                  patch.object(send, "keep_for_reader") as duty):
                _ = send.check_kept_notices(row)
                send.release_kept(row.id, {})
                duty.assert_not_called()
                self.assertFalse(self.notices)
        send.release_kept(row.id, {}, ready=True)
        self.assertEqual(len(self.notices), 1)
        self.assertFalse(send.read_queue(queue))

    def test_run_started_after_pass_cancellation_delivers_to_the_director(self) -> None:
        self.check_result_after_stop(change_phase=False)

    def test_run_after_stop_and_phase_change_reaches_the_director(self) -> None:
        self.check_result_after_stop(change_phase=True)

    def test_custom_result_after_stop_reaches_the_director(self) -> None:
        self.check_result_after_stop(change_phase=True, custom_result=True)

    def test_run_after_failed_assignment_still_reaches_the_director(self) -> None:
        self.check_result_after_stop(change_phase=False, fail_start=True)

    def test_run_before_assignment_acceptance_still_reaches_the_director(self) -> None:
        self.check_result_after_stop(change_phase=False, pending_start=True)

    def check_result_after_stop(self, *, change_phase: bool, fail_start: bool = False,
                                pending_start: bool = False, custom_result: bool = False) -> None:
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        stopped = self.create_stopped_run(row, dispatch)
        with (patch.object(detached_runs, "_group_is_live", return_value=False),
              patch.object(worker_panes, "close", return_value=worker_panes.Kept("The worker still runs."))):
            self.cancel_pass_after_result(row, dispatch, stopped)
        self.assertIn("Result: STOPPED", self.inputs[0][1])
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir).get("status"), "canceled")
        if change_phase:
            state_path = self.run_dir / unit_runs.STATE_FILE
            state = cast(dict[str, object], json.loads(state_path.read_text()))
            state["open_phases"] = []
            write_text_atomic(state_path, json.dumps(state))
            arguments = ["progress_history.py", "start-phase", "--session-dir", str(self.run_dir),
                         "--phase-id", "41", "--phase-title", "Next"]
            with (patch.object(sys, "argv", arguments),
                  patch("scripts.direct.phase_reservation.reset_for_start"),
                  patch("scripts.direct.phase_reservation.restore")):
                progress_history.main()
            self.assertEqual(json.loads(state_path.read_text())["pass"], {})

        def start_pass() -> str:
            return progress_history.begin_dispatch(
                self.run_dir, slot=row.name, phase="41" if change_phase else "40", role="impl",
                worker_name=row.name, worker_id=row.id, launcher_command=["private-launcher"],
                prompt=self.fixture.root / "assignment.txt", kind="impl", lens="")

        if fail_start:
            progress_history.fail_dispatch_start(self.run_dir, row.name, start_pass())
        pending_pass = start_pass() if pending_start else ""
        self.inputs.clear()
        self.notices.clear()
        caller = detached_runs.PaneCaller(str(self.run_dir), row.name, row.id)
        with (patch.object(detached_runs, "caller_from_environment", return_value=caller),
              patch.object(detached_runs, "_launch_supervisor", return_value=SimpleNamespace(pid=DEAD_PID)),
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(detached_runs.main(["start", "--kind", "other", "--label", "later check", "--", "true"]), 0)
        later, = stopped.parent.glob(f"*@{row.id}.json")
        self.assertEqual(detached_run_record.read_detached_record(later).get("pane_dispatch_id"), "")
        if custom_result:
            custom = later.with_suffix(".done")
            write_text_atomic(custom, "Custom completion.")
            record = detached_run_record.read_detached_record(later)
            record["done_message_file"] = str(custom)
            write_text_atomic(later, json.dumps(record))
        self.assertEqual(finish(later, 0), 0)
        self.assertFalse(self.inputs)
        owner = send.staff_queue_key(row.id)
        self.assertFalse(send.pending(owner))
        self.assertEqual(len(self.notices), 1)
        send.release_kept(row.id, {})
        (target, text), = self.notices
        self.assertEqual(target, send.staff_queue_key(self.fixture.parent.id))
        if custom_result:
            self.assertIn("Custom completion.", text)
            self.assertIn(str(later.with_suffix(".log")), text)
        self.assertIn(later.stem, text)
        self.assertIn("Result: PASS (exit 0)", text)
        self.assertFalse(send.read_queue(send.queue_path(owner)))
        new_pass = pending_pass or start_pass()
        progress_history.confirm_assignment_submission(self.run_dir, new_pass, new_pass)
        accepted = progress_history.active_dispatch(row.id, self.run_dir)
        assert isinstance(accepted, progress_history.ActiveDispatch)
        self.assertFalse(accepted.after_stop)
        progress_history.complete_dispatch(self.run_dir, row.name, new_pass)
        self.assertEqual(progress_history.active_dispatch(row.id, self.run_dir), progress_history.NoActiveDispatch())

    def stopped_diagnostic_fixture(self, *, end_worker: bool = False) -> StoppedDiagnosticFixture:
        agent = test_worker.DispatchAgent(self.fixture)
        agent.pane_commands(self)
        row = self.fixture.worker("impl", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        delivery = pass_recorder.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        progress_history.save_dispatch_delivery(self.run_dir, dispatch,
            replace(delivery, actions=replace(delivery.actions, end_worker=end_worker)))
        agent.append(pane, "user", delivery.line)
        path = self.create_stopped_run(row, dispatch)
        with (patch.object(detached_runs, "_group_is_live", return_value=False),
              patch.object(worker_panes, "close", return_value=worker_panes.Kept("fixture defers pane close"))):
            self.cancel_pass_after_result(row, dispatch, path)
        agent.append(pane, "assistant", f"The work is complete.\nDONE {dispatch}")
        self.fixture.world.locations[pane]["agent_status"] = "done"
        digest = hashlib.sha256(dispatch.encode()).hexdigest()
        diagnostics = self.run_dir / f".{digest}.completion-diagnostics.json"
        return StoppedDiagnosticFixture(agent, row, pane, dispatch, path, diagnostics)

    def saved_diagnostics(self, dispatch: str, legacy: Path) -> dict[str, bool]:
        """Read the pass diagnostics; a legacy file that no retry imported yet is on top."""
        record = pass_notices.read(self.run_dir, dispatch)
        saved = {} if record is None else {notice.text: notice.settled for notice in record.notices.values()
                                           if notice.kind == pass_notices.NoticeKind.DIAGNOSTIC}
        if legacy.is_file():
            saved |= {text: settled is True for text, settled in worker_lifecycle.read_json_object(legacy).items()}
        return saved

    def check_diagnostic_retry_after_close(self, *, end_worker: bool,
                                           retry: Literal["direct", "detached", "terminal run"]) -> None:
        case = self.stopped_diagnostic_fixture(end_worker=end_worker)
        parent = self.fixture.parent
        identity = case.row.id
        name = staff.WorkerName.parse(case.row.name)
        message = "detached run cleanup failed for impl: private cleanup failure"
        attempts: list[str] = []
        deliver = send.send

        def send_diagnostic(options: send.Options) -> send.Result:
            if send.body_text(options) == message:
                with worker_panes.worker_lock(parent.id, name) as hold:
                    self.assertIsInstance(hold, worker_panes.WorkerLockHold)
                self.assertEqual(options.sender_origin, send.ForwardedSender(send.CodexSender(str(case.row.current_session))))
                self.assertEqual(options.recipient_identity, send.LogicalRecipientIdentity(f"staff:{parent.id}"))
                attempts.append(message)
                if len(attempts) == 1:
                    return send.Result("failed", "private diagnostic send failed")
            return deliver(options)

        with patch.object(send, "send", side_effect=send_diagnostic):
            with (patch.object(detached_runs, "prune_finished", side_effect=OSError("private cleanup failure")),
                  contextlib.redirect_stderr(io.StringIO()) as errors,
                  worker_panes.worker_lock(parent.id, name) as hold):
                assert isinstance(hold, worker_panes.WorkerLockHold)
                self.assertEqual(turn_end.recover_stopped_in_run(self.run_dir, identity, hold=hold),
                                 worker.CompletionRecovery.RECOVERED)
                self.assertNotIn(case.pane, self.fixture.world.locations)
                self.assertEqual(attempts, [])
                if end_worker:
                    self.assertIsNotNone(staff.by_id(identity))
            self.assertIn("private diagnostic send failed", errors.getvalue())
            self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {message: False})
            saved = progress_history.hook_completion(progress_history.pass_for_finalization(self.run_dir, case.dispatch))
            assert isinstance(saved, progress_history.HookCompletion)
            self.assertTrue(saved.finished)
            self.assertEqual(attempts, [message])
            if end_worker:
                self.assertIsNotNone(staff.by_id(identity))
                # Retire the worker separately to test recovery after retirement.
                _ = staff.retire(identity)
                self.assertIsNone(staff.by_id(identity))
                replacement = self.fixture.worker("replacement", family="claude")
                prompt = self.fixture.root / "assignment.txt"
                _ = progress_history.begin_dispatch(self.run_dir, slot=name.value, phase="40", role="impl",
                    worker_name=replacement.name, worker_id=replacement.id, launcher_command=["replacement-launcher"],
                    prompt=prompt, kind="impl", lens="")
                self.assertEqual(progress_history.pass_for_finalization(self.run_dir, case.dispatch), {})
            if retry == "terminal run":
                _ = staff.clear_run(parent.id, self.run_dir)
                fields = unit_runs.read_run_fields(self.run_dir)
                fields.update(status="stopped", finished_at=1)
                write_text_atomic(self.run_dir / unit_runs.STATE_FILE, json.dumps(fields))
                case.detached_record.unlink()
            for _ in range(2):
                if retry == "direct":
                    result = turn_end.recover_stopped_in_run(self.run_dir, identity)
                    expected = worker.CompletionRecovery.PENDING_CLOSE if end_worker else worker.CompletionRecovery.NO_PENDING_NOTICE
                    self.assertEqual(result, expected)
                else:
                    arguments = ["progress_history.py", "recover-run-ends", "--root", str(self.run_dir.parent)]
                    with patch.object(sys, "argv", arguments):
                        progress_history.main()
        self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {message: True})
        self.assertEqual(attempts, [message, message])
        self.assertEqual(case.agent.notices[1:], [message])

    def test_direct_recovery_retries_diagnostics_after_closing_the_pane(self) -> None:
        self.check_diagnostic_retry_after_close(end_worker=False, retry="direct")

    def test_direct_recovery_retries_after_retirement_and_pass_replacement(self) -> None:
        self.check_diagnostic_retry_after_close(end_worker=True, retry="direct")

    def test_terminal_run_recovery_retries_diagnostics_without_a_run_pointer(self) -> None:
        self.check_diagnostic_retry_after_close(end_worker=True, retry="terminal run")

    def test_blocked_stopped_cleanup_retries_diagnostics_from_every_receipt(self) -> None:
        case = self.stopped_diagnostic_fixture()
        prompt = self.fixture.root / "assignment.txt"
        later = progress_history.begin_dispatch(self.run_dir, slot=case.row.name, phase="40", role="impl",
            worker_name=case.row.name, worker_id=case.row.id, launcher_command=["later-launcher"],
            prompt=prompt, kind="impl", lens="")
        self.assertEqual(progress_history.cancel_worker_passes(self.run_dir, case.row.id), 1)
        digest = hashlib.sha256(later.encode()).hexdigest()
        later_path = self.run_dir / f".{digest}.completion-diagnostics.json"
        first_message, later_message = "First pending diagnostic.", "Later pending diagnostic."
        write_text_atomic(case.diagnostics, json.dumps({first_message: False}))
        write_text_atomic(later_path, json.dumps({later_message: False}))
        deliver = send.send

        def fail_first(options: send.Options) -> send.Result:
            if send.body_text(options) == first_message:
                return send.Result("failed", "private first diagnostic failure")
            return deliver(options)

        with (patch.object(turn_end, "_stopped_pane_use", return_value=worker.DispatchEvidenceUnknown("missing pane evidence")),
              patch.object(send, "send", side_effect=fail_first), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(turn_end.recover_stopped_in_run(self.run_dir, case.row.id), worker.CompletionRecovery.PENDING_CLOSE)
        self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {first_message: False})
        self.assertEqual(self.saved_diagnostics(later, later_path), {later_message: True})
        self.assertEqual(case.agent.notices[1:], [later_message])
        parent = self.fixture.parent
        with worker_panes.worker_lock(parent.id, staff.WorkerName.parse(case.row.name)) as hold:
            assert isinstance(hold, worker_panes.WorkerLockHold)
            self.assertEqual(
                turn_end.recover_completion(
                    case.row, parent, self.run_dir, hold,
                    record=staff.snapshot(), pane=worker_panes.KeepCompletedPane.KEEP,
                ),
                worker.CompletionRecovery.NO_PENDING_NOTICE,
            )
            self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {first_message: False})
        self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {first_message: True})
        self.assertEqual(case.agent.notices[1:], [later_message, first_message])

    def test_stopped_diagnostic_added_during_delivery_survives_the_success_write(self) -> None:
        case = self.stopped_diagnostic_fixture()
        first, second = "First pending diagnostic.", "impl: kept pane: private close failure"
        write_text_atomic(case.diagnostics, json.dumps({first: False}))
        deliver = send.send

        def record_close_failure(options: send.Options) -> send.Result:
            if send.body_text(options) == first:
                parent = self.fixture.parent
                with worker_panes.worker_lock(parent.id, staff.WorkerName.parse(case.row.name)) as hold:
                    assert isinstance(hold, worker_panes.WorkerLockHold)
                    with (patch.object(worker_panes, "close", return_value=worker_panes.Kept("private close failure")),
                          self.assertRaisesRegex(ValueError, "private close failure")):
                        _ = turn_end.recover_stopped_in_run(self.run_dir, case.row.id, hold=hold)
                    self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {first: False, second: False})
            return deliver(options)

        with patch.object(send, "send", side_effect=record_close_failure):
            self.assertIs(turn_end.retry_stopped_diagnostics(self.run_dir), worker_panes.StoppedDiagnosticRecovery.PENDING)
        self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {first: True, second: False})
        self.assertIs(turn_end.retry_stopped_diagnostics(self.run_dir), worker_panes.StoppedDiagnosticRecovery.SETTLED)
        self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {first: True, second: True})
        self.assertEqual(case.agent.notices[1:], [first, second])

    def test_stopped_diagnostic_retry_keeps_the_message_key_after_a_success_write_failure(self) -> None:
        case = self.stopped_diagnostic_fixture()
        message = "Pending diagnostic."
        write_text_atomic(case.diagnostics, json.dumps({message: False}))
        deliver = send.send
        attempts: list[tuple[str | None, send.TransportRecipientIdentity | send.LogicalRecipientIdentity]] = []

        def deliver_once(options: send.Options) -> send.Result:
            receipt = options.key, options.recipient_identity
            if receipt in attempts:
                attempts.append(receipt)
                return send.Result("skipped", "private recipient has the message")
            attempts.append(receipt)
            return deliver(options)

        with patch.object(send, "send", side_effect=deliver_once):
            with (patch.object(pass_notices, "_settle", side_effect=OSError("private diagnostic stamp failure")),
                  contextlib.redirect_stderr(io.StringIO())):
                self.assertIs(turn_end.retry_stopped_diagnostics(self.run_dir), worker_panes.StoppedDiagnosticRecovery.PENDING)
            self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {message: False})
            self.assertIs(turn_end.retry_stopped_diagnostics(self.run_dir), worker_panes.StoppedDiagnosticRecovery.SETTLED)
        self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {message: True})
        first, second = attempts
        self.assertEqual(first, second)
        self.assertTrue(first[0])
        self.assertEqual(case.agent.notices[1:], [message])

    def test_busy_notice_lock_and_unreadable_receipt_leave_diagnostics_pending(self) -> None:
        case = self.stopped_diagnostic_fixture()
        message = "Pending diagnostic."
        write_text_atomic(case.diagnostics, json.dumps({message: False}))
        lock = case.diagnostics.with_name(case.diagnostics.name.replace(".completion-diagnostics.json",
                                                                        ".pass-notices.delivery.lock"))
        with lock.open("a") as delivery:
            fcntl.flock(delivery, fcntl.LOCK_EX)
            self.assertIs(turn_end.retry_stopped_diagnostics(self.run_dir), worker_panes.StoppedDiagnosticRecovery.PENDING)
        state = self.run_dir / unit_runs.STATE_FILE
        saved = state.read_bytes()
        write_text_atomic(state, "{")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIs(turn_end.retry_stopped_diagnostics(self.run_dir), worker_panes.StoppedDiagnosticRecovery.UNREADABLE)
            self.assertEqual(turn_end.recover_stopped_in_run(self.run_dir, case.row.id), worker.CompletionRecovery.PENDING_CLOSE)
        self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {message: False})
        self.assertEqual(case.agent.notices[1:], [])
        _ = state.write_bytes(saved)
        fields = unit_runs.read_run_fields(self.run_dir)
        receipts = pass_recorder.object_dict(fields["stopped_pass_notices"])
        assert receipts is not None
        fields["stopped_pass_notices"] = {"unreadable": "invalid private receipt", **receipts}
        write_text_atomic(state, json.dumps(fields))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIs(turn_end.retry_stopped_diagnostics(self.run_dir), worker_panes.StoppedDiagnosticRecovery.UNREADABLE)
        self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {message: True})
        _ = state.write_bytes(saved)
        self.assertIs(turn_end.retry_stopped_diagnostics(self.run_dir), worker_panes.StoppedDiagnosticRecovery.SETTLED)
        self.assertEqual(case.agent.notices[1:], [message])

    def test_stopped_diagnostic_retry_uses_the_saved_sender_and_director(self) -> None:
        case = self.stopped_diagnostic_fixture()
        parent = self.fixture.parent
        message = "Pending diagnostic."
        write_text_atomic(case.diagnostics, json.dumps({message: False}))
        owner = fixture_member("showrunner", name="new-owner")
        updated = staff.native_id(fixture_runtime_id("replacement-worker-session"))
        _ = staff.update_current_session(case.row.current_session, updated)
        fixture_session(updated, staff.ClaudeBackend())
        _ = staff.move(case.row.id, staff.ReportsTo(owner.id))
        deliver = send.send

        def check_recipient(options: send.Options) -> send.Result:
            self.assertEqual(options.recipient_identity, send.LogicalRecipientIdentity(f"staff:{parent.id}"))
            self.assertEqual(options.to, f"session:{parent.current_session}")
            self.assertEqual(options.sender_origin, send.ForwardedSender(send.CodexSender(str(case.row.current_session))))
            return deliver(options)

        with patch.object(send, "send", side_effect=check_recipient):
            self.assertIs(turn_end.retry_stopped_diagnostics(self.run_dir), worker_panes.StoppedDiagnosticRecovery.SETTLED)
        self.assertEqual(case.agent.notices[1:], [message])

    def stopped_pane_pass(self) -> StoppedPanePass:
        """Start a pane pass with no reply and save its stopped detached run."""
        agent = test_worker.DispatchAgent(self.fixture)
        agent.pane_commands(self)
        row = self.fixture.worker("impl", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        reply.unlink(missing_ok=True)
        delivery = pass_recorder.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent.append(pane, "user", delivery.line)
        return StoppedPanePass(agent, row, pane, dispatch, reply, self.create_stopped_run(row, dispatch))

    def late_done(self, case: StoppedPanePass) -> Path:
        """Send a late DONE for the stopped pass and return its saved reply."""
        result = f"The work is complete.\nDONE {case.dispatch}"
        case.agent.append(case.pane, "assistant", result)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(turn_end.handle(turn_end.WorkerEvent(str(case.row.current_session), reply=result)),
                             turn_end.TurnOutcome.STOPPED)
        late_reply = case.reply.with_name(f"reply_late_{case.dispatch}.txt")
        self.assertEqual(late_reply.read_text().rstrip(), result)
        return late_reply

    def assert_stop_notices(self, case: StoppedPanePass, late_reply: Path) -> None:
        """The director has the stop notice, then the late reply path, and the record settles the second."""
        stopped, replaced = case.agent.notices
        self.assertNotIn("reply", stopped)
        self.assertIn(f"stopped; reply {late_reply}\nPass {case.dispatch}.", replaced)
        record = pass_notices.read(self.run_dir, case.dispatch)
        assert record is not None
        self.assertIn(record.notices["stopped"].text, replaced)
        self.assertTrue(record.notices["stopped"].settled)

    def test_a_failed_stop_notice_retries_with_the_late_reply_path(self) -> None:
        case = self.stopped_pane_pass()
        case.agent.notice_failures = 1
        with (patch.object(detached_runs, "_group_is_live", return_value=False),
              self.assertRaisesRegex(ValueError, "director message failed")):
            self.cancel_pass_after_result(case.row, case.dispatch, case.detached_record)
        self.assertEqual(case.agent.notices, [])
        self.assertFalse(pass_notices.is_settled(self.run_dir, case.dispatch, "stopped"))

        late_reply = self.late_done(case)
        notice, = case.agent.notices
        self.assertIn(f"stopped; reply {late_reply}\nPass {case.dispatch}.", notice)
        self.assertTrue(pass_notices.is_settled(self.run_dir, case.dispatch, "stopped"))

    def test_a_late_reply_staged_during_the_stop_notice_send_reaches_the_director(self) -> None:
        case = self.stopped_pane_pass()
        deliver = send.send
        late_replies: list[Path] = []

        def stage_late_reply(options: send.Options) -> send.Result:
            result = deliver(options)
            if options.sender == "detached-runs":
                return result
            if not late_replies:
                # The stop notice send holds the delivery lock, so the late reply only stages its text here.
                with patch.object(pass_notices, "_deliver"):
                    late_replies.append(self.late_done(case))
            return result

        with (patch.object(send, "send", side_effect=stage_late_reply),
              patch.object(detached_runs, "_group_is_live", return_value=False)):
            self.cancel_pass_after_result(case.row, case.dispatch, case.detached_record)
        late_reply, = late_replies
        self.assertEqual(len(case.agent.notices), 1)
        self.assertFalse(pass_notices.is_settled(self.run_dir, case.dispatch, "stopped"))
        _ = turn_end.recover_stopped_in_run(self.run_dir, case.row.id)
        self.assert_stop_notices(case, late_reply)

    def test_a_late_reply_after_a_stop_notice_crash_reaches_the_director_through_retry(self) -> None:
        case = self.stopped_pane_pass()
        deliver = send.send

        def accept(options: send.Options) -> send.Result:
            result = deliver(options)
            if options.sender == "detached-runs":
                return result
            assert options.key is not None
            message = send.Message(send.staff_queue_key(self.fixture.parent.id), case.row.name, "", "", options.key)
            send.record_acceptance(message, send.now())
            return result

        _ = self.enterContext(patch.object(send, "STATE", self.fixture.root / "message-state"))
        _ = self.enterContext(patch.object(send, "send", side_effect=accept))
        with (patch.object(pass_notices, "_settle", side_effect=KeyboardInterrupt),
              patch.object(detached_runs, "_group_is_live", return_value=False),
              self.assertRaises(KeyboardInterrupt)):
            self.cancel_pass_after_result(case.row, case.dispatch, case.detached_record)
        self.assertEqual(len(case.agent.notices), 1)
        with patch.object(pass_notices, "_deliver"):
            late_reply = self.late_done(case)
        pass_notices.retry(self.run_dir)
        self.assert_stop_notices(case, late_reply)

    def test_legacy_diagnostics_without_a_saved_sender_keep_the_record_readable(self) -> None:
        case = self.stopped_diagnostic_fixture()
        state_path = pass_recorder.state_path(self.run_dir)
        state = worker_lifecycle.read_json_object(state_path)
        notices = cast(dict[str, dict[str, dict[str, object]]], state["stopped_pass_notices"])
        del notices[case.dispatch]["receipt"]["sender_native_id"]
        write_text_atomic(state_path, json.dumps(state))
        # A new worker session leaves no current sender for the stopped pass.
        updated = staff.native_id(fixture_runtime_id("replacement-worker-session"))
        _ = staff.update_current_session(case.row.current_session, updated)
        message = "Pending diagnostic."
        write_text_atomic(case.diagnostics, json.dumps({message: False}))
        deliver = send.send

        def check_sender(options: send.Options) -> send.Result:
            self.assertEqual(options.sender_origin, send.ForwardedSender(send.UnavailableSender()))
            return deliver(options)

        with patch.object(send, "send", side_effect=check_sender):
            self.assertIs(turn_end.retry_stopped_diagnostics(self.run_dir), worker_panes.StoppedDiagnosticRecovery.SETTLED)
        self.assertFalse(case.diagnostics.exists())
        record = pass_notices.read(self.run_dir, case.dispatch)
        assert record is not None
        self.assertEqual([(notice.text, notice.sender_native_id, notice.settled) for notice in record.notices.values()
                          if notice.kind == pass_notices.NoticeKind.DIAGNOSTIC], [(message, "unavailable", True)])
        self.assertEqual(case.agent.notices[1:], [message])

    def test_late_done_after_reassignment_uses_the_stopped_pass_receipt(self) -> None:
        for status in ("idle", "done", "working"):
            with self.subTest(status=status):
                self.check_late_done_after_reassignment(include_reply=True, pane_status=status)

    def test_stop_hook_without_reply_recovers_late_done_after_reassignment(self) -> None:
        self.check_late_done_after_reassignment(include_reply=False)

    def test_stop_hook_recovers_late_done_after_a_later_user_message(self) -> None:
        self.check_late_done_after_reassignment(include_reply=False, later_user_message=True)

    def test_stop_hook_saves_both_the_archived_and_current_replies(self) -> None:
        cases: tuple[tuple[Literal["", "directory", "invalid UTF-8"], bool], ...] = (
            ("", False), ("directory", False), ("invalid UTF-8", False),
            ("directory", True), ("invalid UTF-8", True))
        for archive_error, native_hook in cases:
            with self.subTest(archive_error=archive_error, native_hook=native_hook):
                self.check_late_done_after_reassignment(include_reply=False, replacement_reply="The work needs more time.",
                                                        archive_error=archive_error, native_hook=native_hook)

    def check_late_done_after_reassignment(self, *, include_reply: bool, later_user_message: bool = False,
                                           replacement_reply: str = "", detached_result: bool = False,
                                           pane_status: str = "idle",
                                           archive_error: Literal["", "directory", "invalid UTF-8"] = "",
                                           native_hook: bool = False) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        agent.pane_commands(self)
        row = self.fixture.worker("impl", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        old_delivery = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent.append(pane, "user", old_delivery.line)
        self.fixture.world.locations[pane]["agent_status"] = "working"
        path = self.create_stopped_run(row, dispatch)
        with patch.object(detached_runs, "_group_is_live", return_value=False):
            self.cancel_pass_after_result(row, dispatch, path)
        prompt = reply.with_name("replacement-assignment.txt")
        write_text_atomic(prompt, "Start the replacement pass.")
        replacement = progress_history.begin_dispatch(
            self.run_dir, slot=row.name, phase="40", role="impl", worker_name=row.name, worker_id=row.id,
            launcher_command=["replacement-launcher"], prompt=prompt, kind="impl", lens="")
        new_reply = reply.with_name("replacement-reply.txt")
        new_line = f"Read the unchanged prompt file {prompt}. End your final reply with DONE {replacement}."
        progress_history.save_dispatch_delivery(self.run_dir, replacement,
            progress_history.DispatchDelivery(new_line, replacement, str(new_reply), actions=old_delivery.actions))
        agent.append(pane, "user", new_line)
        self.fixture.world.locations[pane]["agent_status"] = pane_status
        current_pass = worker_panes.worker_pass(row, self.run_dir)
        result = f"The stopped pass has a late reply.\nDONE {dispatch}"
        hook: dict[str, object] = {"hook_event_name": "Stop", "session_id": str(row.current_session)}
        if include_reply:
            hook["last_assistant_message"] = result
        event = turn_end.hook_event(hook)
        late_reply = reply.with_name(f"reply_late_{dispatch}.txt")
        self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.IGNORED)
        self.assertFalse(late_reply.exists())
        agent.append(pane, "assistant", result)
        if detached_result:
            finished = self.record(row, "late-result")
            finished.update(status="finished", pane_dispatch_id=dispatch,
                            delivery=f"sent: worker {row.name} at {pane}")
            write_text_atomic(Path(finished["log"]).with_suffix(".json"), json.dumps(finished))
            self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.IGNORED)
            self.assertFalse(late_reply.exists())
            agent.append(pane, "user", "Detached run: late-result")
            self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.IGNORED)
            self.assertFalse(late_reply.exists())
            agent.append(pane, "assistant", result)
        if replacement_reply:
            agent.append(pane, "assistant", replacement_reply)
            hook["last_assistant_message"] = replacement_reply
            if archive_error:
                if archive_error == "directory":
                    late_reply.mkdir()
                else:
                    _ = late_reply.write_bytes(b"\xff")
            if native_hook:
                log = self.fixture.root / "state/herdr/turn-end-ignored.jsonl"
                before = log.read_text().splitlines() if log.exists() else []
                with (patch("sys.stdin", io.StringIO(json.dumps(hook))),
                      open(os.devnull, "w") as discarded, contextlib.redirect_stderr(discarded)):
                    self.assertEqual(turn_end.main(["--handle-hook"]), 0)
                after = log.read_text().splitlines() if log.exists() else []
                self.assertEqual(len(after), len(before) + 1)
                entry = cast(dict[str, str], json.loads(after[-1]))
                self.assertEqual(entry["worker_name"], row.name)
                self.assertEqual(entry["thread_id"], row.current_session)
                self.assertIn(str(late_reply), entry["reason"])
            else:
                with contextlib.redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(turn_end.handle(turn_end.hook_event(hook)), turn_end.TurnOutcome.NO_DONE)
                if archive_error:
                    lines = errors.getvalue().splitlines()
                    self.assertEqual(len(lines), 1)
                    self.assertIn(str(late_reply), lines[0])
                else:
                    self.assertEqual(late_reply.read_text().rstrip(), result)
            turn_reply = new_reply.with_stem(new_reply.stem + "_turn")
            self.assertEqual(turn_reply.read_text().rstrip(), replacement_reply)
            self.assertEqual(len(agent.notices), 2)
            self.assertIn(f"phase 40: no DONE; reply {turn_reply}", agent.notices[-1])
            self.assertIn(f"pass {replacement}", agent.notices[-1])
            return
        if later_user_message:
            agent.append(pane, "user", "Continue the replacement pass.")
        with patch.object(worker, "save_reply", wraps=worker.save_reply) as save:
            self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.STOPPED)
            if later_user_message:
                with patch.object(worker, "dispatch_receipt", wraps=worker.dispatch_receipt) as read_receipt:
                    _ = turn_end.handle(event)
                self.assertFalse(any(isinstance(call.kwargs.get("pane_pass"), progress_history.StoppedPassReceipt)
                                     for call in read_receipt.call_args_list))
                save.assert_called_once_with(late_reply, result)
        self.assertEqual(late_reply.read_text().rstrip(), result)
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir), current_pass)
        retained = progress_history.hook_completion(progress_history.pass_for_finalization(self.run_dir, dispatch))
        assert isinstance(retained, progress_history.HookCompletion)
        self.assertTrue(retained.finished)
        self.assertFalse(reply.exists())
        self.assertFalse(new_reply.exists())
        self.assertEqual(len(agent.notices), 1)
        self.assertIn("phase 40: stopped", agent.notices[0])
        self.assertIn(pane, self.fixture.world.locations)

    def test_stop_hook_skips_another_workers_unreadable_dispatch(self) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        agent.pane_commands(self)
        row = self.fixture.worker("impl", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        delivery = pass_recorder.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent.append(pane, "user", delivery.line)
        result = "The work needs more time."
        agent.append(pane, "assistant", result)

        other = self.fixture.worker("other", family="codex")
        other_run = self.fixture.root / "other-dispatch" / "run"
        state = other_run / unit_runs.STATE_FILE
        write_text_atomic(state, json.dumps({
            "owner_staff_id": self.fixture.parent.id,
            "history_file": str(other_run / "history.jsonl"),
            "open_phases": [{"id": "40", "instance_id": "other-phase", "status": "active"}],
        }))
        prompt = reply.with_name("other-assignment.txt")
        write_text_atomic(prompt, "Run the other private command.")
        _ = progress_history.begin_dispatch(other_run, slot=other.name, phase="40", role="impl",
            worker_name=other.name, worker_id=other.id, launcher_command=["other-launcher"],
            prompt=prompt, kind="impl", lens="")
        write_text_atomic(state, "Invalid dispatch state.")

        fallback = self.fixture.root / "fallback" / "run"
        archive = fallback / unit_runs.STATE_FILE
        archive.mkdir(parents=True)
        hook = turn_end.hook_event({"hook_event_name": "Stop", "session_id": str(row.current_session),
                                    "last_assistant_message": result})
        with (patch.object(worker_panes, "worker_fallback_run", return_value=fallback),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(turn_end.handle(hook), turn_end.TurnOutcome.NO_DONE)
        lines = errors.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn(str(archive), lines[0])
        self.assertNotIn(str(state), lines[0])
        self.assertEqual(reply.with_stem("reply_turn").read_text().rstrip(), result)
        self.assertEqual(len(agent.notices), 1)
        self.assertIn("phase 40: no DONE", agent.notices[0])
        self.assertIn(f"pass {dispatch}", agent.notices[0])

    def test_supervisor_waits_for_the_stopped_group_after_the_leader_exits(self) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        agent.pane_commands(self)
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        record = self.record(row)
        record.update(pid=DEAD_PID, command_group=DEAD_PID, command_started="private-start",
                      pane_dispatch_id=dispatch)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        with (patch.object(detached_run_process, "supervisor_match", return_value=True),
              patch.object(process_start, "process_start", return_value=process_start.Started("private-start")),
              patch.object(detached_runs, "_signal_stopped_command"),
              contextlib.redirect_stdout(io.StringIO())):
            self.assertTrue(self.record_confirmed_group_stop(path, "Private stop."))

        group_live = True

        def group_is_live(_group: int, **_options: object) -> bool:
            return group_live

        def release_group(_seconds: float) -> None:
            nonlocal group_live
            self.assertTrue(group_live)
            pending = cast(detached_runs.RunRecord, json.loads(path.read_text()))
            self.assertEqual((pending["status"], pending.get("exit_code")), ("running", 143))
            self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir), progress_history.ActiveDispatch)
            self.assertEqual(agent.notices, [])
            deliver.assert_not_called()
            group_live = False

        with (patch.object(waiter_fixture, "run_command", return_value=143),
              patch.object(detached_runs, "scope_prefix", return_value=[]),
              patch.object(detached_runs, "_group_is_live", side_effect=group_is_live),
              patch.object(time, "sleep", side_effect=release_group),
              patch.object(detached_runs, "_send_result", wraps=getattr(detached_runs, "_send_result")) as deliver):
            self.assertEqual(run_and_finish(path), 0)
            deliver.assert_called_once()
        self.assertFalse(group_live)
        self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir), progress_history.ActiveDispatch)
        self.assertEqual(json.loads(path.read_text())["status"], "finished")
        self.assertEqual(agent.notices, [])

    def test_native_caller_ignores_inherited_session_and_run(self) -> None:
        row = self.fixture.worker(family="claude")
        sibling = self.fixture.worker("sibling")
        registry = self.fixture.session_record(row.current_session, row.name)
        os.rename(registry, registry.with_name(f"{os.getpid()}.json"))
        stale_run = self.fixture.root / "stale-run"
        stale_run.mkdir()
        for inherited in ({"CLAUDE_CODE_SESSION_ID": sibling.current_session,
                           "UNIT_RUN_DIR": str(stale_run)}, {}):
            with self.subTest(inherited=bool(inherited)), patch.dict(os.environ, {
                    "CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": inherited.get("CLAUDE_CODE_SESSION_ID", ""),
                    "UNIT_RUN_DIR": str(stale_run)}):
                caller = detached_runs.caller_from_environment(inherited)
                self.assertIsInstance(caller, detached_runs.PaneCaller)
                assert isinstance(caller, detached_runs.PaneCaller)
                self.assertEqual((caller.staff_id, caller.session_dir), (row.id, str(self.run_dir)))
