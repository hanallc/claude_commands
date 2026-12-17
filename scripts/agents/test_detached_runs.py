"""Tests for detached_runs.py: detached runs that message the worker who started them."""

from __future__ import annotations

from scripts.berth import work_name
from scripts.direct import pass_record as pass_recorder
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib.groups_file_test_support import checked_groups_file, fixture_groups_file

from scripts.lint.memory_test_support import copy_config_file_fixture, write_config_fixture

import contextlib
import fcntl
import hashlib
import io
import json
import math
import multiprocessing
import os
import select
import shlex
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import time
import unittest
from weakref import ref
from collections.abc import Callable, Generator, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from importlib import import_module
from pathlib import Path
from threading import Barrier, Event, current_thread
from types import SimpleNamespace
from typing import IO, BinaryIO, Literal, cast, override
from unittest.mock import ANY, MagicMock, call, patch

from scripts.build_hold.owning_session import NoOwningSession
from scripts.accounts import accounts
from scripts.accounts.accounts import role_account
from scripts.production.staff_test_support import isolated_staff_file
from scripts.lib.signal_test_support import install_signal_pid_guard
from scripts.agents import detached_run_process, detached_run_record, detached_runs, pane_record, worker_lifecycle
from scripts.agents.detached_runs import deliver_in_fresh_process
from scripts.agents import detached_wait_test_support as waiter_fixture
from scripts.astra import astra_roles
from scripts.buildlog import treekey
from scripts.build_hold import build_hold, hold_enforcer, shared_state_defaults
from scripts.direct import progress_history, recorder_state
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import (atomic_file, conf, file_lock, module_budget, process_group, process_start, process_stop, session_call,
                         testing_marker, transcripts, unit_runs)
from scripts.lib.unit_runs_test_support import start_new_command
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lib.test_models_registry import write_registry
from scripts.lib.script_envelope import script_prompt
from scripts.herdr import pane_reader, herdr, herdr_types, pane_launch, pass_notices, turn_end, worker_panes
from scripts.herdr.worker_panes import worker_run
from scripts.herdr import test_worker_panes as pane_support
from scripts.message import review_hold, roster, send, send_later, sessions
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.lib.python_startup.sitecustomize import startup_pythonpath
from scripts.lib.fork_test_support import ForkChild, ForkChildren
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.socket_test_support import short_socket_directory
from scripts.message.repeat_guard_test_support import install_guard_test_budget
from scripts.production import staff, session_staff, test_worker, unit_lookup, worker, worker_admission
from scripts.production.production_doc import EnrolledPaths
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id, fixture_session
from scripts.whoami import usage_store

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


def deliver_in_fixture(path: Path) -> int:
    """Keep fake pane and sender calls inside the test process."""
    return detached_runs.main(["deliver", "--automatic", str(path)])


@contextlib.contextmanager
def stub_fixture_deferred_delivery() -> Generator[None]:
    """Keep deferred delivery children from using the fixture files during cleanup."""
    popen = cast(Callable[..., object], subprocess.Popen)
    deferred_delivery = [str(Path(detached_runs.__file__).resolve()), "deliver-deferred"]

    def spawn(args: object, *positional: object, **options: object) -> object:
        if isinstance(args, list) and args[1:3] == deferred_delivery:
            return SimpleNamespace(wait=lambda: 0)
        return popen(args, *positional, **options)

    with patch.object(subprocess, "Popen", new=spawn):
        yield


@contextlib.contextmanager
def observe_fixture_finishers(queue: Path) -> Generator[None]:
    """Record when each of the two finisher launchers exits."""
    launch = detached_runs._finish_launch_arguments  # pyright: ignore[reportPrivateUsage]

    def with_receipt(source: Path, record: Path | None = None, *, watch: bool = False) -> list[str]:
        arguments = launch(source, record, watch=watch)
        if not watch and record is None:
            return arguments
        receipt = queue / ("watch.exited" if watch else "wake.exited")
        script = 'receipt=$1; shift; "$@" > "$receipt.log" 2>&1; status=$?; echo "$status" > "$receipt"; exit "$status"'
        return ["/bin/sh", "-c", script, "fixture-finisher", str(receipt), *arguments]

    with patch.object(detached_runs, "_finish_launch_arguments", new=with_receipt):
        yield


def wait_for_fixture_finishers(test: unittest.TestCase, queue: Path) -> None:
    """Wait for both launchers before the fixture removes their state."""
    def drained() -> bool:
        if not ((queue / "watch.exited").is_file() and (queue / "wake.exited").is_file()):
            return False
        return not any(queue.glob("*.json")) and not any(queue.glob("*.delivery-job"))

    try:
        wait_until(drained, queue, timeout=30)
    except TimeoutError:
        entries = ", ".join(sorted(path.name for path in queue.iterdir()))
        test.fail(f"Fixture finishers did not exit and drain {queue} within 30 seconds. Entries: {entries}")


def finish_fixture_start_cleanup(runs: Path, reaped: detached_runs.OrphanReapResult, log: Path | None,
                                 _source: Path) -> None:
    """Run cleanup with the fixture's sender and pane mocks."""
    detached_runs._finish_start_cleanup(runs, reaped, prune=log is not None)  # pyright: ignore[reportPrivateUsage]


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
                                                        "DESIGN_ROLES_STATE": str(self.root / "astra/design-roles"),
                                                        "UNIT_RUN_DIR": str(self.session),
                                                        "BUILDLOG_SCOPE": "0",
                                                        "BUILDLOG_ITEM": "L2467",
                                                        "BUILDLOG_ITEM_SOURCE": "STANDING"}))
        config = self.root / "config"
        config.mkdir()
        for name in ("detached_runs", "send", "postmaster", "codex_daemon", "direct", "shutdown"):
            _ = copy_config_file_fixture(Path(__file__).resolve().parents[2] / f"config/{name}.conf",
                                         config / f"{name}.conf")
        write_session_retries_fixture(config)
        self.stack.enter_context(patch.dict(os.environ, {"CONF_DIR": str(config)}))
        self.sent = []
        _ = self.stack.enter_context(patch.object(treekey, "tree_key", return_value="key-1"))

        fixture = set_up_fixture(self.stack.callback, StaffTestCase())
        _, self.unit, _ = fixture.tree()
        self.unit = staff.set_worktree(self.unit.id, staff.PresentWorktree("natedev", self.root), expected=self.unit.worktree)
        self.stack.enter_context(patch.dict(os.environ, {
            "HOME": str(self.root),
            "XDG_STATE_HOME": str(self.root / "state"),
            "UNIT_RUN_DIR": str(self.session),
            "DESIGN_ROLES_STATE": str(self.root / "astra/design-roles"),
            "AGENT_NOTES_DIR": str(self.root / "notes"),
        }))
        write_text_atomic(self.session / unit_runs.STATE_FILE, json.dumps({"owner_staff_id": self.unit.id}))
        _ = self.stack.enter_context(patch("scripts.herdr.worker_panes.worker_run", return_value=self.session))
        self.worker_id = self.record_worker(WORKER, THREAD_ONE).id

        def deliver_fixture(member: staff.StaffRow, membership: staff.StaffSnapshot, text: str,
                            **options: object) -> send.Result:
            del membership, options
            path = session_staff.inbox_path(member.id)
            previous = cast(dict[str, object], json.loads(path.read_text())) if path.exists() else {}
            messages = cast(list[str], previous.get("messages", []))
            messages.append(text.split("\n", 1)[1])
            self.sent.append(text)
            write_text_atomic(path, json.dumps({"messages": messages}))
            return send.Result("queued", "private fixture")

        _ = self.stack.enter_context(patch.object(send, "deliver_worker_text", side_effect=deliver_fixture))
        _ = self.stack.enter_context(patch.object(detached_runs, "deliver_in_fresh_process",
                                                 side_effect=deliver_in_fixture))
        self.stack.enter_context(stub_fixture_deferred_delivery())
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
        self.update_record(path, tree_key="key-1", pid=pid)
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

    def test_twin_and_worker_records_require_a_readable_folder(self) -> None:
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir()
        error = PermissionError(13, "Permission denied", str(runs))
        for name, reader in (
                ("live_twin", lambda: detached_runs.live_twin(runs, self.worker_id, ["fixture"], "key-1")),
                ("worker_runs", lambda: detached_runs.worker_runs(runs, WORKER))):
            with self.subTest(reader=name), patch("os.scandir", side_effect=error):
                with self.assertRaises(PermissionError) as raised:
                    _ = reader()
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
            guard = LauncherHangGuard("live-run limit fixture")
            child = subprocess.Popen([*SUPERVISOR_STAND_IN, "detached_runs.py", "supervise", str(path)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            self.addCleanup(child.wait, timeout=guard.remaining())
            self.addCleanup(child.kill)
            assert child.stdin is not None and child.stdout is not None
            self.addCleanup(child.stdin.close)
            self.addCleanup(child.stdout.close)
            self.assertTrue(select.select([child.stdout], [], [], guard.remaining())[0])
            self.assertEqual(child.stdout.readline(), "ready\n")
            self.update_record(path, run_id=f"live-{index}", label=f"check {index}",
                               command=["fixture", str(index)], pid=child.pid,
                               tree_key="key-1")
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
        self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        return cast(detached_runs.RunRecord, json.loads(path.read_text(encoding="utf-8")))

    def finisher_queue(self) -> Path:
        queue = self.root / "state" / detached_runs.FINISH_QUEUE_NAME
        queue.mkdir(parents=True, exist_ok=True)
        self.addCleanup(wait_for_fixture_finishers, self, queue)
        return queue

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

        def deliver_pinned_result(path: Path) -> int:
            self.assertTrue(pinned_verify.is_file())
            self.assertTrue((pin / ".detached").is_file())
            return deliver_in_fixture(path)

        with (patch.dict(os.environ, {"VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(original),
                                      "VERIFY_SCRIPT_COMMIT": "a" * 40}),
              patch.object(detached_runs, "__file__", str(pin / "scripts/agents/detached_runs.py")),
              patch.object(detached_runs, "_launch_pinned_supervisor", return_value=SimpleNamespace(pid=4321)),
              patch.object(detached_runs, "deliver_in_fresh_process", new=deliver_pinned_result)):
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
                self.assertEqual(waiter_fixture.run_and_finish(record), 0)
        self.assertFalse(pin.exists())

    def test_verify_supervisor_reports_the_copy_when_cleanup_cannot_lock(self) -> None:
        original = self.root / "installed"
        record = self.record(["bash", str(original / "scripts/direct/verify.sh"), "check"])
        real_flock = fcntl.flock

        pin = self.root / "verify-scripts.fixture"
        pin.mkdir()
        self.stamp_pin(pin, original)

        def refuse_cleanup(lock: IO[str], operation: int) -> None:
            if Path(lock.name).name == ".sweep-lock":
                raise OSError("lock refused")
            real_flock(lock, operation)

        with (patch.dict(os.environ, {"VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(original),
                                      "VERIFY_SCRIPT_COMMIT": "a" * 40}),
              patch.object(detached_runs, "__file__", str(pin / "scripts/agents/detached_runs.py")),
              patch.object(waiter_fixture, "run_command", return_value=0),
              patch.object(fcntl, "flock", new=refuse_cleanup),
              contextlib.redirect_stderr(io.StringIO()) as errors,
              self.pin_handoff(pin)):
            self.assertEqual(waiter_fixture.run_and_finish(record), 0)
        self.assertTrue((pin / ".detached").is_file())
        self.assertEqual(errors.getvalue(),
                         f"kept for a manual removal list: {pin} (verify, cleanup lock or removal failed: lock refused)\n")

        def interrupt_cleanup(lock: IO[str], operation: int) -> None:
            if Path(lock.name).name == ".sweep-lock":
                signal.raise_signal(signal.SIGTERM)
            real_flock(lock, operation)

        with (patch.dict(os.environ, {"VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(original),
                                      "VERIFY_SCRIPT_COMMIT": "a" * 40}),
              patch.object(fcntl, "flock", new=interrupt_cleanup),
              contextlib.redirect_stderr(io.StringIO()) as errors,
              self.assertRaises(detached_runs.WaiterPinCleanupInterrupted) as stopped):
            _ = waiter_fixture.finish(record, 0)
        self.assertEqual(stopped.exception.code, 143)
        self.assertTrue((pin / ".detached").is_file())
        self.assertIn(f"{pin} (verify, cleanup interrupted by SIGTERM)", errors.getvalue())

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
            + "detached_runs.deliver = lambda _record, _result: 'fixture delivery'\n"
            + "detached_runs.deliver_in_fresh_process = lambda path: detached_runs.main(['deliver', str(path)])\n"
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

        queue = self.finisher_queue()
        with (observe_fixture_finishers(queue),
              patch.dict(os.environ, {"VERIFY_SCRIPT_PIN": str(pin), "VERIFY_SCRIPT_REPO": str(original),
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
        wait_until(lambda: all((queue / name).is_file() for name in ("watch.exited", "wake.exited")), queue, timeout=30)
        diagnostics = log.read_text() + "".join(output.read_text() for output in queue.glob("*.exited.log"))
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

    def test_the_waiter_wakes_the_finisher_from_the_recorded_main_checkout(self) -> None:
        main = self.root / "main"
        record = self.root / "run.json"
        saved = {"kind": "detect", "log": str(self.root / "run.log"), "finish_source_root": str(main)}
        with (patch.object(detached_runs, "_read_record", return_value=saved),
              patch.object(detached_runs, "scope_prefix", return_value=[]),
              patch.object(detached_runs, "command_to_exec", return_value=["true"]),
              patch.object(detached_runs, "_start_waiter") as start, (self.root / "run.log").open("ab") as log):
            _ = detached_runs._launch_supervisor(record, log, str(self.root), 1.0)  # pyright: ignore[reportPrivateUsage]
        wake = cast(list[str], start.call_args.args[5])
        self.assertEqual(wake[4:6], [str(main / "scripts/lib/py"), str(main / "scripts/agents/detached_runs.py")])

    def test_supervisor_keeps_completion_when_the_command_changes_its_module(self) -> None:
        module_name = "_fixture_detached_completion"
        module = self.root / f"{module_name}.py"
        received = self.root / "completion-thread"
        settled = self.root / "settled-worker"
        write_text_atomic(module, "from pathlib import Path\n"
                          + "from scripts.herdr.worker_panes import StoppedDiagnosticRecovery\n"
                          + f"def run_finished(thread): Path({str(received)!r}).write_text(thread)\n"
                          + "def retry_stopped_diagnostics(run, worker):\n"
                          + f"    Path({str(settled)!r}).write_text(worker)\n"
                          + "    return StoppedDiagnosticRecovery.SETTLED\n")
        replacement = module.read_text().replace("write_text(thread)", "write_text('new code:' + thread)")
        path = self.record(["/bin/sh", "-c", 'printf "%s" "$1" > "$2"', "sh", replacement, str(module)])

        def completion_import(name: str) -> object:
            return import_module(module_name if name == "scripts.herdr.turn_end" else name)

        self.addCleanup(sys.modules.pop, module_name, None)
        with (patch.object(sys, "path", [str(self.root), *sys.path]),
              patch.object(detached_runs, "import_module", new=completion_import)):
            record = self.supervise(path)
        self.assertEqual(module.read_text(), replacement)
        self.assertIs(record.get("completion_after_slice_cleanup"), True)
        self.assertIn("supervisor_started", record)
        self.assertEqual(received.read_text(), "new code:" + self.worker_id)
        self.assertEqual(settled.read_text(), self.worker_id)
        self.assertIs(record.get("completion_pending"), False)
        message, = cast(list[str], self.pending()["messages"])
        self.assertIn("Result: PASS (exit 0)", message)

    # Criterion 1: start returns at once with a detached supervisor and a running record.
    def test_retired_worker_finishes_its_orphan_without_blocking_other_runs(self) -> None:
        path = self.record(["true"])
        self.update_record(path, pid=DEAD_PID, started_at=time.time() - 600)
        _ = staff.retire(self.worker_id)
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), ["r1"])
        record = cast(dict[str, object], json.loads(path.read_text()))
        self.assertEqual(record["status"], "finished")
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
        self.assertEqual(self.sent, [])

    def test_start_names_the_copy_variable_that_excludes_the_director_run(self) -> None:
        source = (self.root / "install").resolve()
        entry = source / "scripts/agents/detached_runs.py"
        runs = self.session.resolve() / detached_runs.DETACHED_RUNS_DIR
        director = detached_runs.DirectorCaller(self.unit.name, self.unit.id)
        for lease, variable in (("3", "COPIES_COMMAND_LEASE_FDS"), ("", "NUMBERED_COPY_LOCK_FD")):
            with (self.subTest(variable=variable),
                  patch.dict(os.environ, {"DEVTOOLS_TEST_RUN_FOLDER": "", "GATE_MODULE_TEMP_DIR": "",
                                          "COPIES_COMMAND_LEASE_FDS": lease, "NUMBERED_COPY_LOCK_FD": "4"}),
                  patch.object(testing_marker, "active_test_run_folder", return_value=None),
                  patch.object(detached_runs, "__file__", str(entry)),
                  patch.object(detached_runs, "caller_from_environment", return_value=director),
                  patch.object(detached_runs, "director_run_folder", return_value=self.session),
                  patch.object(subprocess, "Popen") as launch,
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(detached_runs.main(["start", "--", "true"]), 2)
                self.assertEqual(errors.getvalue(), f"detached_runs: {runs} is outside the private run root {source} "
                                 + f"(set by {variable}). Started nothing.\n")
                launch.assert_not_called()
                self.assertFalse(runs.exists())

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
            _ = write_config_fixture(self.root / "config/detached_runs.conf", "live_run_limit=1\n")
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
                spawned, output = self.start(command, to=renamed.name)
                spawned.assert_not_called()
                self.assertIn(f"run {original.stem} is already running", output)
                with self.supervisor_spawns() as spawn, contextlib.redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(detached_runs.main(["start", "--session-dir", str(self.session), "--to",
                                                        renamed.name, "--", "other command"]), 4)
                spawn.assert_not_called()
                self.assertIn(original.stem, errors.getvalue())

            with self.subTest(target="another owner receives the old name"):
                replacement = self.record_worker(WORKER, fixture_runtime_id("reused-detached-target"))
                spawned, _ = self.start(command, to=replacement.name)
                spawned.assert_called_once()
                new_path = Path(cast(list[str], spawned.call_args.args[0])[1])
                self.assertEqual(worker_lifecycle.read_json_object(new_path)["staff_id"], replacement.id)

            legacy_command = ["legacy-owner-check"]
            self.update_record(original, staff_id="", command=legacy_command)
            legacy_before = original.read_bytes()
            for limit in (1, 3):
                with self.subTest(target="legacy record has no owner ID", limit=limit):
                    _ = write_config_fixture(self.root / "config/detached_runs.conf", f"live_run_limit={limit}\n")
                    with (self.supervisor_spawns() as spawn, contextlib.redirect_stderr(io.StringIO()) as errors,
                          contextlib.redirect_stdout(io.StringIO()) as output):
                        self.assertEqual(detached_runs.main(["start", "--session-dir", str(self.session), "--to",
                                                            WORKER, "--", *legacy_command]), 2)
                    spawn.assert_not_called()
                    self.assertEqual(output.getvalue(), "")
                    self.assertIn(f"{original}: a matching run has no owner staff ID", errors.getvalue())
                    self.assertEqual(original.read_bytes(), legacy_before)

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

    def test_start_refuses_systemd_run_without_an_exact_scope_prefix(self) -> None:
        for command in (
            ["systemd-run", "--user", "--quiet", "--pipe", "--wait", "-p", "MemoryMax=4G", "true"],
            ["env", "/usr/bin/systemd-run", "--user", "--", "true", "--scope"],
            ["systemd-run", "--user", "true", "--scope"],
            ["systemd-run", "--description", "--scope", "true"],
            ["systemd-run", "--descript", "--scope", "--wait", "true"],
            ["systemd-run", "--scop", "true"],
            ["systemd-run", "--quiet", "--scope", "true"],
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
                    "detached_runs: Start with systemd-run --scope --collect or systemd-run --user --scope --collect. "
                    + "Use the exact option names in that order.",
                ])

    def test_start_accepts_scope_plain_command_and_shell_text(self) -> None:
        for command in (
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

    def test_start_refuses_at_the_live_run_limit_without_a_record_or_supervisor(self) -> None:
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "live_run_limit=3\n")
        paths = self.seat_runs(3)
        before = {path: path.read_bytes() for path in paths}
        with patch.object(subprocess, "Popen") as popen, \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = detached_runs.main(["start", "--session-dir", str(self.session), "--to", WORKER,
                                   "--label", "fourth check", "--", "new-check"])
        self.assertEqual(code, 4)
        popen.assert_not_called()
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(set(paths[0].parent.glob("*.json")), set(paths))
        self.assertEqual({path: path.read_bytes() for path in paths}, before)
        self.assertEqual(list(paths[0].parent.glob("*.log")), [])
        self.assertIn("live-run limit 3", err.getvalue())
        for index in range(3):
            self.assertIn(f"live-{index}: check {index}", err.getvalue())
        self.assertIn("next message", err.getvalue())
        self.assertIn("more files in one run", err.getvalue())

    def test_a_finished_run_frees_a_place_for_the_next_start(self) -> None:
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "live_run_limit=3\n")
        paths = self.seat_runs(3)
        self.update_record(paths[0], status="finished", exit_code=0)
        popen, _ = self.start(["new-check"])
        popen.assert_called_once()
        # The start also deletes the finished run: its worker has no open pass.
        self.assertEqual(len(list(paths[0].parent.glob("*.json"))), 3)
        self.assertFalse(paths[0].exists())

    def finished_run(self, run_id: str, worker: str = WORKER, **fields: object) -> Path:
        """A finished record with its log and lock files. It ended before the keep age unless a field says otherwise."""
        path = self.record(["fixture", run_id]).replace(self.session / detached_runs.DETACHED_RUNS_DIR / f"{run_id}.json")
        self.update_record(path, **{"run_id": run_id, "worker": worker, "status": "finished", "exit_code": 0,
                                    "log": str(path.with_suffix(".log")), "finished_at": OLD_END, **fields})
        for name in (f"{run_id}.log", f"{run_id}.record.lock", f".{run_id}.delivery.lock"):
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

    def test_deferred_delivery_removes_a_retry_lock_opened_after_prune(self) -> None:
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                path = self.finished_run("late-retry", pid=DEAD_PID)
                lock = path.with_name(f".{path.stem}.retry.lock")

                def read_pruned_record(record: Path) -> None:
                    self.assertEqual(record, path)
                    self.assertFalse(record.exists())
                    if replaced:
                        lock.unlink()
                        _ = lock.write_text("replacement", encoding="utf-8")

                with (self.prune_before_run_lock(path, lock),
                      patch.object(detached_runs, "_read_record_if_present", new=read_pruned_record)):
                    self.assertEqual(detached_runs.main(["deliver-deferred", str(path)]), 0)
                if replaced:
                    self.assertEqual(lock.read_text(encoding="utf-8"), "replacement")
                else:
                    self.assertEqual(self.run_files(path.stem), [])
        missing = self.session / "absent" / "late-retry.json"
        self.assertEqual(detached_runs.main(["deliver-deferred", str(missing)]), 0)

    def test_deferred_delivery_reopens_a_lock_removed_during_cleanup(self) -> None:
        for replace_after_unlink in (False, True):
            with self.subTest(replace_after_unlink=replace_after_unlink):
                path = self.finished_run("retry-during-cleanup", pid=DEAD_PID)
                lock = path.with_name(f".{path.stem}.retry.lock")
                unlink = Path.unlink
                flock = fcntl.flock
                cleanup_interrupted = False
                replacement_unlinked = False
                checked = False

                def flock_after_unlink(descriptor: int | IO[str], operation: int) -> None:
                    nonlocal replacement_unlinked
                    if not replacement_unlinked:
                        replacement_unlinked = True
                        unlink(lock)
                        if replace_after_unlink:
                            lock.touch()
                    flock(descriptor, operation)

                def read_under_current_lock(record: Path) -> None:
                    nonlocal checked
                    checked = True
                    self.assertEqual(record, path)
                    self.assertFalse(record.exists())
                    self.assertTrue(lock.exists(), "The opener used an unlinked lock.")
                    with lock.open("r") as current, self.assertRaises(BlockingIOError):
                        flock(current, fcntl.LOCK_EX | fcntl.LOCK_NB)

                def interrupt_cleanup(target: Path, missing_ok: bool = False) -> None:
                    nonlocal cleanup_interrupted
                    if target != lock or missing_ok or cleanup_interrupted:
                        unlink(target, missing_ok=missing_ok)
                        return
                    cleanup_interrupted = True
                    # Prune removes the checked file. A second opener creates its replacement.
                    unlink(lock)
                    with (patch.object(fcntl, "flock", new=flock_after_unlink),
                          patch.object(detached_runs, "_read_record_if_present", new=read_under_current_lock)):
                        self.assertEqual(detached_runs.main(["deliver-deferred", str(path)]), 0)

                with self.prune_before_run_lock(path, lock), patch.object(Path, "unlink", new=interrupt_cleanup):
                    self.assertEqual(detached_runs.main(["deliver-deferred", str(path)]), 0)
                self.assertTrue(checked)
                self.assertEqual(self.run_files(path.stem), [])

    def test_delivery_removes_a_transport_lock_opened_after_prune(self) -> None:
        path = self.finished_run("late-transport")
        lock = path.with_name(f".{path.stem}.transport.lock")
        with self.prune_before_run_lock(path, lock), self.assertRaisesRegex(SystemExit, "is not a run record"):
            _ = deliver_in_fixture(path)
        self.assertEqual(self.run_files(path.stem), [])

    def test_delivery_removes_a_delivery_lock_opened_after_prune(self) -> None:
        path = self.finished_run("late-delivery")
        lock = path.with_name(f".{path.stem}.delivery.lock")
        with self.prune_before_run_lock(path, lock), self.assertRaisesRegex(SystemExit, "is not a run record"):
            _ = deliver_in_fixture(path)
        self.assertEqual(self.run_files(path.stem), [])

    def test_park_removes_claim_locks_opened_after_prune(self) -> None:
        path = self.finished_run("late-park")
        lock = path.with_name(f".{path.stem}.delivery.lock")
        with self.prune_before_run_lock(path, lock), detached_runs.guard_worker_park(self.session, (path.stem,)) as guarded:
            self.assertTrue(guarded)
        self.assertEqual(self.run_files(path.stem), [])

    def test_blocked_notice_removes_its_lock_when_prune_wins(self) -> None:
        path = self.finished_run("late-blocked-notice")
        lock = path.with_name(f".{path.stem}.blocked-notice.lock")
        send_notice = detached_runs._send_blocked_worker_notice  # pyright: ignore[reportPrivateUsage]
        relay = send.BlockedWorkerResult("fixture blocked", lambda _text, _key: self.fail("The notice was sent."))
        with self.prune_before_run_lock(path, lock), self.assertRaisesRegex(SystemExit, "is not a run record"):
            send_notice(path, relay)
        self.assertEqual(self.run_files(path.stem), [])

    def test_finish_removes_a_completion_lock_opened_after_prune(self) -> None:
        path = self.finished_run("late-completion", stop_pass_requested=True)
        lock = path.with_suffix(".completion.lock")
        with self.prune_before_run_lock(path, lock), self.assertRaisesRegex(SystemExit, "is not a run record"):
            _ = deliver_in_fixture(path)
        self.assertEqual(self.run_files(path.stem), [])

    def test_delivery_removes_a_record_lock_opened_after_prune(self) -> None:
        path = self.finished_run("late-record")
        lock = path.with_suffix(".record.lock")
        with self.prune_before_run_lock(path, lock), self.assertRaisesRegex(SystemExit, "is not a run record"):
            _ = deliver_in_fixture(path)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.run_files(path.stem), [])

    def test_delivery_removes_a_scope_stop_lock_opened_after_prune(self) -> None:
        path, _cgroups, _events = self.record_populated_slice()
        self.update_record(path, status="finished")
        lock = path.with_suffix(".scope-stop.lock")
        with (patch.object(process_stop, "slice_has_ended", return_value=True),
              self.prune_before_run_lock(path, lock), self.assertRaisesRegex(SystemExit, "is not a run record")):
            _ = deliver_in_fixture(path)
        self.assertEqual(self.run_files(path.stem), [])

    def test_prune_removes_the_record_before_its_retry_lock(self) -> None:
        path = self.finished_run("retry-during-prune", pid=DEAD_PID)
        lock = path.with_name(f".{path.stem}.retry.lock")
        lock.touch()
        unlink = Path.unlink
        removed = False

        def deliver_after_unlink(target: Path, missing_ok: bool = False) -> None:
            nonlocal removed
            unlink(target, missing_ok=missing_ok)
            if target == lock and not removed:
                removed = True
                self.assertEqual(detached_runs.main(["deliver-deferred", str(path)]), 0)

        with (patch.object(Path, "unlink", new=deliver_after_unlink),
              patch.object(detached_runs, "_continue_orphan_result")):
            self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
        self.assertTrue(removed)
        self.assertEqual(self.run_files(path.stem), [])

    def test_prune_cannot_replace_a_lock_after_the_cleaner_checks_its_inode(self) -> None:
        path = self.finished_run("prune-during-cleanup")
        lock = path.with_name(f".{path.stem}.retry.lock")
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
        lock = path.with_name(f".{path.stem}.delivery.lock")
        with process_stop.run_file_lock(path, lock, create=False) as held:
            self.assertTrue(held)
            identity = lock.stat()
            self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
            self.assertEqual(self.run_files(path.stem), [lock.name])
            self.assertTrue(os.path.samestat(identity, lock.stat()))
        self.assertEqual(self.run_files(path.stem), [])

    def test_run_lock_cleans_up_when_prune_removes_the_record_during_release(self) -> None:
        path = self.finished_run("prune-during-release")
        lock = path.with_name(f".{path.stem}.delivery.lock")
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
                "instance_id": "pass-1", "worker_id": self.worker_id, "status": status, "started_at": started_at}}}))

    def save_pass_stage(self, *run_ids: str) -> Path:
        """Save the pass stage and its assignment transcript, as the launcher does before input."""
        row = staff.local_snapshot().by_id(self.worker_id)
        assert row is not None
        backend = staff.CodexBackend(self.root / "codex-home")
        fixture_session(row.current_session, backend)
        row = staff.local_snapshot().by_id(self.worker_id)
        assert row is not None
        observed = staff.backend(row)
        assert isinstance(observed, staff.CodexBackend)
        path = worker_admission.transcript_source(row, observed)
        line = f"End your final reply with DONE {PASS_COMPLETION_ID}."
        results: list[str] = []
        for run_id in run_ids:
            saved = self.session / detached_runs.DETACHED_RUNS_DIR / f"{run_id}.json"
            results.append(detached_result_input(saved))
        entries = [{"type": "user", "message": {"role": "user", "content": text}} for text in (line, *results)]
        write_text_atomic(path, "".join(json.dumps(entry) + "\n" for entry in entries))
        progress_history.save_dispatch_delivery(self.session, "pass-1",
            pass_recorder.DispatchDelivery(line, PASS_COMPLETION_ID, str(self.session / "reply.md")))
        return path

    def save_pass_receipt(self, *run_ids: str) -> None:
        path = self.save_pass_stage(*run_ids)
        reply = f"All checks are complete.\nDONE {PASS_COMPLETION_ID}"
        append_transcript_message(path, "assistant", reply)
        write_text_atomic(self.session / "reply.md", reply + "\n")

    def save_result_receipt(self, path: Path, transcript: Path, prompt: str) -> None:
        row = staff.local_snapshot().by_id(self.worker_id)
        assert row is not None
        append_transcript_message(transcript, "user", prompt)
        stream = worker_panes.transcript_stream(row, transcript)
        _, cursor = list(worker_panes.transcript_record_cursors(worker_admission.transcript_records(transcript), stream))[-1]
        receipt = detached_runs.WorkerResultReceipt(
            path.stem, self.session, row.id, row.current_session, "w1:p1", "fixture",
            detached_runs.ResultWithoutPass.OUTSIDE, cursor, worker_panes.worker_input_digest(prompt),
            detached_runs.ParkedAssignmentAcceptance.UNRECORDED)
        self.update_record(path, worker_result_receipt=receipt.to_json())

    def run_files(self, run_id: str) -> list[str]:
        folder = self.session / detached_runs.DETACHED_RUNS_DIR
        return sorted(path.name for path in folder.iterdir() if path.name.lstrip(".").startswith(run_id + "."))

    @contextlib.contextmanager
    def completion_that_prunes(self, path: Path) -> Generator[list[str]]:
        completed: list[str] = []

        def complete(record: detached_runs.RunRecord, pane_wait: detached_runs.CompletionPaneWait) -> None:
            del pane_wait
            with worker_panes.worker_id_lock(self.worker_id), (path.parent / ".start.lock").open("a") as admission:
                fcntl.flock(admission, fcntl.LOCK_EX | fcntl.LOCK_NB)
            saved = cast(dict[str, object], json.loads(path.read_text()))
            self.assertTrue(saved["completion_pending"])
            _ = detached_runs.prune_finished(path.parent)
            completed.append(record["run_id"])

        with patch.object(detached_runs, "_complete_worker_dispatch", side_effect=complete):
            yield completed

    def test_reap_completes_cancelled_run_after_releasing_start_lock(self) -> None:
        self.set_pass("active", 0)
        _ = self.save_pass_stage()
        for status in ("finished", "running"):
            with self.subTest(status=status):
                path = self.finished_run(f"cancelled-{status}", pid=DEAD_PID, exit_code=143,
                                         status=status, completion_pending=status == "finished")
                expected = [] if status == "finished" else [f"cancelled-{status}"]
                with self.completion_that_prunes(path) as completed:
                    self.assertEqual(detached_runs.reap_orphans(str(self.session)), expected)
                    self.assertEqual(completed, [f"cancelled-{status}"])
                    saved = cast(dict[str, object], json.loads(path.read_text()))
                    self.assertEqual((saved["status"], saved["exit_code"], saved["completion_pending"]),
                                     ("finished", 143, False))
                    self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
                    self.assertEqual(completed, [f"cancelled-{status}"])

    def test_reap_clears_delivered_completion_without_a_staff_owner(self) -> None:
        delivery = "sent: private stopped result"
        path = self.finished_run("unowned-stop", staff_id="", pid=DEAD_PID, exit_code=143,
                                 stop_pass_requested=True, completion_pending=True, delivery=delivery)
        with isolated_staff_file(self.root / "unavailable-staff.json", {}):
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual((saved["exit_code"], saved["delivery"], saved["completion_pending"]), (143, delivery, False))

    def test_start_completes_cancelled_run_after_releasing_start_lock(self) -> None:
        self.set_pass("active", 0)
        settings = self.root / "config/detached_runs.conf"
        _ = write_config_fixture(settings, "live_run_limit=3\n")
        original = settings.read_text()
        for outcome, expected in (("start", 0), ("twin", 0), ("limit", 4), ("unusable config", 2)):
            with self.subTest(outcome=outcome):
                path = self.finished_run("cancelled", pid=DEAD_PID, exit_code=143, completion_pending=True)
                if outcome in ("twin", "limit"):
                    _ = self.seat_runs(3)
                if outcome == "unusable config":
                    _ = settings.write_text("# whole: 1..\nlive_run_limit=invalid\n")
                command = ["fixture", "1"] if outcome == "twin" else ["new-check"]
                with (self.completion_that_prunes(path) as completed,
                      self.supervisor_spawns() as spawn,
                      contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
                    try:
                        code = detached_runs.main(["start", "--session-dir", str(self.session), "--to", WORKER,
                                                   "--", *command])
                        self.assertEqual(code, expected)
                        self.assertEqual(completed, ["cancelled"])
                        saved = cast(dict[str, object], json.loads(path.read_text()))
                        self.assertFalse(saved["completion_pending"])
                        self.assertEqual(saved["exit_code"], 143)
                        self.assertEqual(spawn.call_count, int(outcome == "start"))
                    finally:
                        _ = settings.write_text(original)
                        for entry in path.parent.iterdir():
                            entry.unlink()

    def collect_completions(self, count: int) -> list[detached_runs.OrphanReapResult]:
        """Defer completion events through the public reap path."""
        collected: list[detached_runs.OrphanReapResult] = []
        with patch.object(detached_runs.OrphanReapResult, "complete", autospec=True, side_effect=collected.append):
            for _ in range(count):
                self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
        self.assertEqual(len(collected), count)
        return collected

    def test_collected_completions_skip_settled_and_pruned_records(self) -> None:
        for pruned in (True, False):
            with self.subTest(pruned=pruned):
                self.set_pass("active", 0)
                path = self.finished_run("cancelled", pid=DEAD_PID, exit_code=143, completion_pending=True)
                first, second = self.collect_completions(2)
                self.update_record(path, label="fresh record")
                with patch.object(detached_runs, "_complete_worker_dispatch") as complete:
                    second.complete()
                    if pruned:
                        self.set_pass("completed", 0)
                        self.save_pass_receipt("cancelled")
                        self.assertEqual(detached_runs.prune_finished(path.parent), ["cancelled"])
                    first.complete()
                    complete.assert_called_once()
                    self.assertEqual(complete.call_args.args[0]["label"], "fresh record")
                if pruned:
                    self.assertFalse(path.exists())
                    self.assertEqual(self.run_files("cancelled"), [])

    def test_collected_completions_do_not_recreate_a_missing_record(self) -> None:
        path = self.finished_run("cancelled", pid=DEAD_PID, exit_code=143, completion_pending=True)
        collected, = self.collect_completions(1)
        path.unlink()
        with (patch.object(detached_runs, "_complete_worker_dispatch") as complete,
              contextlib.redirect_stderr(io.StringIO())):
            collected.complete()
            complete.assert_not_called()
        self.assertFalse(path.exists())

    def test_collected_completions_skip_invalid_records_and_complete_later_records(self) -> None:
        read = worker_lifecycle.read_json_object
        invalid = b"{"
        for damage in ("missing", "unreadable", "mismatched ID", "locked read"):
            with self.subTest(damage=damage):
                path = self.finished_run("cancelled", pid=DEAD_PID, exit_code=143, completion_pending=True)
                later = self.finished_run("later", pid=DEAD_PID, completion_pending=True)
                collected, = self.collect_completions(1)
                if damage == "missing":
                    path.unlink()
                elif damage == "unreadable":
                    _ = path.write_bytes(invalid)
                elif damage == "mismatched ID":
                    self.update_record(path, run_id="other-run")

                def damage_during_locked_read(target: Path) -> dict[str, object]:
                    if damage == "locked read" and target == path:
                        with target.with_suffix(".completion.lock").open("r") as claim:
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        _ = target.write_bytes(invalid)
                    return read(target)

                saved = invalid if damage == "locked read" else path.read_bytes() if path.exists() else b""
                errors = io.StringIO()
                with (patch.object(detached_runs, "_complete_worker_dispatch",
                                   return_value=detached_runs.CompletionReplay.HANDLED) as complete,
                      patch.object(worker_lifecycle, "read_json_object", side_effect=damage_during_locked_read),
                      contextlib.redirect_stderr(errors)):
                    collected.complete()
                complete.assert_called_once()
                self.assertEqual(complete.call_args.args[0]["run_id"], later.stem)
                self.assertIn(str(path), errors.getvalue())
                self.assertFalse(worker_lifecycle.read_json_object(later)["completion_pending"])
                if damage == "missing":
                    self.assertFalse(path.exists())
                else:
                    self.assertEqual(path.read_bytes(), saved)
                    path.unlink()

    def test_reap_rejects_a_run_id_that_does_not_match_its_file(self) -> None:
        for status in ("running", "finished", "collected"):
            with self.subTest(status=status):
                path = self.finished_run("cancelled", pid=DEAD_PID, exit_code=143,
                                         status="running" if status == "running" else "finished",
                                         completion_pending=status != "running")
                collected = self.collect_completions(1) if status == "collected" else []
                self.update_record(path, run_id="other-run")
                saved = path.read_bytes()
                with (patch.object(detached_runs, "_complete_worker_dispatch") as complete,
                      patch.object(detached_runs, "deliver", return_value="fixture delivery") as deliver,
                      contextlib.redirect_stderr(io.StringIO())):
                    if collected:
                        collected[0].complete()
                    else:
                        self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
                    complete.assert_not_called()
                    deliver.assert_not_called()
                self.assertEqual(path.read_bytes(), saved)
                path.unlink()

    def test_reap_skips_a_completion_claim_that_another_holder_has(self) -> None:
        self.set_pass("active", 0)
        path = self.finished_run("cancelled", pid=DEAD_PID, exit_code=143, completion_pending=True)
        with path.with_suffix(".completion.lock").open("a") as claim:
            fcntl.flock(claim, fcntl.LOCK_EX)
            with patch.object(detached_runs, "_complete_worker_dispatch") as complete:
                self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
                complete.assert_not_called()
            saved = cast(detached_runs.RunRecord, json.loads(path.read_text()))
            self.assertTrue(saved.get("completion_pending"))
        with patch.object(detached_runs, "_complete_worker_dispatch") as complete:
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])
            complete.assert_called_once()
        saved = cast(detached_runs.RunRecord, json.loads(path.read_text()))
        self.assertFalse(saved.get("completion_pending"))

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

    def test_prune_keeps_only_the_finished_runs_that_a_reader_needs(self) -> None:
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        opened = time.time()
        self.set_pass("active", opened)
        _ = self.finished_run("before-pass", started_at=opened - 10)
        _ = self.finished_run("in-pass", started_at=opened + 1)
        _ = self.finished_run("pending", started_at=opened - 10, completion_pending=True)
        _ = self.finished_run("running", started_at=opened - 10, status="running")
        _ = self.finished_run("director-old", worker="director", staff_id="", started_at=opened)
        _ = self.finished_run("director-new", worker="director", staff_id="", started_at=opened + 5)
        _ = self.finished_run("owner-gone", worker="gone", staff_id="00000000-0000-4000-8000-000000000000")
        self.assertEqual(sorted(detached_runs.prune_finished(runs)), ["before-pass", "director-old", "owner-gone"])
        for removed in ("before-pass", "director-old", "owner-gone"):
            self.assertEqual(self.run_files(removed), [])
        for kept in ("in-pass", "pending", "running", "director-new"):
            self.assertEqual(self.run_files(kept), [f".{kept}.delivery.lock", f"{kept}.json", f"{kept}.log", f"{kept}.record.lock"])
        self.set_pass("completed", opened)
        self.assertEqual(detached_runs.prune_finished(runs), [])
        self.save_pass_receipt("in-pass")
        self.assertEqual(detached_runs.prune_finished(runs), ["in-pass"])
        self.assertEqual(detached_runs.prune_finished(self.session / "absent"), [])

        with self.subTest(held_record_lock=True):
            path = self.finished_run("locked")
            self.save_pass_receipt("locked")
            pending_stop = path.with_suffix(detached_runs.PENDING_STOP_SUFFIX)
            pending_stop.touch()
            lock_inode = path.with_suffix(".record.lock").stat().st_ino
            guard = LauncherHangGuard("pruning a locked record")
            checked, blocked = Event(), Event()
            flock = fcntl.flock

            def observe_flock(descriptor: int | IO[str], operation: int) -> None:
                fd = descriptor if isinstance(descriptor, int) else descriptor.fileno()
                if os.fstat(fd).st_ino == lock_inode:
                    try:
                        flock(descriptor, operation | fcntl.LOCK_NB)
                    except BlockingIOError:
                        blocked.set()
                        checked.set()
                    else:
                        return
                flock(descriptor, operation)

            def prune() -> list[str]:
                try:
                    return detached_runs.prune_finished(runs)
                finally:
                    checked.set()

            with ThreadPoolExecutor(max_workers=1) as executor:
                with detached_runs.record_lock(path), patch.object(fcntl, "flock", side_effect=observe_flock):
                    worker = executor.submit(prune)
                    guard.event(checked)
                    self.assertTrue(blocked.is_set())
                    self.assertTrue(path.is_file())
                    self.assertTrue(pending_stop.is_file())
                self.assertEqual(guard.result(worker), [path.stem])
            self.assertFalse(path.exists())
            self.assertFalse(pending_stop.exists())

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
            self.assertEqual(self.run_files(kept.stem), [f".{kept.stem}.delivery.lock", f"{kept.stem}.json",
                                                         f"{kept.stem}.log", f"{kept.stem}.record.lock"])
        # The record's last write stands in for an absent end time.
        stale = time.time() - keep - 60
        os.utime(unstamped, (stale, stale))
        self.assertEqual(detached_runs.prune_finished(runs), [unstamped.stem])

    def test_prune_without_staff_keeps_records_with_staff_owners(self) -> None:
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        worker = self.finished_run("worker")
        older = self.finished_run("director-old", worker="director", staff_id="", started_at=1.0)
        newest = self.finished_run("director-new", worker="director", staff_id="", started_at=2.0)

        with patch.dict(os.environ, {"STAFF_FILE": str(self.root / "absent-staff.json")}):
            self.assertEqual(detached_runs.prune_finished(runs), [older.stem])

        self.assertEqual(self.run_files(older.stem), [])
        self.assertTrue(worker.exists())
        self.assertTrue(newest.exists())

    def test_prune_waits_for_the_matching_stop_notice_acknowledgment(self) -> None:
        path = self.finished_run("stop-notice", staff_id="retired-worker", stop_notice_id="notice",
                                 stop_pass_requested=True, stop_reason="fixture stop")
        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        detached_runs.acknowledge_stop_notice(path, "different-notice")
        self.assertEqual(detached_runs.prune_finished(path.parent), [])

        detached_runs.acknowledge_stop_notice(path, "notice")
        saved = worker_lifecycle.read_json_object(path)
        self.assertNotIn("stop_notice_id", saved)
        self.assertIs(saved["stop_pass_requested"], True)
        self.assertEqual(saved["stop_reason"], "fixture stop")
        self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
        self.assertEqual(self.run_files(path.stem), [])

    def test_acknowledgment_retries_the_sync_when_the_notice_id_is_absent(self) -> None:
        path = self.finished_run("stop-notice", stop_notice_id="notice", stop_pass_requested=True,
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

    def test_prune_keeps_a_delivered_result_until_the_saved_stage_completes(self) -> None:
        opened = time.time()
        self.set_pass("completed", opened)
        path = self.finished_run("later-result", started_at=opened + 1,
                                 delivery=f"sent: worker {WORKER} at w1:p1")
        self.save_pass_receipt()
        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        self.assertTrue(path.exists())
        self.save_pass_receipt("later-result")
        self.assertEqual(detached_runs.prune_finished(path.parent), ["later-result"])

    def assert_kept_until_result_reply(self, path: Path, transcript: Path) -> None:
        append_transcript_message(transcript, "user", f"Detached run: {path.stem}-other\nResult: PASS (exit 0)")
        append_transcript_message(transcript, "assistant", "I read the other result.")
        self.save_result_receipt(path, transcript, script_prompt(detached_result_input(path)))
        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        self.assertTrue(path.is_file())
        self.assertTrue(path.with_suffix(".log").is_file())
        append_transcript_message(transcript, "assistant", "I read the result.")
        self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
        self.assertEqual(self.run_files(path.stem), [])

    def test_prune_keeps_an_unread_result_from_before_the_current_pass(self) -> None:
        opened = time.time()
        self.set_pass("active", opened)
        transcript = self.save_pass_stage()
        path = self.finished_run("older-result", started_at=opened - 1, delivery=f"sent: worker {WORKER} at w1:p1")
        self.assert_kept_until_result_reply(path, transcript)

    def test_prune_keeps_an_unread_worker_result_without_a_pass(self) -> None:
        row = staff.local_snapshot().by_id(self.worker_id)
        assert row is not None
        backend = staff.backend(row)
        assert isinstance(backend, staff.CodexBackend)
        path = self.finished_run("outside-pass", delivery="already delivered: outside-pass", pane_dispatch_id="")
        self.assert_kept_until_result_reply(path, worker_admission.transcript_source(row, backend))

    def test_prune_rejects_a_change_inside_the_saved_window(self) -> None:
        transcript = self.save_pass_stage()
        append_transcript_message(transcript, "user", "a" * 6000 + "original" + "b" * 1000)
        path = self.finished_run("changed-middle", started_at=0, delivery=f"sent: worker {WORKER} at w1:p1")
        self.save_result_receipt(path, transcript, script_prompt(detached_result_input(path)))
        original = transcript.read_bytes()
        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        with transcript.open("r+b") as stream:
            _ = stream.seek(original.index(b"original"))
            _ = stream.write(b"modified")
            _ = stream.seek(0, os.SEEK_END)
            _ = stream.write(b'{"type":"assistant","message":{"role":"assistant","content":"Other reply."}}\n')
        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        self.assertTrue(path.is_file())

    def test_prune_checks_the_prefix_after_a_transcript_regrows_on_the_same_inode(self) -> None:
        transcript = self.save_pass_stage()
        path = self.finished_run("regrown", started_at=0, delivery=f"sent: worker {WORKER} at w1:p1")
        self.save_result_receipt(path, transcript, script_prompt(detached_result_input(path)))
        original = transcript.read_bytes()
        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        _ = transcript.write_bytes(original.replace(b"End your final reply", b"End this final reply", 1))
        append_transcript_message(transcript, "assistant", "This reply belongs to another prompt.")
        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        _ = transcript.write_bytes(original)
        append_transcript_message(transcript, "assistant", "I read the result.")
        self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])

    def test_prune_keeps_a_pane_result_when_the_transcript_prefix_changes(self) -> None:
        transcript = self.save_pass_stage()
        path = self.finished_run("pane-result", started_at=0, delivery=f"sent: worker {WORKER} at w1:p1")
        self.save_result_receipt(path, transcript, script_prompt(detached_result_input(path)))
        append_transcript_message(transcript, "assistant", "I read the result.")
        original = transcript.read_text()
        write_text_atomic(transcript, original.replace("End your final reply", "Write your final reply", 1))
        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        self.assertTrue(path.is_file())
        self.assertTrue(path.with_suffix(".log").is_file())
        write_text_atomic(transcript, original)
        with patch.object(transcripts, "open_transcript", side_effect=OSError("Fixture transcript is unreadable.")):
            self.assertEqual(detached_runs.prune_finished(path.parent), [])
        self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])

    def test_prune_keeps_a_pane_result_after_only_a_claude_sidechain_reply(self) -> None:
        row = staff.local_snapshot().by_id(self.worker_id)
        assert row is not None
        backend = staff.ClaudeBackend()
        fixture_session(row.current_session, backend)
        transcript = worker_admission.transcript_source(row, backend)
        path = self.finished_run("sidechain-result", delivery=f"sent: worker {WORKER} at w1:p1")
        self.save_result_receipt(path, transcript, script_prompt(detached_result_input(path)))

        append_transcript_message(transcript, "assistant", "This is a helper reply.", sidechain=True)
        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        self.assertTrue(path.is_file())
        self.assertTrue(path.with_suffix(".log").is_file())

        append_transcript_message(transcript, "assistant", "I read the result.")
        self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
        self.assertEqual(self.run_files(path.stem), [])

    def test_prune_uses_the_old_rule_for_a_receipt_without_a_pane_cursor(self) -> None:
        for name, receipt in (("null-receipt", None), ("missing-cursor", {}), ("null-cursor", {"cursor": None})):
            _ = self.finished_run(name, worker=self.unit.name, staff_id=self.unit.id, started_at=1,
                                  worker_result_receipt=receipt)
        newest = self.finished_run("newest", worker=self.unit.name, staff_id=self.unit.id, started_at=2)

        with patch.object(transcripts, "open_transcript", wraps=transcripts.open_transcript) as open_transcript:
            self.assertEqual(detached_runs.prune_finished(newest.parent),
                             ["missing-cursor", "null-cursor", "null-receipt"])
        open_transcript.assert_not_called()
        self.assertTrue(newest.is_file())
        self.assertTrue(newest.with_suffix(".log").is_file())

    def test_prune_uses_the_old_rule_for_a_relay_without_a_cursor(self) -> None:
        worker_transcript = self.save_pass_stage()
        delivery = detached_runs.INTERRUPTED_PASS_DELIVERY + f"sent: codex:{self.unit.current_session} at w1:p2"
        path = self.finished_run("relayed-result", started_at=0, exit_code=143, stop_reason="Private stop.",
                                 delivery=delivery)
        other = self.finished_run("relayed-copy", started_at=0, delivery=delivery)
        append_transcript_message(worker_transcript, "user", script_prompt(detached_result_input(other)))
        append_transcript_message(worker_transcript, "assistant", "I read the copy.")
        with patch.object(transcripts, "open_transcript", wraps=transcripts.open_transcript) as open_transcript:
            self.assertEqual(detached_runs.prune_finished(path.parent), [other.stem, path.stem])
        open_transcript.assert_not_called()

    def test_prune_uses_the_old_rule_for_a_pasted_result_without_a_receipt(self) -> None:
        self.set_pass("active", 10)
        transcript = self.save_pass_stage()
        path = self.finished_run("pasted-result", started_at=0, delivery="already delivered: pasted-result")
        other = self.finished_run("missing-result", started_at=0, delivery="already delivered: missing-result")
        active = self.finished_run("active-result", started_at=11, delivery="already delivered: active-result")
        for result in (path, active):
            append_transcript_message(transcript, "user", script_prompt(detached_result_input(result)))
            append_transcript_message(transcript, "assistant", "I read the paste.")
        with patch.object(transcripts, "open_transcript", wraps=transcripts.open_transcript) as open_transcript:
            self.assertEqual(detached_runs.prune_finished(path.parent), [other.stem, path.stem])
        open_transcript.assert_not_called()
        self.assertTrue(active.is_file())

    def test_prune_ignores_log_changes_after_a_relay(self) -> None:
        backend = staff.ClaudeBackend()
        fixture_session(self.unit.current_session, backend)
        transcript = worker_admission.transcript_source(self.unit, backend)
        path = self.finished_run("relayed-log", worker=self.unit.name, staff_id=self.unit.id, started_at=1,
                                 delivery=f"sent: postmaster; verbatim; session:{self.unit.current_session}")
        _ = self.finished_run("newer-director-run", worker=self.unit.name, staff_id=self.unit.id, started_at=2)
        append_transcript_message(transcript, "user", script_prompt(detached_result_input(path)))
        append_transcript_message(transcript, "assistant", "I read the result.")
        _ = path.with_suffix(".log").write_text("output\nDelivery diagnostic.\n", encoding="utf-8")
        self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])

    def test_prune_reads_the_former_worker_session_in_the_receipt(self) -> None:
        transcript = self.save_pass_stage()
        path = self.finished_run("former-session", started_at=0, delivery=f"sent: worker {WORKER} at w1:p1")
        result = detached_result_input(path)
        prompt = script_prompt(result + f"\nEnd your final reply with this line alone: DONE {PASS_COMPLETION_ID}")
        append_transcript_message(transcript, "user", prompt)
        append_transcript_message(transcript, "assistant", "I read the earlier input.")
        self.save_result_receipt(path, transcript, prompt)
        moved = self.record_worker(WORKER, THREAD_TWO)
        backend = staff.backend(moved)
        assert isinstance(backend, staff.CodexBackend)
        current = worker_admission.transcript_source(moved, backend)
        append_transcript_message(current, "user", prompt)
        append_transcript_message(current, "assistant", "I read the copy.")
        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        append_transcript_message(transcript, "assistant", f"I read the result.\nDONE {PASS_COMPLETION_ID}")
        self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])

    def test_prune_skips_invalid_and_nested_transcript_lines(self) -> None:
        transcript = self.save_pass_stage()
        path = self.finished_run("damaged-transcript", started_at=0, delivery="already delivered: damaged-transcript")
        self.save_result_receipt(path, transcript, script_prompt(detached_result_input(path)))
        depth = 20_000
        bad_lines = (b"[" * depth + b"]" * depth + b"\n", b'{"unfinished":\n', b'{"text":"\xff"}\n')
        _ = transcript.write_bytes(transcript.read_bytes() + b"".join(bad_lines))
        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        with transcript.open("ab") as stream:
            reply = {"type": "assistant", "message": {"role": "assistant", "content": "I read the result."}}
            _ = stream.write((json.dumps(reply) + "\n").encode())
        self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])

    def test_an_accepted_result_retries_completion_beside_the_next_delivery(self) -> None:
        first = self.finished_run("first", delivery=f"sent: worker {WORKER} at w1:p1", completion_pending=True)
        self.assert_folder_retry_order(first, ["first", "later", "first"])

    def test_an_undelivered_result_retries_before_the_next_delivery(self) -> None:
        first = self.finished_run("older")
        self.assert_folder_retry_order(first, ["older", "older", "later"])

    def test_acceptance_during_delivery_releases_the_worker_before_the_completion_retry(self) -> None:
        first = self.finished_run("older")
        self.assert_folder_retry_order(first, ["older", "later", "older"], accept_on_first_attempt=True)

    def test_acceptance_releases_the_worker_while_the_child_still_runs(self) -> None:
        first = self.finished_run("older")
        second = self.finished_run("later", finished_at="2099-01-01T00:00:00+00:00")
        queue = self.root / "state" / detached_runs.FINISH_QUEUE_NAME
        queue.mkdir(parents=True, exist_ok=True)
        for path in (first, second):
            (queue / path.with_suffix(".delivery-job").name).symlink_to(path)
        starts: list[Path] = []
        passes = 0

        def first_status() -> int | None:
            nonlocal passes
            passes += 1
            if second not in starts:
                self.assertLess(passes, 3, "The first child still holds the worker slot")
                return None
            (queue / first.with_suffix(".delivery-job").name).unlink()
            return 0

        def launch(path: Path) -> SimpleNamespace:
            starts.append(path)
            if path == first:
                self.update_record(first, delivery=f"sent: worker {WORKER} at w1:p1", completion_pending=True)
                return SimpleNamespace(poll=first_status)
            (queue / second.with_suffix(".delivery-job").name).unlink()
            return SimpleNamespace(poll=lambda: 0)

        with ((first.parent / detached_runs.FOLDER_FINISH_LOCK).open("a") as lock,
              patch.object(detached_runs, "_wait_for_results", return_value=None),
              patch.object(detached_runs, "_launch_finished_delivery", side_effect=launch)):
            self.assertEqual(detached_runs.main(["finish-folder", str(first.parent), str(lock.fileno())]), 0)
        self.assertEqual(starts, [first, second])

    def test_the_finisher_reads_the_finished_version_only_once(self) -> None:
        path = self.record(["fixture"])
        self.update_record(path, pid=0)
        queue = self.root / "state" / detached_runs.FINISH_QUEUE_NAME
        queue.mkdir(parents=True, exist_ok=True)
        (queue / path.name).symlink_to(path)
        path.with_suffix(".exit").touch()
        job = queue / path.with_suffix(".delivery-job").name

        def finish(target: Path) -> int:
            self.update_record(target, status="finished", finished_at=OLD_END, exit_code=0)
            target.with_suffix(".exit").unlink()
            (queue / target.name).unlink()
            job.symlink_to(target)
            return 0

        running = True

        def status() -> int | None:
            nonlocal running
            if running:
                running = False
                return None
            job.unlink()
            return 0

        with ((path.parent / detached_runs.FOLDER_FINISH_LOCK).open("a") as lock,
              patch.object(detached_runs, "_finish_queued", side_effect=finish),
              patch.object(detached_runs, "_wait_for_results", return_value=None),
              patch.object(detached_runs, "_launch_finished_delivery", return_value=SimpleNamespace(poll=status)),
              patch.object(detached_runs, "read_detached_record_if_present",
                           wraps=detached_run_record.read_detached_record_if_present) as read):
            self.assertEqual(detached_runs.main(["finish-folder", str(path.parent), str(lock.fileno())]), 0)
        self.assertEqual(read.call_args_list, [call(path), call(path)])

    def assert_folder_retry_order(self, first: Path, expected: list[str], *, accept_on_first_attempt: bool = False) -> None:
        second = self.finished_run("later", finished_at="2099-01-01T00:00:00+00:00")
        queue = self.root / "state" / detached_runs.FINISH_QUEUE_NAME
        queue.mkdir(parents=True, exist_ok=True)
        for path in (first, second):
            (queue / path.with_suffix(".delivery-job").name).symlink_to(path)
        attempts: list[str] = []
        now = 0.0

        def launch(path: Path) -> SimpleNamespace:
            attempts.append(path.stem)
            if attempts == [first.stem]:
                if accept_on_first_attempt:
                    self.update_record(first, delivery=f"sent: worker {WORKER} at w1:p1", completion_pending=True)
                return SimpleNamespace(poll=lambda: detached_runs.FINISH_RETRY)
            (queue / path.with_suffix(".delivery-job").name).unlink()
            return SimpleNamespace(poll=lambda: 0)

        def advance_to_retry(changes: object, children: object, delay: float) -> None:
            nonlocal now
            del changes
            if not children:
                now += delay

        with ((first.parent / detached_runs.FOLDER_FINISH_LOCK).open("a") as lock,
              patch.object(time, "monotonic", side_effect=lambda: now),
              patch.object(detached_runs, "_wait_for_results", side_effect=advance_to_retry),
              patch.object(detached_runs, "_launch_finished_delivery", side_effect=launch)):
            self.assertEqual(detached_runs.main(["finish-folder", str(first.parent), str(lock.fileno())]), 0)
        self.assertEqual(attempts, expected)

    def test_start_cleanup_skips_a_locked_folder_and_reads_only_new_transcript_bytes(self) -> None:
        transcript = self.save_pass_stage()
        append_transcript_message(transcript, "user", "x" * 1_000_000)
        path = self.finished_run("pending", delivery=f"sent: worker {WORKER} at w1:p1")
        self.save_result_receipt(path, transcript, script_prompt(detached_result_input(path)))
        cleanup = detached_runs.OrphanReapResult()
        with (path.parent / ".start-cleanup.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with patch.object(transcripts, "open_transcript", wraps=transcripts.open_transcript) as opened:
                finish_fixture_start_cleanup(path.parent, cleanup, path, self.session)
                opened.assert_not_called()
        finish_fixture_start_cleanup(path.parent, cleanup, path, self.session)
        self.assertTrue(path.exists())
        with transcript.open("ab") as stream:
            _ = stream.write(b"{}\n")
        bytes_read = 0

        def counted(read: Callable[[int], bytes], size: int = -1) -> bytes:
            nonlocal bytes_read
            data = read(size)
            bytes_read += len(data)
            return data

        with transcript.open("rb") as reader:
            read, readline = reader.read, reader.readline
            with (patch.object(transcripts, "open_transcript", return_value=contextlib.nullcontext(reader)),
                  patch.object(reader, "read", side_effect=partial(counted, read)),
                  patch.object(reader, "readline", side_effect=partial(counted, readline))):
                finish_fixture_start_cleanup(path.parent, cleanup, path, self.session)
        self.assertGreaterEqual(bytes_read, 3)
        self.assertLessEqual(bytes_read, 4096 + 3)
        reply = b'{"type":"assistant","message":{"role":"assistant","content":"Read."}}'
        with transcript.open("ab") as stream:
            _ = stream.write(reply)
        finish_fixture_start_cleanup(path.parent, cleanup, path, self.session)
        self.assertTrue(path.exists())
        with transcript.open("ab") as stream:
            _ = stream.write(b"\n")
        with patch.object(detached_runs, "_decode_prune_transcript_line", wraps=json.loads) as decode:
            finish_fixture_start_cleanup(path.parent, cleanup, path, self.session)
        decode.assert_called_once_with(reply + b"\n")
        self.assertFalse(path.exists())

    def test_prune_reads_one_transcript_for_two_pane_receipts(self) -> None:
        transcript = self.save_pass_stage()
        older = self.finished_run("older", delivery=f"sent: worker {WORKER} at w1:p1")
        newer = self.finished_run("newer", delivery=f"sent: worker {WORKER} at w1:p1")
        self.save_result_receipt(older, transcript, script_prompt(detached_result_input(older)))
        append_transcript_message(transcript, "assistant", "I read the older result.")
        self.save_result_receipt(newer, transcript, script_prompt(detached_result_input(newer)))
        with patch.object(transcripts, "open_transcript", wraps=transcripts.open_transcript) as open_transcript:
            self.assertEqual(detached_runs.prune_finished(older.parent), [older.stem])
        open_transcript.assert_called_once_with(transcript)
        self.assertTrue(newer.is_file())
        append_transcript_message(transcript, "assistant", "I read the newer result.")
        self.assertEqual(detached_runs.prune_finished(newer.parent), [newer.stem])

    def test_prune_keeps_a_result_delivered_after_the_completed_pass_reply(self) -> None:
        opened = time.time()
        self.set_pass("completed", opened)
        self.save_pass_receipt()
        progress_history.save_hook_completion(self.session, "pass-1", progress_history.HookCompletion(
            "completed", str(self.session / "reply.md"), pane_closed=True, finished=True))
        row = staff.local_snapshot().by_id(self.worker_id)
        assert row is not None
        backend = staff.backend(row)
        assert isinstance(backend, staff.CodexBackend)
        path = self.finished_run("late-result", started_at=opened + 1, delivery=f"sent: worker {WORKER} at w1:p1")
        self.assert_kept_until_result_reply(path, worker_admission.transcript_source(row, backend))

    def test_prune_keeps_a_pending_push_without_a_completion_event(self) -> None:
        path = self.finished_run("pending-push", staff_id="retired-worker", completion_pending=False,
                                 delivery=detached_runs.FAILED_RESULT_PUSH + "refused: fixture error")
        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        self.assertTrue(path.exists())
        self.assertTrue(path.with_suffix(".log").exists())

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

    def test_a_gone_supervisor_holds_no_place_at_the_limit(self) -> None:
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "live_run_limit=3\n")
        self.set_pass("active", 0.0)  # The open pass keeps the ended run for its reader.
        paths = self.seat_runs(3)
        self.update_record(paths[0], pid=DEAD_PID)
        popen, _ = self.start(["new-check"])
        popen.assert_called_once()
        self.assertEqual(json.loads(paths[0].read_text())["status"], "finished")

    def test_a_live_twin_still_wins_at_the_live_run_limit(self) -> None:
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "live_run_limit=3\n")
        paths = self.seat_runs(3)
        for state in ("supervised", "orphan with a live command"):
            with self.subTest(state=state):
                if state == "orphan with a live command":
                    owner = os.getpid()
                    started = process_start.process_start(owner)
                    assert isinstance(started, process_start.Started)
                    self.update_record(paths[1], pid=DEAD_PID, command_pid=owner, command_started=started.start)
                popen, output = self.start(["fixture", "1"])
                popen.assert_not_called()
                self.assertIn("run live-1 is already running", output)
                self.assertEqual(set(paths[0].parent.glob("*.json")), set(paths))

    def test_start_reads_the_live_run_limit_from_config(self) -> None:
        paths = self.seat_runs(1)
        config = self.root / "config/detached_runs.conf"
        _ = write_config_fixture(config, "live_run_limit=1\n")
        with patch.object(subprocess, "Popen") as popen, contextlib.redirect_stderr(io.StringIO()) as err:
            code = detached_runs.main(["start", "--session-dir", str(self.session), "--to", WORKER,
                                   "--", "new-check"])
        self.assertEqual(code, 4)
        popen.assert_not_called()
        self.assertIn("live-run limit 1", err.getvalue())
        _ = write_config_fixture(config, "live_run_limit=2\n")
        accepted, _ = self.start(["new-check"])
        accepted.assert_called_once()
        self.assertEqual(len(list(paths[0].parent.glob("*.json"))), 2)

    def test_another_seat_does_not_use_this_seats_live_run_places(self) -> None:
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "live_run_limit=3\n")
        paths = self.seat_runs(3)
        reviewer = self.record_worker("unit-review", fixture_runtime_id("another-seat-review"))
        popen, _ = self.start(["new-check"], to=reviewer.name)
        popen.assert_called_once()
        self.assertEqual(len(list(paths[0].parent.glob("*.json"))), 4)

    def test_parallel_starts_cannot_exceed_one_configured_place(self) -> None:
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "live_run_limit=1\n")
        runs = self.session / detached_runs.DETACHED_RUNS_DIR
        runs.mkdir()
        context = multiprocessing.get_context("fork")
        ready = context.Barrier(5)
        guard = LauncherHangGuard("parallel detached starts")

        def start(index: int, announcement: int) -> int:
            _ = os.write(announcement, b"ready\n")
            os.close(announcement)
            _ = ready.wait(timeout=guard.remaining())
            with (patch.object(worker_panes, "worker_run", worker_run),
                  patch.object(detached_run_process, "supervisor_match", return_value=True),
                  patch.object(treekey, "tree_key", return_value="fixture-tree"),
                  patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=4321))):
                return detached_runs.main(["start", "--session-dir", str(self.session),
                                           "--to", WORKER, "--", "check", str(index)])

        with ForkChildren() as children, (runs / ".start.lock").open("a") as admission:
            fcntl.flock(admission, fcntl.LOCK_EX)
            processes: list[ForkChild] = []
            announcements: list[int] = []
            for index in range(4):
                reader, writer = children.pipe()
                processes.append(children.start(
                    lambda index=index, writer=writer: start(index, writer),
                    close_fds=(admission.fileno(),), pass_fds=(writer,)))
                announcements.append(reader)
            for announcement in announcements:
                self.assertTrue(select.select([announcement], [], [], guard.remaining())[0])
                self.assertEqual(os.read(announcement, 6).decode(), "ready\n")
            _ = ready.wait(timeout=guard.remaining())
            fcntl.flock(admission, fcntl.LOCK_UN)
            results = [child.result(timeout=guard.remaining()) for child in processes]
        self.assertCountEqual([result.returncode for result in results], [0, 4, 4, 4],
                              [(result.stdout, result.stderr) for result in results])
        self.assertEqual(len(list(runs.glob("*.json"))), 1)

    def test_start_and_reap_preserve_an_unpublished_record_under_the_start_lock(self) -> None:
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "live_run_limit=1\n")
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
      patch.object(detached_runs, 'deliver', return_value='fixture'),
      patch.object(detached_runs.treekey, 'tree_key', return_value='key-1'),
      patch.object(detached_runs.subprocess, 'Popen', return_value=SimpleNamespace(pid=4321))):
    args = [sys.argv[1], '--session-dir', sys.argv[2]]
    if sys.argv[1] == 'start':
        args += ['--to', sys.argv[3], '--', 'new-check']
    code = detached_runs.main(args)
sys.exit(code)
"""
        for verb, expected in (("start", 4), ("reap", 0)):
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
                self.assertEqual(child.returncode, expected, output + errors)
                self.assertEqual(json.loads(path.read_text())["status"], "running")
                self.assertEqual(list(path.parent.glob("*.json")), [path])

    def test_a_supervisor_holds_a_place_when_start_exits_before_its_pid_write(self) -> None:
        _ = write_config_fixture(self.root / "config/detached_runs.conf", "live_run_limit=1\n")
        queue = self.finisher_queue()
        script = f"""
import os
import sys
from pathlib import Path
from unittest.mock import patch
from scripts.agents import detached_runs
from scripts.agents.test_detached_runs import observe_fixture_finishers
write_record = detached_runs._write_record
def publish(path, record):
    if record['pid']:
        os._exit(99)
    write_record(path, record)
with (observe_fixture_finishers(Path({str(queue)!r})),
      patch.object(detached_runs, '_write_record', publish),
      patch.object(detached_runs.treekey, 'tree_key', return_value='key-1')):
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
                    with patch.object(subprocess, "Popen") as popen, \
                            contextlib.redirect_stderr(io.StringIO()) as errors:
                        code = detached_runs.main(["start", "--session-dir", str(self.session), "--to", WORKER,
                                               "--", "another-check"])
                    self.assertEqual(code, 4, errors.getvalue())
                    popen.assert_not_called()
                    self.assertEqual(list(paths[0].parent.glob("*.json")), paths)
                    connection.sendall(b"x")
                    self.assertTrue(select.select([supervisor], [], [], guard.remaining())[0])
                finally:
                    os.close(supervisor)

    # hana_catalyst-inspectors started one lint run three times after an interrupt (2026-10-21).
    def test_a_second_identical_start_names_the_live_run_and_starts_nothing(self) -> None:
        command = ["bash", "verify.sh", "lint", "hana"]
        _ = self.live_run(command)
        popen, output = self.start(command)
        popen.assert_not_called()
        self.assertIn(f"run r1 is already running for {WORKER}", output)
        self.assertIn("next message", output)
        self.assertEqual(len(list((self.session / detached_runs.DETACHED_RUNS_DIR).glob("*.json"))), 1)

    def test_a_start_after_the_files_changed_or_with_no_tree_key_starts_a_new_run(self) -> None:
        command = ["bash", "verify.sh", "lint", "hana"]
        _ = self.live_run(command)
        for key in ("key-2", None):
            with patch.object(treekey, "tree_key", return_value=key):
                popen, _ = self.start(command)
            popen.assert_called_once()
        records = [cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
                   for path in (self.session / detached_runs.DETACHED_RUNS_DIR).glob("*.json")]
        # The key-2 run has no live supervisor, so the last start reaps it and deletes it: its worker has no open pass.
        self.assertEqual(sorted(str(record.get("tree_key")) for record in records), ["", "key-1"])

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
        with patch.object(treekey, "tree_key", return_value="key-after-folder-move"):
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
        _ = self.save_pass_stage()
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
        complete.assert_called_once_with(self.worker_id, "", detached_runs.CompletionPaneWait.READY_NOW)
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

    def test_a_dead_run_that_a_newer_run_of_its_command_answers_delivers_nothing(self) -> None:
        command = ["bash", "verify.sh", "lint", "hana"]
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                session_staff.inbox_path(self.worker_id).unlink(missing_ok=True)
                older = self.record(command)
                self.update_record(older, pid=DEAD_PID, started_at=time.time() - 600)
                newer = older.with_name("r2.json")
                _ = newer.write_text(older.read_text(encoding="utf-8"), encoding="utf-8")
                self.update_record(newer, run_id="r2", started_at=time.time(), pid=DEAD_PID)
                if stopped:
                    self.update_record(older, stop_pass_requested=True, stop_reason="Private stop.", pane_dispatch_id="")
                saved_newer = newer.read_bytes()
                detached_runs.reap_orphan(older)
                self.assertEqual(newer.read_bytes(), saved_newer)
                older_record = cast(detached_runs.RunRecord, json.loads(older.read_text(encoding="utf-8")))
                self.assertIn("a newer run of the same command answers", older_record.get("delivery", ""))
                self.assertEqual(detached_runs.reap_orphans(str(self.session), WORKER), ["r2"])
                messages = cast(list[str], self.pending()["messages"])
                self.assertEqual(len(messages), 1, "only the newest dead run reports")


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
                  patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}), contextlib.ExitStack() as descriptors):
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
                    self.assertEqual(reaped.pending_completions, [path])
                    saved = worker_lifecycle.read_json_object(path)
                    self.assertEqual(saved["status"], "finished")
                    self.assertEqual(saved["exit_code"], 0)
                    self.assertNotIn("slice_cleanup_pending", saved)
                    self.assertIs(saved["completion_pending"], True)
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
                    self.update_record(path, stop_reason="fixture stop", stop_pass_requested=True)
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

                def send(_descriptor: int, number: int) -> None:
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
                        self.assertIs(saved["stop_pass_requested"], True)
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
                      patch.object(signal, "pidfd_send_signal", side_effect=send) as send_term,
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
                        self.assertNotIn("stop_pass_requested", worker_lifecycle.read_json_object(path))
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
                                self.assertNotIn("stop_pass_requested", saved)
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
                        self.assertEqual(waiter_fixture.finish(path, 0), detached_runs.FINISH_RETRY)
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
                            status = waiter_fixture.run_and_finish(path, retry=False)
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
                            self.assertEqual(detached_runs.main(["deliver", str(path)]), 1)
                            self.assertEqual(self.sent, [])
                            send_term.assert_not_called()
                            _ = events.write_text("populated 1\n")
                            self.assertEqual(detached_runs.main(["stop", "--reason", "fixture stop", str(path)]), 0)
                            self.assertTrue(process_stop.slice_has_ended(published))
                            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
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
                        self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
                        self.assertIn("Result: STOPPED (exit 143)", self.sent.pop())
                        self.assertTrue(worker_lifecycle.read_json_object(path)["finished_at"])
                    else:
                        self.assertEqual(detached_runs.main(args), 1)
                        detail = "cgroup.kill failed" if outcome == "EPERM" else "populated after KILL"
                        self.assertIn(detail, stderr.getvalue())
                        saved = worker_lifecycle.read_json_object(path)
                        self.assertEqual(saved["stop_reason"], "fixture stop")
                        self.assertIs(saved["stop_pass_requested"], True)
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
                        self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
                    else:
                        _ = events.write_text("populated 0\n")
                        if end == "lost client":
                            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [path.stem])
                        else:
                            with patch.object(waiter_fixture, "run_command", return_value=0 if end == "pass" else 1):
                                self.assertEqual(waiter_fixture.run_and_finish(path), 0)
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
                record.update(pid=DEAD_PID, shell_waiter=True, machine_finisher=True, completion_after_slice_cleanup=True)
                _ = path.write_text(json.dumps(record), encoding="utf-8")
                queued = self.record(["queued command"], run_id="queued")
                self.update_record(queued, pid=DEAD_PID, shell_waiter=True, machine_finisher=True)
                write_text_atomic(queued.with_suffix(".exit"), "23\n")
                queue = self.root / "state" / detached_runs.FINISH_QUEUE_NAME
                queue.mkdir(exist_ok=True, parents=True)
                (queue / queued.name).symlink_to(queued)
                self.addCleanup((queue / queued.name).unlink, missing_ok=True)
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
                      patch.object(subprocess, "Popen") as wake,
                      contextlib.redirect_stderr(io.StringIO())):
                    reaped = detached_runs.reap_orphans(str(self.session))
                wake.assert_called_once()
                self.assertEqual(worker_lifecycle.read_json_object(queued)["status"], "running")
                self.assertEqual(queued.with_suffix(".exit").read_text(), "23\n")
                (queue / queued.name).unlink()
                complete.assert_called_once()
                pending = cast(detached_runs.OrphanReapResult, complete.call_args.args[0]).pending_completions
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
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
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
              patch.object(detached_runs, "_stop_caller_is_owner", return_value=True),
              patch.object(os, "killpg") as send,
              patch.object(detached_runs, "_group_is_live", return_value=False),
              patch.object(detached_runs, "_replay_completion", return_value=detached_runs.CompletionReplay.HANDLED)):
            self.assertFalse(detached_runs.stop_command(path, reason))
            send.assert_not_called()
            self.assertNotIn("stop_reason", worker_lifecycle.read_json_object(path))

            starts[leader] = process_start.Started("original")
            self.assertTrue(detached_runs.stop_command(path, reason))
            send.assert_called_once_with(leader, signal.SIGTERM)
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual(saved.get("stop_reason"), reason)
            self.assertIs(saved.get("stop_pass_requested"), True)
            self.assertIs(saved.get("self_stop"), True)
            self.assertNotIn("scope_error", saved)
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [])

            starts[leader] = process_start.Gone()
            supervisor.return_value = False
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), [path.stem])
            self.assertEqual(worker_lifecycle.read_json_object(path).get("status"), "finished")

    def test_explicit_group_stop_finishes_with_its_saved_status_and_reason(self) -> None:
        path = self.record(["fixture command"])
        self.update_record(path, command_pid=DEAD_PID, command_group=DEAD_PID, command_started="original")
        reason = "stop this private command"
        with (self.darwin_without_pidfds(),
              patch.object(process_start, "process_start", return_value=process_start.Started("original")),
              patch.object(os, "killpg") as send_group):
            self.assertTrue(detached_runs.stop_command(path, reason, stop_pass=False))
        send_group.assert_called_once_with(DEAD_PID, signal.SIGTERM)
        with (patch.object(detached_runs, "_group_is_live", return_value=False),
              patch.object(detached_runs, "deliver_in_fresh_process", new=deliver_in_fixture)):
            self.assertEqual(waiter_fixture.finish(path, 143), 0)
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
            self.assertEqual(waiter_fixture.finish(path, 125, first=True), detached_runs.FINISH_RETRY)
        self.assertEqual(sidecar.read_text(), "125\n")
        self.assertIs(worker_lifecycle.read_json_object(path)["scope_attempted"], True)
        self.assertEqual(waiter_fixture.finish(path, 125, first=True), detached_runs.FINISH_WITHOUT_SCOPE)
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

        invalid_fields = (("command_group", "123"), ("exit_code", True), ("delivered_at", True), ("stop_pass_requested", "true"),
                          ("pane_dispatch_id", {"unavailable": 1}), ("orphan_result_superseded", False))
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
            path = self.record(["bash", "verify.sh", "lint", "stopped"])
            self.update_record(path, pid=DEAD_PID, supervisor_started="old-supervisor",
                               command_pid=DEAD_PID + 1, command_started="old-command",
                               stop_pass_requested=True, exit_code=143, stop_reason="Stop the orphan.")
            sent = len(self.sent)
            self.assertEqual(detached_runs.live_runs(path.parent, WORKER, identity=self.worker_id), [])
            self.assertEqual(detached_runs.reap_orphans(str(self.session)), ["r1"])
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
            finished = self.finished_run("awaiting-completion", pid=DEAD_PID, completion_pending=True)
            running = self.record(["pending supervisor"]).replace(path.with_name("pending-supervisor.json"))
            self.update_record(running, run_id=running.stem, pid=DEAD_PID, tree_key="key-1")
            ready = self.record(["ready to reap"]).replace(path.with_name("ready-to-reap.json"))
            self.update_record(ready, run_id=ready.stem, pid=0, started_at=0)
            saved = (running.read_bytes(), finished.read_bytes())
            exists = Path.exists

            def exists_without_proc(file: Path) -> bool:
                return file != Path("/proc/self") and exists(file)

            with (patch.object(Path, "exists", exists_without_proc),
                  patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("ps", 5))):
                self.assertEqual(detached_runs.reap_orphans(str(self.session)), [ready.stem])
                self.assertIsNotNone(detached_runs.live_twin(running.parent, self.worker_id, ["pending supervisor"], "key-1"))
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

    def test_failure_and_done_message_rules(self) -> None:
        path = self.record(["/bin/sh", "-c", "exit 4"])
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
        record = self.supervise(self.record(["false"], done=str(done)))
        self.assertEqual(self.pending(), {})
        self.assertIn("nothing delivered", record.get("delivery", ""))
        _ = self.supervise(self.record(["true"], done=str(done)))
        self.assertEqual(self.pending()["messages"], ["Stage 2: go"])

        with self.subTest(delivery="fresh Python process"):
            startup = self.root / "delivery-startup"
            startup.mkdir()
            sender_pid = self.root / "sender-pid"
            _ = (startup / "sitecustomize.py").write_text('''
import os
import sys
from pathlib import Path
import runpy
runpy.run_path(CHECKOUT_STARTUP, run_name='_delivery_python_startup')["select_checkout"](sys.argv)
from scripts.message import send
from scripts.production import staff

def fake_sender(*arguments, **options):
    Path(os.environ["FIXTURE_DELIVERY_PID"]).write_text(str(os.getpid()))
    return send.Result("queued", "private fresh process")

staff.local_snapshot = staff.initial_snapshot
send.deliver_worker_text = fake_sender
'''.replace("CHECKOUT_STARTUP", repr(str(Path(__file__).resolve().parents[1] / 'lib/python_startup/sitecustomize.py'))))
            path = self.record(["true"])
            with (patch.dict(os.environ, {
                    "PYTHONPATH": str(startup) + os.pathsep + os.environ.get("PYTHONPATH", ""),
                    "FIXTURE_DELIVERY_PID": str(sender_pid),
                  }),
                  patch.object(detached_runs, "deliver_in_fresh_process", deliver_in_fresh_process)):
                record = self.supervise(path)
            self.assertTrue(sender_pid.is_file(), "The fresh process did not call the fake sender.")
            self.assertNotEqual(int(sender_pid.read_text()), record["pid"])
            self.assertNotEqual(int(sender_pid.read_text()), os.getpid())
            self.assertEqual(record.get("delivery"), "queued: private fresh process")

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
                path = self.record(["true"])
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
        _ = self.supervise(self.record([sys.executable, "-c", "print('x' * 1_100_000)"]))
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
    holder_sender: contextlib.ExitStack  # pyright: ignore[reportUninitializedInstanceVariable]
    inputs: list[tuple[str, str]] = []
    notices: list[tuple[str, str]] = []
    interrupt_after_input: bool = False
    defer_transcript: bool = False
    pending_transcripts: list[tuple[Path, str]] = []

    @override
    def setUp(self) -> None:
        self.fixture = set_up_fixture(self.addCleanup, pane_support.WorkerPaneTests())
        self.enterContext(patch.dict(os.environ, {"DEVTOOLS_TEST_RUN_FOLDER": str(self.fixture.root)}))
        self.enterContext(stub_fixture_deferred_delivery())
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
        _ = write_config_fixture(config / "detached_runs.conf",
                                 "result_push_retries=3\nresult_push_retry_seconds=5\n")
        for name in ("send", "postmaster", "codex_daemon", "shutdown"):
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
        self.holder_sender = self.enterContext(contextlib.ExitStack())
        _ = self.holder_sender.enter_context(patch.object(send, "_send", self.holder_notice))
        _ = self.enterContext(patch.object(detached_runs, "deliver_in_fresh_process",
                                          side_effect=deliver_in_fixture))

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
        self, path: Path, reason: str, *, self_stop: bool = False,
        signal_group: Callable[[detached_runs.CommandGroup, int], None] = lambda _group, _signal: None,
    ) -> bool:
        """Create the confirmed group record used by the delivery fixtures."""
        group = detached_runs.command_group(path)
        if group is None:
            self.fail("the fixture has no command group")
        return detached_runs.stop_with_reason(
            path, reason, verify_group=lambda: group,
            signal_group=lambda pid, number: signal_group(detached_runs.CommandGroup(pid, group.started), number),
            stop_pass=True, self_stop=self_stop)

    def assert_holder_result(self, record: detached_runs.RunRecord, reason: str) -> None:
        result = detached_runs.deliver(record, detached_runs.CompletedCommand(1))
        self.assertIn("sent", result)
        self.assertEqual(self.inputs, [])
        self.assertEqual(len(self.notices), 1)
        target, text = self.notices[0]
        self.assertEqual(target, f"session:{self.fixture.parent.current_session}")
        self.assertIn(reason, text)
        self.assertIn(record["run_id"], text)
        self.assertIn("private verification output", text)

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

    def test_a_unit_director_with_a_run_folder_owns_its_run_and_hears_its_result(self) -> None:
        director = self.fixture.parent
        self.assertEqual(director.kind, "unit")
        no_recorder = self.fixture.root / "director-without-recorder"
        self.assertFalse((no_recorder / unit_runs.STATE_FILE).exists())
        with (patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": director.current_session}),
              patch.object(treekey, "tree_key", return_value="private-tree"),
              patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=0)) as spawn,
              contextlib.redirect_stdout(io.StringIO()) as output):
            # List 1079: a director that names no run folder starts in its open run or its staff folder.
            self.assertEqual(detached_runs.main(["start", "--", "private-land"]), 0, output.getvalue())
            spawn.assert_called_once()
            started, = (detached_runs.director_run_folder(director.id) / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
            self.assertEqual(cast(detached_runs.RunRecord, json.loads(started.read_text()))["staff_id"], director.id)
            started.unlink()
            for session in (self.run_dir, no_recorder):
                with self.subTest(session=session):
                    spawn.reset_mock()
                    self.assertEqual(detached_runs.main(["start", "--session-dir", str(session),
                                                        "--", "private-land"]), 0, output.getvalue())
                    spawn.assert_called_once()
                    path, = (session / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
                    record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
                    self.assertEqual((record["session_dir"], record["worker"], record["staff_id"]),
                                     (str(session), director.name, director.id))
                    write_text_atomic(Path(record["log"]), "Private land completed.\n")
                    self.assertIn("sent", detached_runs.deliver(record, detached_runs.CompletedCommand(0)))
                    self.assertEqual(self.inputs, [])
                    target, text = self.notices[-1]
                    self.assertEqual((len(self.notices), target), (1, director.id))
                    self.assertIn(f"Detached run: {record['run_id']}", text)
                    self.assertIn("Private land completed.", text)
                    self.notices.clear()
                    path.unlink()
            self.assertFalse((no_recorder / unit_runs.STATE_FILE).exists())
            foreign_run = self.fixture.root / "foreign-run"
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(detached_runs.main(["start", "--session-dir", str(foreign_run), "--to", director.name,
                                                    "--", "private-land"]), 2)
            spawn.assert_called_once()
            self.assertFalse(foreign_run.exists())

    def test_director_completions_can_be_pruned_with_an_unreadable_stopped_receipt(self) -> None:
        director = self.fixture.parent
        state = unit_runs.read_run_fields(self.run_dir)
        state["stopped_pass_notices"] = {"bad": "unreadable receipt"}
        write_text_atomic(self.run_dir / unit_runs.STATE_FILE, json.dumps(state))
        paths: set[Path] = set()
        for stopped in (False, True):
            with (self.subTest(stopped=stopped),
                  patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": director.current_session}),
                  patch.object(treekey, "tree_key", return_value="private-tree"),
                  patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=0)),
                  contextlib.redirect_stdout(io.StringIO())):
                self.assertEqual(detached_runs.main(["start", "--session-dir", str(self.run_dir), "--",
                                                     "private-command", str(stopped)]), 0)
                runs = self.run_dir / detached_runs.DETACHED_RUNS_DIR
                path, = set(runs.glob("*.json")) - paths
                paths.add(path)
                saved = worker_lifecycle.read_json_object(path)
                self.assertEqual(saved["pane_dispatch_id"], "")
                saved.update(status="finished", exit_code=143 if stopped else 0, pid=DEAD_PID,
                             delivery=detached_runs.ORPHAN_RESULT_PENDING, completion_pending=True)
                if stopped:
                    saved.update(stop_pass_requested=True, stop_reason="Private stop.")
                write_text_atomic(path, json.dumps(saved))
                self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
                result = worker_lifecycle.read_json_object(path)
                self.assertIs(result["completion_pending"], False)
                self.assertTrue(str(result["delivery"]).startswith("sent:"))
        self.assertEqual(len(self.notices), 2)
        self.assertIn("Result: PASS (exit 0)", self.notices[0][1])
        self.assertIn("Result: STOPPED (exit 143)", self.notices[1][1])
        _ = self.record(director, "later")
        runs = self.run_dir / detached_runs.DETACHED_RUNS_DIR
        remaining = {path.stem for path in paths if path.exists()}
        self.assertTrue(remaining)
        for path in paths:
            if path.exists():
                write_text_atomic(path, json.dumps({**worker_lifecycle.read_json_object(path), "finished_at": OLD_END}))
        self.assertEqual(set(detached_runs.prune_finished(runs)), remaining)
        self.assertTrue(all(not path.exists() and not path.with_suffix(".log").exists() for path in paths))

    def test_a_showrunner_starts_a_new_session_and_hears_its_result_with_a_shared_name(self) -> None:
        showrunner, = staff.snapshot().find(kind="showrunner")
        unit = fixture_member("unit", name=showrunner.name, parent=showrunner.id)
        self.assertEqual(unit.name, showrunner.name)
        self.assertNotEqual(unit.id, showrunner.id)
        run_dir = self.fixture.root / "showrunner-state"
        with (patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": showrunner.current_session}),
              patch.object(treekey, "tree_key", return_value="private-tree"),
              patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=0)) as spawn,
              contextlib.redirect_stdout(io.StringIO()) as output):
            self.assertEqual(detached_runs.main(["start", "--session-dir", str(run_dir), "--", "private-land"]),
                             0, output.getvalue())
        spawn.assert_called_once()
        self.assertIs(cast(object, spawn.call_args.kwargs["start_new_session"]), True)
        path, = (run_dir / detached_runs.DETACHED_RUNS_DIR).glob("*.json")
        record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
        self.assertEqual((record["session_dir"], record["worker"], record["staff_id"], record.get("pane_dispatch_id")),
                         (str(run_dir), showrunner.name, showrunner.id, ""))
        write_text_atomic(Path(record["log"]), "Private land completed.\n")
        self.assertIn("sent", detached_runs.deliver(record, detached_runs.CompletedCommand(0)))
        self.assertEqual(self.inputs, [])
        (target, message), = self.notices
        self.assertEqual(target, showrunner.id)
        self.assertIn(f"Detached run: {record['run_id']}", message)
        self.assertIn("Private land completed.", message)

    def test_a_pane_workers_run_keeps_its_owner_when_options_name_another_worker(self) -> None:
        row = self.fixture.worker("TEST-command-owner", family="codex")
        other = self.fixture.worker("TEST-impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        self.fixture.world.add(other, "w1:p2", family="codex")
        other_run = self.fixture.root / "other-run"
        other_run.mkdir()
        write_text_atomic(other_run / unit_runs.STATE_FILE, json.dumps({"owner_staff_id": self.fixture.parent.id}))
        # The staff row names the current run.
        _ = staff.set_run(self.fixture.parent.id, staff.OpenRun(self.run_dir))
        runs = self.run_dir / detached_runs.DETACHED_RUNS_DIR
        for requested_run in (self.run_dir, other_run):
            with self.subTest(session_dir=requested_run):
                before = set(runs.glob("*.json"))
                with (patch.dict(os.environ, {"CODEX_THREAD_ID": row.current_session}),
                      patch.object(treekey, "tree_key", return_value="private-tree"),
                      patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=0)) as spawn,
                      contextlib.redirect_stdout(io.StringIO()),
                      contextlib.redirect_stderr(io.StringIO()) as errors):
                    code = detached_runs.main(["start", "--session-dir", str(requested_run), "--to", other.name,
                                           "--", "private-check"])
                self.assertEqual(code, 0, errors.getvalue())
                spawn.assert_called_once()
                path, = set(runs.glob("*.json")) - before
                record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
                self.assertEqual((record["session_dir"], record["worker"], record["staff_id"]),
                                 (str(self.run_dir), row.name, row.id))
                self.assertEqual(errors.getvalue().splitlines(),
                    [f"detached_runs: --to {other.name} ignored; run belongs to worker {row.name}"])
        self.assertFalse((other_run / detached_runs.DETACHED_RUNS_DIR).exists())

    def test_run_started_for_a_pane_slot_stays_live_and_delivers_to_its_worker(self) -> None:
        _ = self.fixture.worker_run("a-first", "unit", self.fixture.parent.current_session,
                                director_run=True)
        self.fixture.world.add(self.fixture.worker("test", family="codex"), "w1:p3", family="codex")
        cases = (("detached-command-owner", "w1:p1", False, False), ("test2", "w1:p2", False, False),
                 ("implicit-command-owner", "w1:p4", True, False), ("completed-owner", "w1:p5", False, True))
        for name, pane, implicit, completed in cases:
            with self.subTest(name=name, implicit=implicit):
                row = self.fixture.worker(name, family="codex")
                self.fixture.world.add(row, pane, family="codex")
                prompt = self.fixture.root / "assignment.txt"
                write_text_atomic(prompt, "Run the private command.")
                write_text_atomic(self.run_dir / unit_runs.STATE_FILE, json.dumps({
                    "owner_staff_id": self.fixture.parent.id,
                    "history_file": str(self.fixture.root / "history.jsonl"),
                    "open_phases": [{"id": "40", "instance_id": "private-phase", "status": "active"}],
                }))
                dispatch_id = progress_history.begin_dispatch(self.run_dir, slot="test", phase="40", role="test",
                    worker_name=row.name, worker_id=row.id, launcher_command=["private-launcher"], prompt=prompt,
                    kind="test", lens="")
                # The launcher saves the stage before input, so a result has a known stage.
                line = f"Read the unchanged prompt file {json.dumps(str(prompt))}. End your final reply with DONE {dispatch_id}."
                reply = self.fixture.root / "finished-reply.txt"
                progress_history.save_dispatch_delivery(self.run_dir, dispatch_id,
                    pass_recorder.DispatchDelivery(line, dispatch_id, str(reply)))
                runs = self.run_dir / detached_runs.DETACHED_RUNS_DIR
                before = set(runs.glob("*.json"))
                input_count = len(self.inputs)
                output = io.StringIO()
                route = [] if implicit else ["--session-dir", str(self.run_dir), "--to", "test"]
                with (patch.dict(os.environ, {"CODEX_THREAD_ID": row.current_session}),
                      patch.object(treekey, "tree_key", return_value="private-tree"),
                      patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=0)),
                      contextlib.redirect_stdout(output)):
                    code = detached_runs.main(["start", *route, "--", "true"])
                self.assertEqual(code, 0, output.getvalue())
                path, = set(runs.glob("*.json")) - before
                record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
                self.assertEqual((record["worker"], record["staff_id"]), (row.name, row.id))
                self.assertEqual(record.get("pane_dispatch_id"), dispatch_id)
                record["pid"] = private_supervisor(self, path)
                write_text_atomic(path, json.dumps(record))
                self.assertEqual(detached_runs.live_runs(runs, row.name), [record])
                self.assertEqual(detached_runs.worker_runs(runs, row.name), [record])
                self.assertEqual(detached_runs.live_runs(runs, "test"), [])
                write_text_atomic(Path(record["log"]), "Private command completed.\n")
                self.assertIn("sent", detached_runs.deliver(record, detached_runs.CompletedCommand(0)))
                self.assertEqual(len(self.inputs), input_count + 1)
                self.assertEqual(self.inputs[-1][0], pane)
                self.assertIn(f"Detached run: {record['run_id']}", self.inputs[-1][1])
                self.assertEqual(self.notices, [])
                active = progress_history.active_dispatch(row.id, self.run_dir)
                self.assertIsInstance(active, progress_history.ActiveDispatch)
                assert isinstance(active, progress_history.ActiveDispatch)
                self.assertEqual(active.instance_id, dispatch_id)
                if completed:
                    agent = test_worker.DispatchAgent(self.fixture)
                    agent.pane_commands(self)
                    agent.append(pane, "user", line)
                    agent.append(pane, "assistant", "The command is complete.\nDONE " + dispatch_id)
                    self.fixture.world.locations[pane]["agent_status"] = "done"
                    with patch.object(subprocess, "run", side_effect=agent.run), patch.dict(os.environ, {"BUILDLOG_SCOPE": "0"}):
                        self.assertEqual(waiter_fixture.run_and_finish(path), 0)
                    self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir), progress_history.NoActiveDispatch)
                    self.assertTrue(reply.read_text().endswith(f"DONE {dispatch_id}\n"))
                    self.assertEqual(len(agent.notices), 1)
                    self.assertIn("phase 40: done", agent.notices[0])
                    self.assertIn(f"; pass {dispatch_id}", agent.notices[0])
                    self.assertNotIn(pane, self.fixture.world.locations)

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

    def test_automatic_delivery_skips_held_jobs(self) -> None:
        row = self.fixture.worker("impl-held", family="codex")
        for outcome in (detached_runs.PARKED_RESULT_HELD, detached_runs.DRAFT_WORKER_RESULT):
            with self.subTest(outcome=outcome):
                record = self.record(row)
                record.update(status="finished", exit_code=0, delivery=outcome, completion_pending=True)
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))
                detached_runs._queue_delivery(path)  # pyright: ignore[reportPrivateUsage]
                with patch.object(detached_runs, "_attempt_finished_delivery") as attempt:
                    self.assertEqual(detached_runs.main(["deliver-finished", str(path), "--automatic"]), 0)
                    attempt.assert_not_called()
                self.assertEqual(detached_run_record.read_detached_record(path), record)
                self.assertFalse(detached_runs._delivery_job(path).is_symlink())  # pyright: ignore[reportPrivateUsage]

    def test_assignment_accepts_a_saved_exit_before_delivery(self) -> None:
        row = self.fixture.worker("impl-finish", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        passed = worker_panes.worker_pass(row, self.run_dir)
        delivery = pass_recorder.dispatch_delivery(passed)
        agent = test_worker.DispatchAgent(self.fixture)
        agent.append(pane, "user", delivery.line)
        record = self.record(row)
        record.update(pid=DEAD_PID, pane_dispatch_id=dispatch, machine_finisher=True)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        write_text_atomic(path.with_suffix(".exit"), "23\n")
        agent.append(pane, "assistant", f"DONE {dispatch}")
        self.fixture.world.locations[pane]["agent_status"] = "done"
        prompt = self.fixture.root / "next.txt"
        write_text_atomic(prompt, "Start the next pass.")

        def admit() -> pass_recorder.DispatchSelection | worker.ExitCode:
            return worker.admit_dispatch(self.fixture.parent.id, staff.WorkerName(row.name), "impl", prompt,
                session_dir=self.run_dir, slot="next", phase="40", launcher_command=["assign.sh"],
                work=progress_history.DispatchWork("assign", "", 0), prompt_source=prompt, record=staff.snapshot())

        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(admit(), worker.ExitCode.BUSY)
        self.assertIn(worker.CompletionRecovery.WAITING_ON_REAP.value, error.getvalue())
        self.assertEqual(detached_runs.main(["finish", str(path), "--save-only"]), 0)
        saved = detached_run_record.read_detached_record(path)
        self.assertEqual((saved["status"], saved.get("exit_code")), ("finished", 23))
        self.assertFalse(saved.get("delivery"))
        self.assertIsInstance(admit(), pass_recorder.DispatchSelection)
        self.assertEqual(self.inputs, [])

    def showrunner_result(self, role: staff.WorkerRole, *, with_pass: bool = False,
                          parked: bool = False) -> Path:
        main = self.fixture.root / "main"
        paths = EnrolledPaths(main, main / "production-live.md", main / "LOG.md", main / "notes",
                              self.fixture.root / "integration")
        _ = self.enterContext(patch.object(worker_panes, "resolve_production_paths", return_value=paths))
        _ = staff.clear_run(self.fixture.parent.id, self.run_dir)
        owner = fixture_member("showrunner", name="review-showrunner", doc=staff.LiveDoc("natedev", paths.live_doc))
        self.fixture.parent_id = owner.id
        owner = staff.set_run(owner.id, staff.OpenRun(self.run_dir))
        self.fixture.world.add(owner, "w2:p0", workspace="w2", tab="w2:t0")
        write_text_atomic(self.run_dir / unit_runs.STATE_FILE, json.dumps({"owner_staff_id": owner.id}))
        row = self.fixture.worker("review-fixture", family="codex")
        pane = "w2:p1"
        self.fixture.world.add(row, pane, family="codex", workspace="w2", tab="w2:t0")
        dispatch = ""
        if with_pass or parked:
            dispatch, _ = self.begin_pane_pass(row, history=self.run_dir / "history.jsonl")
        row = staff.set_worker_role(row.id, staff.KnownWorkerRole(role))
        if parked:
            stage = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
            test_worker.DispatchAgent(self.fixture).append(pane, "user", stage.line)
            launch = progress_history.ParkedWorkerLaunch(row.current_session, "codex", "fixture-model", "", "", "", "")
            self.assertTrue(progress_history.record_worker_park(self.run_dir, row.id, dispatch, stage.completion_id,
                                                                launch=launch))
            self.fixture.world.remove_pane(pane)
        record = self.record(row)
        record.update(pane_dispatch_id=dispatch, pid=DEAD_PID, exit_code=0)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        return path

    def assert_showrunner_result_relay(self, path: Path, reason: str) -> None:
        self.assertEqual(self.inputs, [])
        self.assertEqual(len(self.notices), 1)
        (target, text), = self.notices
        self.assertEqual(target, f"session:{self.fixture.parent.current_session}")
        self.assertIn(f"Detached run: {path.stem}", text)
        self.assertIn(reason, text)
        self.assertIn("private verification output", text)
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], "sent: holder received the result")

    def reap_showrunner_result_at_start(self, path: Path) -> None:
        with (patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": self.fixture.parent.current_session}),
              patch.object(treekey, "tree_key", return_value="private-tree"),
              patch.object(detached_runs, "_launch_supervisor", return_value=SimpleNamespace(pid=0)),
              patch.object(detached_runs, "_resume_orphan_result") as resume):
            self.assertEqual(detached_runs.main(["start", "--session-dir", str(self.run_dir), "--", "next-check"]), 0)
        self.assertEqual(self.inputs, [])
        resume.assert_called_once_with(path, replay_completion=True)
        self.assertEqual(detached_runs.main(["deliver-deferred", str(path), "--complete"]), 0)

    def test_restore_relays_an_orphan_result_for_a_showrunner_impl(self) -> None:
        path = self.showrunner_result("impl")
        owner = self.fixture.parent
        report = worker.RestoreReport()
        code = worker.restore(owner.id, runs={str(owner.current_session): [str(self.run_dir)]}, report=report)
        self.assertEqual(code, worker.ExitCode.UNCERTAIN)
        (_, refusal), = report.failures.values()
        self.assertIn("only review and astra-reviewer can run here", refusal)
        self.assert_showrunner_result_relay(path, "only review and astra-reviewer can run here")

    def test_start_reap_relays_a_showrunner_result_with_artifacts_outside_the_run(self) -> None:
        path = self.showrunner_result("review", with_pass=True)
        self.reap_showrunner_result_at_start(path)
        self.assert_showrunner_result_relay(path, "orders and replies must stay in the run directory")

    def test_reap_relays_an_orphan_result_before_a_parked_showrunner_impl_resumes(self) -> None:
        path = self.showrunner_result("impl", parked=True)
        with patch.object(worker, "restore_parked_worker", return_value=False) as restore:
            self.assertEqual(detached_runs.main(["reap", "--session-dir", str(self.run_dir)]), 0)
        restore.assert_not_called()
        self.assert_showrunner_result_relay(path, "only review and astra-reviewer can run here")

    def test_start_reap_relays_a_showrunner_impl_result(self) -> None:
        path = self.showrunner_result("impl")
        self.reap_showrunner_result_at_start(path)
        self.assert_showrunner_result_relay(path, "only review and astra-reviewer can run here")

    def test_reap_relays_a_showrunner_impl_result_without_a_readable_transcript(self) -> None:
        path = self.showrunner_result("impl", with_pass=True)
        with patch.object(worker_admission, "open_transcript", side_effect=OSError("worker transcript is unreadable")):
            self.assertEqual(detached_runs.main(["reap", "--session-dir", str(self.run_dir)]), 0)
        self.assert_showrunner_result_relay(path, "only review and astra-reviewer can run here")

    def test_reap_does_not_relay_a_showrunner_impl_result_the_worker_received(self) -> None:
        path = self.showrunner_result("impl")
        test_worker.DispatchAgent(self.fixture).append("w2:p1", "user", detached_result_input(path))

        self.assertEqual(detached_runs.main(["reap", "--session-dir", str(self.run_dir)]), 0)
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], f"already delivered: {path.stem}")
        self.assertEqual(self.inputs, [])
        self.assertEqual(self.notices, [])

    def test_delivery_does_not_relay_a_showrunner_impl_result_covered_by_done(self) -> None:
        path = self.showrunner_result("impl", with_pass=True)
        record = worker_lifecycle.read_json_object(path)
        record.update(status="finished", finished_at=datetime.now(timezone.utc).isoformat())
        write_text_atomic(path, json.dumps(record))
        row, = staff.snapshot().find(kind="worker", parent=self.fixture.parent.id)
        stage = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent = test_worker.DispatchAgent(self.fixture)
        agent.append("w2:p1", "user", stage.line)
        agent.append("w2:p1", "assistant", f"DONE {stage.completion_id}")

        self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], detached_runs.COVERED_BY_DONE)
        self.assertEqual(self.inputs, [])
        self.assertEqual(self.notices, [])

    def test_result_from_an_earlier_pass_does_not_reach_the_holder(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        self.assertNotEqual(dispatch, "earlier-pass")
        for state in ("closed", "blocked"):
            with self.subTest(state=state):
                if state == "blocked":
                    self.fixture.world.add(row, "w1:p1", family="codex")
                    self.fixture.world.locations["w1:p1"]["agent_status"] = state
                record = self.record(row, state)
                record.update(status="finished", pane_dispatch_id="earlier-pass")
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))

                self.assertEqual(detached_runs.deliver(record, detached_runs.CompletedCommand(0)),
                                 detached_runs.OTHER_PASS_DELIVERY)
                self.assertEqual(worker_lifecycle.read_json_object(path).get("delivery"),
                                 detached_runs.OTHER_PASS_DELIVERY)
                self.assertEqual(self.inputs, [])
                self.assertEqual(self.notices, [])

    def test_unconfirmed_result_from_an_earlier_pass_alerts_once(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        original, _ = self.begin_pane_pass(row)
        progress_history.complete_dispatch(self.run_dir, row.name, original)
        current, _ = self.begin_pane_pass(row)
        self.assertNotEqual(current, original)

        for name, prefix in (("worker", detached_runs.UNCONFIRMED_WORKER_RESULT),
                             ("push", detached_runs.UNCONFIRMED_RESULT_PUSH)):
            with self.subTest(name=name):
                pending = prefix + "the result has no receipt"
                record = self.record(row, f"earlier-unconfirmed-{name}")
                record.update(status="finished", pid=DEAD_PID, exit_code=7, pane_dispatch_id=original,
                              delivery=pending)
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))

                with (patch.object(send, "deliver_worker_text") as resend,
                      patch.object(send, "send", return_value=send.Result("sent", "alert received")) as alert):
                    self.assertEqual(detached_runs.deliver(record, detached_runs.CompletedCommand(7)), pending)
                    self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
                    self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])

                resend.assert_not_called()
                alert.assert_called_once()
                options = cast(send.Options, alert.call_args.args[0])
                self.assertEqual(options.to, self.fixture.parent.id)
                self.assertIn("Result delivery is unconfirmed.", options.text or "")
                self.assertIn(record["run_id"], options.text or "")
                saved = worker_lifecycle.read_json_object(path)
                self.assertEqual(saved["delivery"], pending)
                self.assertIs(saved["push_alert_attempted"], True)
                self.assertNotIn("delivered_at", saved)

    def test_earlier_self_stop_does_not_block_done_in_a_stopped_pane(self) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        row = self.fixture.worker("impl", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        delivery = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        done = f"DONE {dispatch}"
        agent.append(pane, "user", delivery.line)
        agent.append(pane, "assistant", done)
        self.assertTrue(self.fixture.world.stop(row, self.fixture.world))
        self.assertIsInstance(worker_panes.observe_worker(self.fixture.parent.id, row, staff.snapshot()),
                              worker_panes.StoppedWorker)
        record = self.record(row)
        record.update(status="finished", exit_code=143, self_stop=True, stop_pass_requested=True,
                      stop_reason="The check is obsolete.", pane_dispatch_id="earlier-pass",
                      delivery="deferred: worker is stopped", completion_pending=True)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        self.assertIs(turn_end.run_finished(row.id), detached_runs.CompletionReplay.HANDLED)
        self.assertEqual(worker_lifecycle.read_json_object(path).get("delivery"), detached_runs.OTHER_PASS_DELIVERY)
        self.assertEqual(reply.read_text().rstrip(), done)
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "completed")
        self.assertEqual(self.inputs, [])

    def test_linked_result_defers_when_pass_evidence_reads_fail(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        record = self.record(row)
        record.update(status="finished", exit_code=0, pane_dispatch_id=dispatch)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        passed = worker_panes.worker_pass(row, self.run_dir)
        with patch.object(worker_panes, "worker_pass", side_effect=(passed, OSError("private pass read failure"))):
            delivery = detached_runs.deliver(record, detached_runs.CompletedCommand(0))
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(delivery, "deferred: worker pass is unavailable: private pass read failure")
        self.assertEqual(saved.get("delivery"), delivery)
        self.assertNotIn("delivered_at", saved)
        self.assertEqual(self.inputs, [])
        self.assertEqual(self.notices, [])

        with patch.object(worker, "result_done_coverage", side_effect=OSError("saved DONE read failed")):
            delivery = detached_runs.deliver(record, detached_runs.CompletedCommand(0))
        self.assertEqual(delivery, detached_runs.WORKER_READINESS_PENDING)
        self.assertEqual(self.inputs, [])
        self.assertEqual(self.notices, [])

        result = detached_runs.submit_finished_worker_result(self.run_dir, row,
            worker_input=detached_runs.WorkerResultInput.TYPE)
        self.assertIsInstance(result, detached_runs.ConfirmedPaneResult)
        self.assertEqual(len(self.inputs), 1)

    def test_reaped_result_reaches_only_the_pass_that_started_it(self) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        done_before_reap = ("done-before-reap", "done-before-reap-no-link", "done-before-reap-unavailable-link",
                            "done-before-reap-saved-finish", "native_done_before_reap")
        result_after_done = ("result-after-done", "result-after-done-fallback")
        for case in ("earlier-pass", "current-pass", "current-done", "failed-with-done-message",
                     *result_after_done, *done_before_reap):
            with self.subTest(case=case):
                self.inputs.clear()
                row = self.fixture.worker(case, family="codex")
                pane = "w1:p1"
                self.fixture.world.add(row, pane, family="codex")
                if case in result_after_done:
                    self.check_result_after_done(agent, row, pane, fallback=case == "result-after-done-fallback")
                    continue
                original, reply = self.begin_pane_pass(row)
                record = self.record(row, case)
                record.update(pid=DEAD_PID, exit_code=0)
                if case == "done-before-reap-saved-finish":
                    # A saved pass link remains valid after a clock adjustment.
                    record["started_at"] = 0
                if case == "done-before-reap-unavailable-link":
                    reply.unlink(missing_ok=True)
                    record["pane_dispatch_id"] = {"unavailable": "the pass lookup failed"}
                elif case != "done-before-reap-no-link":
                    record["pane_dispatch_id"] = original
                if case == "failed-with-done-message":
                    done_message = self.fixture.root / "done-message.txt"
                    write_text_atomic(done_message, "Start stage two.")
                    record.update(exit_code=9, done_message_file=str(done_message))
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))
                current = original
                if case == "earlier-pass":
                    progress_history.complete_dispatch(self.run_dir, row.name, original)
                    self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "completed")
                    current, reply = self.begin_pane_pass(row)
                    self.assertNotEqual(current, original)
                delivery = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
                agent.append(pane, "user", delivery.line)
                done = f"DONE {current}"
                self.fixture.world.locations[pane]["agent_status"] = "idle"
                if case != "current-pass":
                    supervisor = (patch.object(detached_run_process, "supervises", return_value=True)
                                  if case in done_before_reap else contextlib.nullcontext())
                    with supervisor:
                        if case != "native_done_before_reap":
                            agent.append(pane, "assistant", done)
                        if case in done_before_reap:
                            self.assertEqual(detached_runs.live_runs(path.parent, row.name), [record])
                        if case == "done-before-reap-saved-finish":
                            record["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
                            write_text_atomic(path, json.dumps(record))
                    self.fixture.world.locations[pane]["agent_status"] = "done"

                with patch.object(detached_run_process, "supervises", return_value=False):
                    if case in done_before_reap:
                        self.assertEqual(detached_runs.live_runs(path.parent, row.name), [])
                        event = turn_end.WorkerEvent(str(row.current_session), reply=done)
                        before = len(self.notices)
                        if case == "native_done_before_reap":
                            previous_reply = reply.read_bytes() if reply.exists() else b""
                            self.assertEqual(self.native_stop(row, done), 0)
                            self.assertEqual(reply.read_bytes() if reply.exists() else b"", previous_reply)
                            agent.append(pane, "assistant", done)
                        else:
                            self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.WAITING_ON_REAP)
                        self.assertFalse(any("waiting on run reply" in text for _, text in self.notices[before:]))
                        self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir),
                                              progress_history.ActiveDispatch)
                    self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [record["run_id"]])
                saved = worker_lifecycle.read_json_object(path)
                if case in ("current-done", "failed-with-done-message", "done-before-reap", "done-before-reap-saved-finish",
                            "native_done_before_reap"):
                    if case == "failed-with-done-message":
                        self.assertEqual(saved["delivery"], "nothing delivered: exit 9 with a done message")
                    else:
                        self.assertEqual(saved["delivery"], detached_runs.COVERED_BY_DONE)
                    self.assertEqual(self.inputs, [])
                    self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "completed")
                    saved_reply = reply.read_text()
                    self.assertIn(f"Detached run: {case}\n", saved_reply)
                    self.assertIn("Result: FAIL (exit 9)" if case == "failed-with-done-message"
                                  else "Result: PASS (exit 0)", saved_reply)
                    self.assertTrue(saved_reply.endswith(f"{done}\n"))
                    if case == "done-before-reap-saved-finish":
                        notices = len(self.notices)
                        self.assertIn("phase 40: done", self.notices[-1][1])
                        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
                        self.assertEqual(len(self.notices), notices)
                        self.assertEqual(self.inputs, [])
                        self.assertEqual(reply.read_text(), saved_reply)
                    continue
                if case == "done-before-reap-unavailable-link":
                    self.assertEqual(saved["delivery"], "deferred: the result's pass ownership is unknown")
                    self.assertEqual(self.inputs, [])
                    self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "active")
                    self.assertFalse(reply.exists())
                    continue
                if case == "earlier-pass":
                    self.assertEqual(saved["delivery"], detached_runs.OTHER_PASS_DELIVERY)
                    self.assertEqual(self.inputs, [])
                    self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "active")
                    self.assertEqual(self.native_stop(row, done), 0)
                else:
                    self.assertEqual(saved["delivery"], f"sent: worker {row.name} at {pane}")
                    self.assertEqual(len(self.inputs), 1)
                    self.assertIn(f"Detached run: {record['run_id']}", self.inputs[0][1])
                    self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "active")
                    if case == "done-before-reap-no-link":
                        result_body = self.inputs[0][1].removesuffix("\n</system-reminder>")
                        self.assertEqual(result_body.splitlines()[-1], f"End your final reply with this line alone: {done}")
                    else:
                        self.assertNotIn("End your final reply with this line alone:", self.inputs[0][1])
                    agent.append(pane, "assistant", done)
                    self.fixture.world.locations[pane]["agent_status"] = "done"
                    event = turn_end.WorkerEvent(str(row.current_session), reply=done)
                    self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.DONE)
                self.assertEqual(reply.read_text().rstrip(), done)
                self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "completed")

        for order in ("delayed_stop_after_unlinked_result", "same_reply_with_later_time"):
            with self.subTest(order=order):
                self.check_stop_after_unlinked_result(agent, repeat_reply=order == "same_reply_with_later_time")

        for name, uncertainty in (("pane", detached_runs.WORKER_INPUT_CHECKPOINT),
                                  ("holder", detached_runs.UNCONFIRMED_RESULT_PUSH + "no receipt")):
            with self.subTest(alert_before_done=name):
                self.check_reap_after_unconfirmed_alert(agent, name, uncertainty)
            for family in ("claude", "codex"):
                for order in ("unconfirmed_done_before_alert", "unconfirmed_alert_before_done",
                              "unconfirmed_done_older_reply", "unconfirmed_done_torn_transcript"):
                    with self.subTest(order=order, family=family, transport=name):
                        self.check_native_done_with_unconfirmed_result(order, family, uncertainty)

        for case in ("acknowledge_mixed_results_once", "acknowledge_prompt_fallback_once",
                     "acknowledge_releases_unrelated_records"):
            with self.subTest(case=case):
                self.check_acknowledgement_reads_evidence_once(
                    agent, fallback=case == "acknowledge_prompt_fallback_once",
                    check_record_retention=case == "acknowledge_releases_unrelated_records")

    def test_a_result_that_ended_before_done_without_delivery_reaches_the_reply(self) -> None:
        """A run can fail before the DONE while its delivery waits; the saved reply carries its result (List 2792)."""
        agent = test_worker.DispatchAgent(self.fixture)
        row = self.fixture.worker("unread-result", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        record = self.record(row, "unread-result")
        record.update(pid=DEAD_PID, status="finished", exit_code=2, pane_dispatch_id=dispatch,
                      finished_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                      delivery=detached_runs.DEFERRED_WORKER_RESULT + "the worker is busy")
        write_text_atomic(Path(record["log"]).with_suffix(".json"), json.dumps(record))
        stage = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent.append(pane, "user", stage.line)
        done = f"DONE {dispatch}"
        agent.append(pane, "assistant", done)
        self.fixture.world.locations[pane]["agent_status"] = "done"
        with patch.object(detached_run_process, "supervises", return_value=False):
            self.assertEqual(self.native_stop(row, done), 0)
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "completed")
        saved_reply = reply.read_text()
        self.assertIn("Detached run: unread-result\n", saved_reply)
        self.assertIn("Result: FAIL (exit 2)", saved_reply)
        self.assertTrue(saved_reply.endswith(f"{done}\n"))

    def check_result_after_done(
            self, agent: test_worker.DispatchAgent, row: staff.StaffRow, pane: str, *, fallback: bool) -> None:
        dispatch, reply = self.begin_pane_pass(row)
        stage = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        completion_id = worker_panes.stage_two_completion_id(dispatch)
        progress_history.save_dispatch_delivery(self.run_dir, dispatch, replace(stage, completion_id=completion_id))
        done = f"DONE {completion_id}"
        instruction = f"End your final reply with this line alone: {done}"
        prompt = (f"Read the unchanged prompt file {json.dumps(stage.line)}. {instruction}\n"
                  "A reply that waits on a detached run is not final.") if fallback else stage.line
        agent.append(pane, "user", prompt)
        agent.append(pane, "assistant", done)
        record = self.record(row, row.name)
        record.update(pid=DEAD_PID, exit_code=0, pane_dispatch_id=dispatch,
                      finished_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"))
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        self.fixture.world.locations[pane]["agent_status"] = "idle"
        with patch.object(detached_run_process, "supervises", return_value=False):
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [record["run_id"]])
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], f"sent: worker {row.name} at {pane}")
        self.assertEqual(len(self.inputs), 1)
        text = self.inputs[0][1]
        self.assertIn(f"Detached run: {record['run_id']}", text)
        result_body = text.removesuffix("\n</system-reminder>")
        self.assertEqual(result_body.splitlines()[-1], instruction)
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "active")

        ordinary = "I read the run result."
        agent.append(pane, "assistant", ordinary)
        self.fixture.world.locations[pane]["agent_status"] = "done"
        if fallback:
            active = progress_history.active_dispatch(row.id, self.run_dir)
            assert isinstance(active, progress_history.ActiveDispatch)
            self.assertIsInstance(worker.resume_receipt(row, active, run=self.run_dir), worker.DispatchAwaitingReply)
        self.assertEqual(self.native_stop(row, ordinary), 0)
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "active")

        final = f"The verification passed.\n{done}"
        agent.append(pane, "assistant", final)
        self.assertEqual(self.native_stop(row, final), 0)
        self.assertEqual(reply.read_text().rstrip(), final)
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "completed")

    def check_stop_after_unlinked_result(self, agent: test_worker.DispatchAgent, *, repeat_reply: bool) -> None:
        row = self.fixture.worker("same-reply" if repeat_reply else "delayed-stop", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        instance, reply = self.begin_pane_pass(row)
        delivery = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent.append(pane, "user", delivery.line)
        record = self.record(row, "same-reply-result" if repeat_reply else "unlinked-result")
        started = record["started_at"]
        finished = datetime.fromtimestamp(started + 20, timezone.utc).isoformat(timespec="microseconds")
        record.update(status="finished", exit_code=0, finished_at=finished,
                      delivery=f"sent: worker {row.name} at {pane}")
        write_text_atomic(Path(record["log"]).with_suffix(".json"), json.dumps(record))
        earlier = f"The work is complete.\nDONE {instance}"
        later = earlier if repeat_reply else f"The verification passed.\nDONE {instance}"
        self.fixture.world.locations[pane]["agent_status"] = "done"
        previous = reply.read_bytes()
        inputs = list(self.inputs)
        notices = len(self.notices)
        elapsed = 10

        def transcript_time(zone: timezone) -> datetime:
            return datetime.fromtimestamp(started + elapsed, zone)

        backend = staff.backend(row)
        assert isinstance(backend, staff.CodexBackend)
        transcript = worker_admission.transcript_source(row, backend)
        event = turn_end.WorkerEvent(str(row.current_session), turn_end.EventKind.RUN_FINISHED)
        with patch.object(test_worker, "datetime", SimpleNamespace(now=transcript_time)):
            agent.append(pane, "assistant", earlier)
            elapsed = 20
            agent.append(pane, "user", f"Detached run: {record['run_id']}\nRun finished: private verification")
            with patch.object(time, "time", return_value=started + 30):
                self.assertEqual(self.native_stop(row, earlier), 0)
            self.assertEqual(reply.read_bytes(), previous)
            self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "active")
            self.assertIn(pane, self.fixture.world.locations)
            self.assertFalse(any("phase 40: done" in text for _, text in self.notices[notices:]))
            with patch.object(worker_admission, "transcript_source", side_effect=OSError("transcript unavailable")):
                self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.WAITING_ON_REPLY)
            self.assertEqual(reply.read_bytes(), previous)
            partial = transcript.read_bytes()
            elapsed = 40
            agent.append(pane, "assistant", later)
        close = (patch.object(self.fixture.world, "close_terminal_pane", return_value=False)
                 if repeat_reply else contextlib.nullcontext())
        with close:
            self.assertEqual(self.native_stop(row, later), 0)
        if repeat_reply:
            self.assertEqual(reply.read_text(), later + "\n")
            self.assertIn(pane, self.fixture.world.locations)
            atomic_file.write_bytes_atomic(transcript, partial)
            self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.DONE)
            self.assertNotIn(pane, self.fixture.world.locations)
        self.assertEqual(reply.read_text(), later + "\n")
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "completed")
        self.assertEqual(self.inputs, inputs)
        self.assertEqual(sum("phase 40: done" in text for _, text in self.notices[notices:]), 1)

    def check_acknowledgement_reads_evidence_once(self, agent: test_worker.DispatchAgent, *,
                                                 fallback: bool, check_record_retention: bool) -> None:
        name = "ack-retention" if check_record_retention else "ack-fallback" if fallback else "ack-mixed"
        row = self.fixture.worker(name, family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        instance, _ = self.begin_pane_pass(row)
        passed = worker_panes.worker_pass(row, self.run_dir)
        delivery = progress_history.dispatch_delivery(passed)
        line = (f'Read the unchanged prompt file "{delivery.line}". End your final reply with DONE {instance}.'
                if fallback else delivery.line)
        agent.append(pane, "user", line)
        started = time.time()

        def done_time(zone: timezone) -> datetime:
            return datetime.fromtimestamp(started + 10, zone)

        with patch.object(test_worker, "datetime", SimpleNamespace(now=done_time)):
            agent.append(pane, "assistant", f"DONE {instance}")
        records: dict[str, tuple[Path, detached_runs.RunRecord]] = {}
        for kind in ("covered", "uncertain", "uncovered", "unknown", "other-pass"):
            record = self.record(row, f"{name}-{kind}")
            record.update(status="finished", pid=DEAD_PID, exit_code=0, completion_pending=True,
                          started_at=started, delivery="deferred: worker is working")
            if kind != "unknown":
                record["finished_at"] = datetime.fromtimestamp(started + 20, timezone.utc).isoformat(timespec="microseconds")
            if kind != "uncovered":
                record["pane_dispatch_id"] = "earlier-pass" if kind == "other-pass" else instance
            if kind == "uncertain":
                record["delivery"] = detached_runs.WORKER_INPUT_CHECKPOINT
            path = Path(record["log"]).with_suffix(".json")
            with detached_runs.record_lock(path):
                write_text_atomic(path, json.dumps(record))
            records[kind] = path, record

        read_records = worker_admission.transcript_records

        class UnrelatedRecord(dict[str, object]):
            pass

        def records_with_unrelated_entries(
                source: Path) -> Generator[dict[str, object] | worker_admission.TornTranscriptRecord]:
            for entry in read_records(source):
                yield entry
            first = UnrelatedRecord(type="unrelated")
            first_ref = ref(first)
            yield first
            del first
            yield UnrelatedRecord(type="unrelated")
            self.assertIsNone(first_ref())

        read_transcript = records_with_unrelated_entries if check_record_retention else read_records
        with patch.object(worker_admission, "transcript_records", wraps=read_transcript) as read:
            self.assertIs(detached_runs.acknowledge_worker_completion(self.run_dir, row, passed),
                          detached_runs.CompletionReplay.RETRY)
        self.assertEqual(read.call_count, 1)
        for kind, (path, before) in records.items():
            with self.subTest(result=kind):
                expected = dict(before)
                if kind in ("covered", "uncertain"):
                    expected["completion_pending"] = False
                if kind == "covered":
                    expected["delivery"] = detached_runs.COVERED_BY_DONE
                self.assertEqual(worker_lifecycle.read_json_object(path), expected)

    def native_stop(self, row: staff.StaffRow, reply: str) -> int:
        payload: dict[str, object] = {
            "hook_event_name": "Stop", "session_id": str(row.current_session),
            "transcript_path": "unused", "stop_hook_active": False, "last_assistant_message": reply,
        }
        if isinstance(staff.backend(row), staff.CodexBackend):
            payload.update(turn_id="fixture-turn", cwd=str(self.fixture.root), model="sol")
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
            return turn_end.main(["--handle-hook"])

    def check_native_done_with_unconfirmed_result(
            self, order: str, family: Literal["claude", "codex"], uncertainty: str) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        target = "holder" if uncertainty.startswith(detached_runs.UNCONFIRMED_RESULT_PUSH) else "pane"
        row = self.fixture.worker(f"{order}-{family}-{target}", family=family)
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family=family)
        dispatch, reply = self.begin_pane_pass(row)
        delivery = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent.append(pane, "user", delivery.line)
        record = self.record(row, dispatch)
        record.update(status="finished", pid=DEAD_PID, exit_code=0, pane_dispatch_id=dispatch,
                      finished_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                      delivery=uncertainty, completion_pending=True)
        path = Path(record["log"]).with_suffix(".json")
        with detached_runs.record_lock(path):
            write_text_atomic(path, json.dumps(record))
        inputs = list(self.inputs)
        notices = len(self.notices)
        if order == "unconfirmed_alert_before_done":
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            self.assertIs(worker_lifecycle.read_json_object(path).get("push_alert_attempted"), True)

        done = f"The work is complete.\nDONE {dispatch}"
        self.fixture.world.locations[pane]["agent_status"] = "done"
        backend = staff.backend(row)
        assert isinstance(backend, (staff.ClaudeBackend, staff.CodexBackend))
        transcript = worker_admission.transcript_source(row, backend)
        stale_transcript = order in ("unconfirmed_done_older_reply", "unconfirmed_done_torn_transcript")
        if stale_transcript:
            agent.append(pane, "user", f"Detached run: {record['run_id']}\nRun finished: private verification")
            agent.append(pane, "assistant", "I am checking the result.")
            clean = transcript.read_bytes()
            if order == "unconfirmed_done_torn_transcript":
                write_text_atomic(transcript, clean.decode() + '{"type":')
            before_stop = transcript.read_bytes()
            self.assertEqual(self.native_stop(row, done), 0)
            self.assertEqual(transcript.read_bytes(), before_stop)
            self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "active")
            self.assertIs(worker_lifecycle.read_json_object(path)["completion_pending"], True)
            self.assertEqual(self.inputs, inputs)
            write_text_atomic(transcript, clean.decode())
        agent.append(pane, "assistant", done)
        before_stop = transcript.read_bytes()
        self.assertEqual(self.native_stop(row, done), 0)
        self.assertEqual(transcript.read_bytes(), before_stop)

        self.assertEqual(reply.read_text().rstrip(), done)
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "completed")
        saved = worker_lifecycle.read_json_object(path)
        self.assertIs(saved["completion_pending"], False)
        self.assertEqual(saved["delivery"], uncertainty)
        self.assertNotIn("delivered_at", saved)
        self.assertEqual(self.inputs, inputs)
        if order != "unconfirmed_alert_before_done":
            self.assertNotIn("push_alert_attempted", saved)
        if order == "unconfirmed_done_before_alert":
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        if not stale_transcript:
            self.assertIs(worker_lifecycle.read_json_object(path).get("push_alert_attempted"), True)
        self.assertEqual(len(self.notices[notices:]), 1 if stale_transcript else 2, self.notices[notices:])
        self.assertEqual(sum("phase 40: done" in text for _, text in self.notices[notices:]), 1)
        self.assertEqual(sum("Result delivery is unconfirmed." in text for _, text in self.notices[notices:]),
                         0 if stale_transcript else 1)
        self.assertEqual(self.inputs, inputs)

    def check_reap_after_unconfirmed_alert(self, agent: test_worker.DispatchAgent, name: str, uncertainty: str) -> None:
        row = self.fixture.worker(f"unconfirmed-{name}", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        delivery = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent.append(pane, "user", delivery.line)
        record = self.record(row, f"unconfirmed-{name}")
        record.update(status="finished", pid=DEAD_PID, exit_code=0, pane_dispatch_id=dispatch,
                      finished_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                      delivery=uncertainty, completion_pending=True)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        inputs = list(self.inputs)

        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        saved = worker_lifecycle.read_json_object(path)
        self.assertIs(saved["push_alert_attempted"], True)
        self.assertIs(saved["completion_pending"], True)
        self.assertEqual(saved["delivery"], uncertainty)
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "active")
        self.assertEqual(self.inputs, inputs)

        done = f"DONE {dispatch}"
        agent.append(pane, "assistant", done)
        self.fixture.world.locations[pane]["agent_status"] = "done"
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "completed")
        self.assertEqual(reply.read_text().rstrip(), done)
        saved = worker_lifecycle.read_json_object(path)
        self.assertIs(saved["completion_pending"], False)
        self.assertEqual(saved["delivery"], uncertainty)
        self.assertNotIn("delivered_at", saved)
        self.assertEqual(self.inputs, inputs)
        alerts = [text for _, text in self.notices if f"Detached run {record['run_id']}. Result delivery is unconfirmed." in text]
        self.assertEqual(len(alerts), 1)

    def test_fixture_does_not_start_a_deferred_delivery_child(self) -> None:
        for fixture in (PaneRunDeliveryTests("runTest"), DetachedRunsTests("runTest")):
            with self.subTest(fixture=type(fixture).__name__), contextlib.ExitStack() as contexts:
                spawn = contexts.enter_context(patch.object(subprocess, "Popen", wraps=subprocess.Popen))
                case = set_up_fixture(contexts.callback, fixture)
                if isinstance(case, PaneRunDeliveryTests):
                    worker = case.fixture.worker()
                    run, identity = case.run_dir, worker.id
                    record = case.record(worker, "late-delivery")
                    path = Path(record["log"]).with_suffix(".json")
                    record.update(status="finished", pid=DEAD_PID, exit_code=0,
                                  delivery=detached_runs.WORKER_READINESS_PENDING)
                    write_text_atomic(path, json.dumps(record))
                else:
                    run, identity = case.session, case.worker_id
                    _ = case.finished_run("late-delivery", pid=DEAD_PID,
                                          delivery=detached_runs.WORKER_READINESS_PENDING)

                spawn.reset_mock()
                # Record a launch without starting a child if the fixture does not block it.
                spawn.return_value = SimpleNamespace(wait=lambda: 0)
                detached_runs.resume_pending_worker_results(run, identity)
                spawn.assert_not_called()

    def test_hook_recovers_done_after_a_result_from_an_earlier_pass(self) -> None:
        for delivery in ("confirmed", "running marker", "quoted in another dispatch", "later ordinary reply"):
            with self.subTest(delivery=delivery):
                case = PaneRunDeliveryTests("runTest")
                case.setUp()
                try:
                    case.check_earlier_result_reply(delivery)
                finally:
                    _ = case.doCleanups()

        for family in ("claude", "codex"):
            for pending in (True, False, None):
                for order in ("earlier_unconfirmed_then_later_done", "earlier_unconfirmed_then_later_result"):
                    with self.subTest(family=family, pending=pending, order=order):
                        self.check_earlier_uncertainty_during_native_stop(family, pending, order)

    def test_earlier_pass_receipt_cannot_prove_a_duplicate_result_reply(self) -> None:
        self.check_earlier_result_reply("later duplicate reply")

    def check_earlier_result_reply(self, result_case: str) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        row = self.fixture.worker("impl", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        confirmed = result_case in ("confirmed", "later ordinary reply", "later duplicate reply")
        original, _ = self.begin_pane_pass(row)
        record = self.record(row, "earlier-result")
        record["pane_dispatch_id"] = original
        if result_case != "running marker":
            record.update(status="finished", exit_code=0, finished_at=datetime.now(timezone.utc).isoformat())
        write_text_atomic(Path(record["log"]).with_suffix(".json"), json.dumps(record))
        dispatch = ""
        reply = self.fixture.root / "reply.txt"
        done = ""
        later = "The earlier check passed."

        def start_next_pass() -> None:
            nonlocal dispatch, reply, done
            dispatch, reply = self.begin_pane_pass(row)
            done = f"DONE {dispatch}"
            delivery = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
            prompt = (f"End your final reply with DONE {dispatch}."
                      if result_case == "quoted in another dispatch" else delivery.line)
            agent.append(pane, "user", prompt)
            agent.append(pane, "assistant", done)

        if confirmed:
            send_input = self.fixture.world.run

            def submit(*arguments: str, deadline: float = math.inf) -> str:
                if arguments[:3] == ("agent", "prompt", pane):
                    start_next_pass()
                return send_input(*arguments, deadline=deadline)

            with patch.object(self.fixture.world, "run", new=submit):
                self.assertEqual(detached_runs.deliver(record, detached_runs.CompletedCommand(0)),
                                 f"sent: worker {row.name} at {pane}")
            self.assertEqual(len(self.inputs), 1)
            self.inputs.clear()
        else:
            start_next_pass()
            message = "Detached run: earlier-result"
            if result_case != "running marker":
                message += "\n" + detached_runs.result_message(record, detached_runs.CompletedCommand(0))
                record["delivery"] = f"sent: worker {row.name} at {pane}"
                write_text_atomic(Path(record["log"]).with_suffix(".json"), json.dumps(record))
            if result_case == "quoted in another dispatch":
                message = 'Read the unchanged prompt file "other.txt". End your final reply with DONE other.\n' + message
            agent.append(pane, "user", message)
        agent.append(pane, "assistant", later)
        if result_case == "later ordinary reply":
            agent.append(pane, "user", "Check another file.")
            later = "I checked the file."
            agent.append(pane, "assistant", later)
        if result_case == "later duplicate reply":
            agent.append(pane, "user", "Detached run: earlier-result\n" + detached_runs.result_message(
                record, detached_runs.CompletedCommand(0)))
            later = "I replied to the duplicate."
            agent.append(pane, "assistant", later)
        self.fixture.world.locations[pane]["agent_status"] = "done"

        if result_case in ("running marker", "quoted in another dispatch", "later duplicate reply"):
            self.assertEqual(turn_end.handle(turn_end.WorkerEvent(str(row.current_session), reply=later)),
                             turn_end.TurnOutcome.IGNORED)
            self.assertFalse(reply.exists())
            self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "active")
            return
        self.assertEqual(turn_end.handle(turn_end.WorkerEvent(str(row.current_session), reply=later)),
                         turn_end.TurnOutcome.DONE)
        self.assertEqual(reply.read_text().rstrip(), done)
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "completed")
        self.assertEqual(self.inputs, [])

    def test_a_result_reply_requires_a_receipt_for_its_transcript_occurrence(self) -> None:
        for cause in ("earlier identical input", "ordinary user message", "later duplicate", "changed session",
                      "changed prefix", "interrupted receipt save"):
            with self.subTest(cause=cause):
                case = PaneRunDeliveryTests("runTest")
                case.setUp()
                try:
                    case.check_result_occurrence(cause)
                finally:
                    _ = case.doCleanups()

    def test_done_recovery_rejects_a_receipt_redirected_to_partial_result_input(self) -> None:
        self.check_result_occurrence("partial result input")

    def test_metadata_result_does_not_count_as_delivery(self) -> None:
        row = self.fixture.worker("metadata-result", family="claude")
        pane = "w1:p1"
        self.fixture.world.add(row, pane)
        record = self.record(row, "metadata-result")
        record.update(status="finished", exit_code=0, pane_dispatch_id="")
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        source = worker_admission.transcript_source(row, staff.ClaudeBackend())
        message = script_prompt(f"Detached run: {record['run_id']}\nThe command passed.")
        entry = {"type": "user", "isMeta": True, "message": {"role": "user", "content": message}}
        with source.open("a", encoding="utf-8") as stream:
            _ = stream.write(json.dumps(entry) + "\n")

        self.fixture.world.locations[pane]["agent_status"] = "working"
        result = detached_runs.CompletedCommand(0)
        self.assertEqual(detached_runs.deliver(record, result),
                         detached_runs.DEFERRED_WORKER_RESULT + "worker is working")
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved.get("delivery"), detached_runs.DEFERRED_WORKER_RESULT + "worker is working")
        self.assertNotIn("delivered_at", saved)
        self.assertEqual(self.inputs, [])
        self.assertEqual(self.notices, [])

        self.fixture.world.locations[pane]["agent_status"] = "idle"
        self.assertEqual(detached_runs.deliver(record, result), f"sent: worker {row.name} at {pane}")
        self.assertEqual(len(self.inputs), 1)
        saved = worker_lifecycle.read_json_object(path)
        evidence = detached_runs.read_worker_result_receipt(saved)
        assert isinstance(evidence, detached_runs.WorkerResultReceipt)
        self.assertTrue(send.worker_result_input_matches(row, staff.snapshot(), record["run_id"],
                                                          evidence.cursor, evidence.input_digest))
        write_text_atomic(source, source.read_text().replace(json.dumps(entry) + "\n", "", 1))
        self.assertFalse(send.worker_result_input_matches(row, staff.snapshot(), record["run_id"],
                                                           evidence.cursor, evidence.input_digest))

    def test_result_delivery_waits_for_the_worker_stage(self) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        row = self.fixture.worker("stage-pending", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        stage = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        progress_history.save_dispatch_delivery(self.run_dir, dispatch, replace(stage, completion_id=""))
        agent.append(pane, "user", stage.line)
        record = self.record(row, "stage-pending")
        record.update(status="finished", exit_code=0, pane_dispatch_id=dispatch,
                      finished_at=datetime.now(timezone.utc).isoformat())
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        self.assertEqual(detached_runs.deliver(record, detached_runs.CompletedCommand(0)),
                         detached_runs.DEFERRED_WORKER_RESULT + "the worker stage is unknown")
        self.assertEqual(self.inputs, [])
        self.assertNotIn("worker_result_receipt", worker_lifecycle.read_json_object(path))
        progress_history.save_dispatch_delivery(self.run_dir, dispatch, stage)
        self.assertEqual(detached_runs.deliver(record, detached_runs.CompletedCommand(0)),
                         f"sent: worker {row.name} at {pane}")

    def test_holder_delivery_waits_for_the_worker_stage(self) -> None:
        for state in ("stopped", "closed"):
            for drops_during_selection in (False, True):
                with self.subTest(state=state, drops_during_selection=drops_during_selection):
                    case = PaneRunDeliveryTests("runTest")
                    case.setUp()
                    try:
                        case.check_holder_delivery_stage(state, drops_during_selection=drops_during_selection)
                    finally:
                        _ = case.doCleanups()

    def prepare_holder_pass(self, state: str) -> tuple[staff.StaffRow, pass_recorder.DispatchDelivery,
                                                       detached_runs.RunRecord, Path]:
        agent = test_worker.DispatchAgent(self.fixture)
        row = self.fixture.worker("holder-stage", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        stage = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent.append(pane, "user", stage.line)
        if state == "stopped":
            _ = self.fixture.world.stop(row, self.fixture.world)
        else:
            self.fixture.world.remove_pane(pane)
        record = self.record(row, "holder-stage")
        record.update(status="finished", exit_code=0, pane_dispatch_id=dispatch,
                      finished_at=datetime.now(timezone.utc).isoformat())
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        return row, stage, record, path

    def check_holder_delivery_stage(self, state: str, *, drops_during_selection: bool) -> None:
        _row, stage, record, path = self.prepare_holder_pass(state)
        dispatch = stage.completion_id
        observe = worker_panes.observe

        def drop_stage() -> None:
            progress_history.save_dispatch_delivery(self.run_dir, dispatch, replace(stage, completion_id=""))

        def observe_and_drop(parent: staff.StaffId, membership: staff.StaffSnapshot) -> list[worker_panes.WorkerPane]:
            drop_stage()
            return observe(parent, membership)

        result = detached_runs.CompletedCommand(0)
        if drops_during_selection:
            with patch.object(worker_panes, "observe", new=observe_and_drop):
                status = detached_runs.deliver(record, result)
            expected = "the worker stage changed"
        else:
            drop_stage()
            status = detached_runs.deliver(record, result)
            expected = "the worker stage is unknown"
        self.assertEqual(status, detached_runs.DEFERRED_WORKER_RESULT + expected)
        self.assertEqual(self.inputs, [])
        self.assertEqual(self.notices, [])
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved.get("delivery"), status)
        self.assertNotIn("worker_result_receipt", saved)
        self.assertNotIn("delivered_at", saved)
        progress_history.save_dispatch_delivery(self.run_dir, dispatch, stage)
        self.assert_holder_result(record, "worker is stopped" if state == "stopped" else "worker pane is closed")

    def test_holder_delivery_locks_the_state_write_and_sends_after_unlock(self) -> None:
        row, _stage, record, path = self.prepare_holder_pass("closed")
        checks: list[str] = []

        def check_lock(label: str) -> None:
            with (worker_panes.worker_id_lock(row.id),
                  path.with_name(f".{path.stem}.delivery.lock").open("a") as lock):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            checks.append(label)

        def during_transport(options: send.Options, *, membership: staff.StaffSnapshot) -> send.Result:
            check_lock("transport")
            return self.holder_notice(options, membership=membership)

        def during_save(target: Path, text: str) -> None:
            if target == path and detached_runs.UNCONFIRMED_RESULT_PUSH in text:
                with self.assertRaises(BlockingIOError), worker_panes.worker_id_lock(row.id):
                    pass
                checks.append("checkpoint")
            write_text_atomic(target, text)

        with (patch.object(send, "_send", new=during_transport),
              patch.object(detached_runs, "write_text_atomic", new=during_save)):
            self.assert_holder_result(record, "worker pane is closed")
        self.assertEqual(checks, ["checkpoint", "transport"])
        with worker_panes.worker_id_lock(row.id):
            pass

    def test_fixed_ordinary_worker_message_propagates_herdr_construction_error(self) -> None:
        row = self.fixture.worker("fixed-message", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        membership = staff.snapshot()
        observed = worker_panes.observe(self.fixture.parent.id, membership)
        fixed = send.FixedStaffLookup(row.id, "worker")
        with (patch.object(worker_panes, "observe", return_value=observed),
              patch.object(herdr, "Herdr", side_effect=OSError("Herdr construction failed"))):
            with self.assertRaisesRegex(OSError, "Herdr construction failed"):
                _ = send.deliver_worker_text(row, membership, "Continue.", sender="fixture", timeout=1, selection=fixed)
            result = send.deliver_worker_text(row, membership, "Continue.", sender="fixture", timeout=1)
            self.assertEqual(result, send.Result("sent", "holder received the result"))
            result = send.deliver_worker_text(row, membership, "Continue.", sender="fixture", timeout=1,
                                             selection=fixed, receipt=send.WorkerResultSubmission())
            self.assertIsInstance(result, send.WorkerResultNotSubmitted)
        self.assertEqual(self.inputs, [])

    def check_result_occurrence(self, cause: str) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        row = self.fixture.worker("receipt", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        delivery = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent.append(pane, "user", delivery.line)
        record = self.record(row, "receipt-result")
        record.update(status="finished", exit_code=0, pane_dispatch_id=dispatch,
                      finished_at=datetime.now(timezone.utc).isoformat(), delivery="deferred: worker is working")
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        result = detached_runs.CompletedCommand(0)
        message = f"Detached run: {record['run_id']}\n" + detached_runs.result_message(record, result)
        done = f"DONE {dispatch}"
        later = "The check passed."
        send_input = self.fixture.world.run

        def accept_input(*arguments: str, deadline: float = math.inf) -> str:
            if arguments[:3] == ("agent", "prompt", pane):
                if cause == "earlier identical input":
                    return ""
                agent.append(pane, "assistant", done)
            return send_input(*arguments, deadline=deadline)

        def miss_earlier_input(*_args: object) -> bool:
            agent.append(pane, "user", message)
            return False

        def interrupt_save(target: Path, text: str) -> None:
            if target == path and f"sent: worker {row.name} at {pane}" in text:
                raise SystemExit("interrupted receipt save")
            write_text_atomic(target, text)

        def plain_prompt(_pane: str, text: str) -> str:
            return text

        def plain_envelope(text: str) -> str:
            return text

        if cause == "ordinary user message":
            agent.append(pane, "assistant", done)
            agent.append(pane, "user", message)
            self.assertEqual(detached_runs.deliver(record, result), f"already delivered: {record['run_id']}")
            self.assertEqual(self.inputs, [])
        else:
            # Use plain input so this probe exercises the occurrence checks in both versions.
            with (contextlib.ExitStack() as stack, patch.object(self.fixture.world, "run", new=accept_input),
                  patch.object(herdr, "_prepare_prompt", new=plain_prompt),
                  patch("scripts.lib.script_envelope.script_prompt", new=plain_envelope)):
                if cause == "earlier identical input":
                    _ = stack.enter_context(patch.object(detached_runs, "_result_received", new=miss_earlier_input))
                    self.assertTrue(detached_runs.deliver(record, result).startswith("unconfirmed: "))
                    self.assertNotIn("worker_result_receipt", worker_lifecycle.read_json_object(path))
                    self.assertEqual(self.inputs, [])
                    return
                if cause == "interrupted receipt save":
                    with (patch.object(detached_runs, "write_text_atomic", new=interrupt_save),
                          self.assertRaisesRegex(SystemExit, "interrupted receipt save")):
                        _ = detached_runs.deliver(record, result)
                    self.assertEqual(detached_runs.deliver(record, result), f"already delivered: {record['run_id']}")
                    self.assertNotIn("worker_result_receipt", worker_lifecycle.read_json_object(path))
                else:
                    self.assertEqual(detached_runs.deliver(record, result), f"sent: worker {row.name} at {pane}")
            self.assertEqual(len(self.inputs), 1)

        agent.append(pane, "assistant", later)
        backend = staff.backend(row)
        assert isinstance(backend, staff.CodexBackend)
        source = worker_admission.transcript_source(row, backend)
        if cause == "partial result input":
            agent.append(pane, "user", f"Detached run: {record['run_id']}\nPartial message.")
            _, cursor = list(worker_panes.transcript_record_cursors(
                worker_admission.transcript_records(source), worker_panes.transcript_stream(row, source)))[-1]
            saved = worker_lifecycle.read_json_object(path)
            fields = cast(dict[str, object], saved["worker_result_receipt"])
            if "cursor" in fields:
                fields["cursor"] = {"stream": cursor.stream, "position": cursor.position, "prefix": cursor.prefix}
            write_text_atomic(path, json.dumps(saved))
            later = "I read the partial input."
            agent.append(pane, "assistant", later)
        elif cause == "later duplicate":
            agent.append(pane, "user", message)
            later = "This is a reply to the duplicate."
            agent.append(pane, "assistant", later)
        elif cause == "changed prefix":
            first, separator, rest = source.read_text().partition("\n")
            prefix = cast(dict[str, object], json.loads(first))
            prefix["fixture_rewrite"] = True
            write_text_atomic(source, json.dumps(prefix) + separator + rest)
        elif cause == "changed session":
            transcript = source.read_text()
            self.fixture.world.remove_pane(pane)
            row = staff.update_current_session(row.current_session, staff.native_id(fixture_runtime_id("receipt-moved")))
            self.fixture.world.add(row, pane, family="codex")
            write_text_atomic(worker_admission.transcript_source(row, backend), transcript)
        self.fixture.world.locations[pane]["agent_status"] = "done"
        self.assertEqual(turn_end.handle(turn_end.WorkerEvent(str(row.current_session), reply=later)),
                         turn_end.TurnOutcome.IGNORED)
        self.assertFalse(reply.exists())
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "active")

    def test_definite_transport_refusal_cannot_confirm_unrelated_input(self) -> None:
        for refusal in (pane_reader.HerdrCommandNotStarted, pane_reader.AgentBlocked):
            with self.subTest(refusal=refusal.__name__):
                case = PaneRunDeliveryTests("runTest")
                case.setUp()
                try:
                    case.check_refused_result_input(refusal)
                finally:
                    _ = case.doCleanups()

    def check_refused_result_input(self, refusal: type[herdr_types.HerdrFailure]) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        row = self.fixture.worker("refused-receipt", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        record = self.record(row)
        record.update(status="finished", exit_code=0, pane_dispatch_id="")
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        run_command = self.fixture.world.run

        def deny_input(*arguments: str, deadline: float = math.inf) -> str:
            if arguments[:3] == ("agent", "prompt", pane):
                agent.append(pane, "user", arguments[3])
                raise refusal("the transport refused input")
            return run_command(*arguments, deadline=deadline)

        with patch.object(self.fixture.world, "run", new=deny_input):
            self.assertEqual(detached_runs.deliver(record, detached_runs.CompletedCommand(0)),
                             detached_runs.FAILED_WORKER_SUBMISSION + "the transport refused input")
        self.assertEqual(self.inputs, [])
        self.assertNotIn("worker_result_receipt", worker_lifecycle.read_json_object(path))

    def test_ambiguous_transport_requires_full_result_input(self) -> None:
        for arrival in ("full", "partial", "absent"):
            with self.subTest(arrival=arrival):
                case = PaneRunDeliveryTests("runTest")
                case.setUp()
                try:
                    case.check_ambiguous_result_input(arrival)
                finally:
                    _ = case.doCleanups()

    def check_ambiguous_result_input(self, arrival: str) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        row = self.fixture.worker("ambiguous-receipt", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        record = self.record(row)
        record.update(status="finished", exit_code=0, pane_dispatch_id="")
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        result = detached_runs.CompletedCommand(0)
        run_command = self.fixture.world.run
        attempts: list[str] = []

        def fail_after_launch(*arguments: str, deadline: float = math.inf) -> str:
            if arguments[:3] != ("agent", "prompt", pane):
                return run_command(*arguments, deadline=deadline)
            attempts.append(arguments[3])
            if arrival == "full":
                _ = run_command(*arguments, deadline=deadline)
            elif arrival == "partial":
                agent.append(pane, "user", "\n".join(arguments[3].splitlines()[:2]))
            # An I/O error can identify the executable even after launch.
            raise OSError(5, "transport I/O failed", self.fixture.world.binary)

        with patch.object(self.fixture.world, "run", new=fail_after_launch):
            delivery = detached_runs.deliver(record, result)
            if arrival == "full":
                self.assertEqual(delivery, f"sent: worker {row.name} at {pane}")
                self.assertIn("worker_result_receipt", worker_lifecycle.read_json_object(path))
                self.assertEqual(len(self.inputs), 1)
            else:
                self.assertTrue(delivery.startswith(detached_runs.UNCONFIRMED_WORKER_RESULT), delivery)
                self.assertEqual(detached_runs.deliver(record, result), delivery)
                self.assertNotIn("worker_result_receipt", worker_lifecycle.read_json_object(path))
            self.assertEqual(len(attempts), 1)

    def test_supervisor_keeps_the_worker_lock_through_the_receipt_save(self) -> None:
        for from_hook in (False, True):
            for step in ("before check", "before boundary", "during transport", "during confirmation", "during save"):
                with self.subTest(step=step, from_hook=from_hook):
                    case = PaneRunDeliveryTests("runTest")
                    case.setUp()
                    try:
                        case.check_result_stage_lock(step, from_hook=from_hook)
                    finally:
                        _ = case.doCleanups()

    def check_result_stage_lock(self, step: str, *, from_hook: bool) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        row = self.fixture.worker("stage-lock", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        stage = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent.append(pane, "user", stage.line)
        record = self.record(row)
        record.update(status="finished", exit_code=0, pane_dispatch_id=dispatch,
                      finished_at=datetime.now(timezone.utc).isoformat(), completion_pending=True,
                      delivery=detached_runs.BUSY_WORKER_RESULT)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        replacement = replace(stage, completion_id=f"{dispatch}-second-stage")
        changed: list[bool] = []

        def advance_stage() -> None:
            try:
                with worker_panes.worker_id_lock(row.id):
                    progress_history.save_dispatch_delivery(self.run_dir, dispatch, replacement)
            except BlockingIOError:
                changed.append(False)
            else:
                changed.append(True)

        stream_records = worker_admission.transcript_stream_records
        transport = self.fixture.world.run
        readiness = self.fixture.world.readiness

        def before_check(target: str) -> herdr.WorkerReadiness:
            if not changed:
                advance_stage()
            return readiness(target)

        reads = 0

        def read_transcript(stream: BinaryIO, *, offset: int = 0,
                            boundary: worker_admission.TranscriptRecordBoundary =
                                worker_admission.TranscriptRecordBoundary.ALL_RECORDS,
                            ) -> Generator[dict[str, object] | worker_admission.TornTranscriptRecord]:
            nonlocal reads
            if boundary is worker_admission.TranscriptRecordBoundary.COMPLETE_LINES_WITH_TAIL:
                reads += 1
                if (step == "before boundary" and reads == 1) or (step == "during confirmation" and reads == 2):
                    advance_stage()
            yield from stream_records(stream, offset=offset, boundary=boundary)

        def during_transport(*arguments: str, deadline: float = math.inf) -> str:
            if arguments[:3] == ("agent", "prompt", pane):
                with path.with_name(f".{path.stem}.delivery.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                advance_stage()
            return transport(*arguments, deadline=deadline)

        def during_save(target: Path, text: str) -> None:
            if target == path and "worker_result_receipt" in text:
                advance_stage()
            write_text_atomic(target, text)

        with contextlib.ExitStack() as stack:
            if step == "before check":
                _ = stack.enter_context(patch.object(self.fixture.world, "readiness", new=before_check))
            elif step in ("before boundary", "during confirmation"):
                _ = stack.enter_context(patch.object(worker_admission, "transcript_stream_records", new=read_transcript))
            elif step == "during transport":
                _ = stack.enter_context(patch.object(self.fixture.world, "run", new=during_transport))
            else:
                _ = stack.enter_context(patch.object(detached_runs, "write_text_atomic", new=during_save))
            if from_hook:
                self.assertIs(turn_end.run_finished(row.id, dispatch), detached_runs.CompletionReplay.RETRY)
            else:
                self.assertEqual(detached_runs.deliver(record, detached_runs.CompletedCommand(0)),
                                 f"sent: worker {row.name} at {pane}")
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], f"sent: worker {row.name} at {pane}")
        self.assertEqual(changed, [False])
        receipt = detached_runs.read_worker_result_receipt(saved)
        assert isinstance(receipt, detached_runs.WorkerResultReceipt)
        self.assertEqual(receipt.assignment, detached_runs.ResultSubmissionPass(dispatch, stage.completion_id))
        self.assertEqual(len(self.inputs), 1)

    def check_earlier_uncertainty_during_native_stop(
            self, family: Literal["claude", "codex"], pending: bool | None, order: str) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        row = self.fixture.worker(f"{order}-{family}-{pending}", family=family)
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family=family)
        original, _ = self.begin_pane_pass(row)
        uncertainty = (detached_runs.WORKER_INPUT_CHECKPOINT if family == "claude"
                       else detached_runs.UNCONFIRMED_RESULT_PUSH + "no receipt")
        earlier = self.record(row, f"{original}-a")
        earlier.update(status="finished", pid=DEAD_PID, exit_code=0, pane_dispatch_id=original,
                       finished_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"), delivery=uncertainty)
        if pending is not None:
            earlier["completion_pending"] = pending
        earlier_path = Path(earlier["log"]).with_suffix(".json")
        with detached_runs.record_lock(earlier_path):
            write_text_atomic(earlier_path, json.dumps(earlier))
        progress_history.complete_dispatch(self.run_dir, row.name, original)
        dispatch, reply = self.begin_pane_pass(row)
        delivery = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent.append(pane, "user", delivery.line)
        inputs = len(self.inputs)
        notices = len(self.notices)

        later_id = f"{original}-b"
        later_path = earlier_path.with_name(later_id + ".json")
        if order == "earlier_unconfirmed_then_later_result":
            later = self.record(row, later_id)
            later.update(status="finished", pid=DEAD_PID, exit_code=0, pane_dispatch_id=dispatch,
                         finished_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                         delivery="deferred: worker is working", completion_pending=True)
            with detached_runs.record_lock(later_path):
                write_text_atomic(later_path, json.dumps(later))
            continued = "I am waiting for the result."
            agent.append(pane, "assistant", continued)
            self.fixture.world.locations[pane]["agent_status"] = "done"
            self.assertEqual(self.native_stop(row, continued), 0)
            self.assertEqual(len(self.inputs), inputs + 1)
            (target, text), = self.inputs[inputs:]
            self.assertEqual(target, pane)
            self.assertIn(f"Detached run: {later['run_id']}", text)
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            self.assertEqual(len(self.inputs), inputs + 1)
            self.assertIs(worker_lifecycle.read_json_object(later_path).get("completion_pending"), True)

        done = f"DONE {dispatch}"
        agent.append(pane, "assistant", done)
        self.fixture.world.locations[pane]["agent_status"] = "done"
        if order == "earlier_unconfirmed_then_later_done" and pending is True:
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "active")
        self.assertEqual(self.native_stop(row, done), 0)
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "completed")
        self.assertEqual(reply.read_text().rstrip(), done)
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        if order == "earlier_unconfirmed_then_later_result":
            self.assertIs(worker_lifecycle.read_json_object(later_path).get("completion_pending"), False)
        saved = worker_lifecycle.read_json_object(earlier_path)
        self.assertEqual(saved["delivery"], uncertainty)
        self.assertNotIn("delivered_at", saved)
        if pending is None:
            self.assertNotIn("completion_pending", saved)
        else:
            self.assertIs(saved["completion_pending"], pending)
        self.assertEqual(len(self.inputs), inputs + int(order == "earlier_unconfirmed_then_later_result"))
        waiting = int(order == "earlier_unconfirmed_then_later_result")
        self.assertEqual(len(self.notices[notices:]), 2 + waiting)
        self.assertEqual(sum("waiting on run reply" in text for _, text in self.notices[notices:]), waiting)
        self.assertEqual(sum("phase 40: done" in text for _, text in self.notices[notices:]), 1)
        self.assertEqual(sum("Result delivery is unconfirmed." in text for _, text in self.notices[notices:]), 1)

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
                pid, _, arguments = self.fixture.world.foreground[pane]

                def caller_arguments(current: int) -> list[str]:
                    return arguments if current == pid else ["python"]

                with (patch.dict(os.environ, {"CODEX_THREAD_ID": row.current_session, "CLAUDE_CODE_SESSION_ID": ""}),
                      patch.object(pane_record, "process_parent", return_value=pid),
                      patch.object(pane_record, "process_arguments", side_effect=caller_arguments)):
                    stop_and_supervise(path, record, reason)

                (target, text), = self.inputs
                self.assertEqual(target, pane)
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
                path, reason, self_stop=True, signal_group=signal_group))
            signal_group.assert_called_once_with(detached_runs.CommandGroup(DEAD_PID, "private-start"), signal.SIGTERM)
        stopped = worker_lifecycle.read_json_object(path)
        self.assertEqual(stopped.get("stop_reason"), reason)
        self.assertIs(stopped.get("self_stop"), True)
        self.assertIs(stopped.get("stop_pass_requested"), True)
        self.assertTrue(path.with_suffix(detached_runs.PENDING_STOP_SUFFIX).exists())
        group_live = True

        def group_is_live(_group: int, **_options: object) -> bool:
            return group_live

        def finish_group(_seconds: float) -> None:
            nonlocal group_live
            running = worker_lifecycle.read_json_object(path)
            self.assertEqual((running.get("status"), running.get("exit_code")), ("running", 143))
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(detached_runs.main(["deliver", str(path)]), 1)
            self.assertIn("the command group has no confirmed end", errors.getvalue())
            self.assertEqual(self.inputs, [])
            self.assertEqual(self.notices, [])
            group_live = False

        with (patch.object(waiter_fixture, "run_command", return_value=143),
              patch.object(detached_runs, "_group_is_live", side_effect=group_is_live),
              patch.object(time, "sleep", side_effect=finish_group) as wait_for_group,
              patch.object(detached_runs, "scope_prefix", return_value=[])):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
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
              patch.object(detached_run_process, "supervises", return_value=True),
              patch.object(turn_end, "stop_pass", wraps=turn_end.stop_pass) as stop_pass):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(detached_runs.stop_command(path, reason))
            with self.subTest("saved owner stop"):
                stopped = detached_run_record.read_detached_record(path)
                self.assertEqual(stopped.get("stop_reason"), reason)
                self.assertIs(stopped.get("stop_pass_requested"), True)
                self.assertIs(stopped.get("self_stop"), True)
            with (patch.object(waiter_fixture, "run_command", return_value=143),
                  patch.object(detached_runs, "scope_prefix", return_value=[])):
                self.assertEqual(waiter_fixture.run_and_finish(path), 0)
            stop_pass.assert_not_called()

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
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
            (target, text), = self.inputs
            self.assertEqual(target, pane)
            self.assertIn("Result: PASS (exit 0)", text)
            self.assertNotIn("FAIL (cleanup", text)
            with (patch.object(waiter_fixture, "run_command", return_value=0),
                  patch.object(detached_runs, "scope_prefix", return_value=[])):
                self.assertEqual(waiter_fixture.run_and_finish(path), 0)
            term.assert_not_called()
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(self.notices, [])
        self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir), progress_history.ActiveDispatch)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["status"], "finished")
        self.assertNotIn("stop_reason", saved)
        self.assertNotIn("stop_pass_requested", saved)
        self.assertNotIn("scope_error", saved)

    def test_director_stop_releases_the_owning_pass_without_done(self) -> None:
        self.assert_committed_stop_cancels_owning_pass(interrupted=False)

    def test_stop_commit_survives_stopper_exit_after_signal(self) -> None:
        self.assert_committed_stop_cancels_owning_pass(interrupted=True)

    def assert_committed_stop_cancels_owning_pass(self, *, interrupted: bool) -> None:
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
            self.assertIs(pending.get("stop_pass_requested"), True)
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
        with (patch.object(process_stop, "_term_slice", side_effect=finish_scope),
              patch.object(detached_runs, "_stop_caller_is_owner", return_value=False)):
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
        self.assertIs(saved.get("stop_pass_requested"), True)
        self.assertTrue(process_stop.slice_has_ended(identity))
        self.assertNotIn("self_stop", saved)
        if interrupted:
            self.assertTrue(saved.get("finished_at"))
            self.assertIn("Result: STOPPED (no exit status)", detached_runs.result_text(
                saved, detached_runs.command_result(saved)))
        else:
            saved["exit_code"] = 143
            write_text_atomic(path, json.dumps(saved))
        self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
        self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir), progress_history.NoActiveDispatch)
        passed = worker_panes.worker_pass(row, self.run_dir)
        self.assertEqual(passed.get("status"), "canceled")
        completion = progress_history.hook_completion(passed)
        self.assertIsInstance(completion, progress_history.HookCompletion)
        assert isinstance(completion, progress_history.HookCompletion)
        self.assertEqual((completion.outcome, completion.details, completion.reply_file), ("stopped", (reason,), ""))
        self.assertTrue(completion.pane_closed)
        self.assertEqual(self.fixture.world.closed[-1], ("w1:p1", "terminal-w1:p1"))
        member = staff.snapshot().by_id(row.id)
        assert member is not None
        self.assertEqual(member.current_session, row.current_session)
        self.assertEqual(worker_panes.worker_dispatch_state(row, self.run_dir), worker_panes.ReleasedWorkerPass.ENDED)
        worker_name = staff.WorkerName.parse(row.name)
        self.assertEqual(worker.select_worker(self.fixture.parent.id, "impl", staff.snapshot()), worker_name)
        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(worker.answer(self.fixture.parent.id, worker_name, "Private answer."),
                             worker.ExitCode.REFUSED)
        self.assertIn("no active pass", error.getvalue())
        self.assertEqual(turn_end.handle(turn_end.WorkerEvent(str(row.current_session), reply=f"DONE {dispatch}")),
                         turn_end.TurnOutcome.STOPPED)
        self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
        final_record = path.read_bytes()
        self.assertFalse(detached_runs.stop_command(path, reason))
        self.assertEqual(path.read_bytes(), final_record)
        self.assertFalse(reply.exists())
        self.assertEqual(self.inputs, [])
        self.assertEqual(len(self.notices), 1)
        self.assertIn(f"{row.name}: phase 40: stopped", self.notices[0][1])
        self.assertIn(reason, self.notices[0][1])

    def test_explicit_stop_keeps_a_pass_when_ownership_or_end_is_unproved(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        original = (self.run_dir / unit_runs.STATE_FILE).read_bytes()
        cases = (
            ("no pane pass", "", False, ""),
            ("different pass", "older-pass", False, "the linked pane pass is no longer current"),
            ("live group", dispatch, True, "the command group has no confirmed end"),
        )
        for run_id, linked, live, diagnostic in cases:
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
                    self.assertEqual(detached_runs.main(["deliver", str(path)]), 1 if live else 0)
                if diagnostic:
                    self.assertIn(diagnostic, error.getvalue())
                else:
                    self.assertEqual(error.getvalue(), "")
                self.assertEqual((self.run_dir / unit_runs.STATE_FILE).read_bytes(), original)
                self.assertFalse(reply.exists())
        self.assertEqual(len(self.inputs), 1)
        self.assertIn("Detached run: no-pane-pass", self.inputs[0][1])
        self.assertEqual(self.notices, [])

    def create_stopped_run(self, row: staff.StaffRow, dispatch: str) -> Path:
        record = self.record(row)
        record.update(pid=DEAD_PID, command_group=DEAD_PID, exit_code=143, stop_pass_requested=True,
                      stop_reason="Private stop.", pane_dispatch_id=dispatch)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        return path

    def test_canceled_pass_recovers_late_done_after_a_result_from_an_earlier_pass(self) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        row = self.fixture.worker("impl", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        line = f'Read the unchanged prompt file "private.txt". End your final reply with DONE {dispatch}.'
        progress_history.save_dispatch_delivery(self.run_dir, dispatch,
            progress_history.DispatchDelivery(line, dispatch, str(reply)))
        agent.append(pane, "user", line)
        self.fixture.world.locations[pane]["agent_status"] = "working"
        path = self.create_stopped_run(row, dispatch)
        with patch.object(detached_runs, "_group_is_live", return_value=False):
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir).get("status"), "canceled")

        record = self.record(row, "earlier-result")
        record.update(status="finished", pane_dispatch_id="earlier-pass",
                      delivery=f"sent: worker {row.name} at {pane}")
        write_text_atomic(Path(record["log"]).with_suffix(".json"), json.dumps(record))
        done = f"DONE {dispatch}"
        agent.append(pane, "assistant", done)
        agent.append(pane, "user", "Detached run: earlier-result")
        agent.append(pane, "assistant", "The earlier check passed.")
        self.fixture.world.locations[pane]["agent_status"] = "done"

        fallback_line = "An earlier version of the assignment prompt."
        receipt = progress_history.StoppedPassReceipt(dispatch, fallback_line, dispatch, str(reply))
        self.assertEqual(worker.dispatch_receipt(row, fallback_line, dispatch, run=self.run_dir, pane_pass=receipt),
                         worker.DispatchComplete(done))
        self.assertIs(turn_end.run_finished(row.id), detached_runs.CompletionReplay.HANDLED)
        self.assertEqual(reply.with_name(f"reply_late_{dispatch}.txt").read_text().rstrip(), done)

    def test_stop_and_turn_hook_keep_one_outcome_for_verified_done(self) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        agent.pane_commands(self)
        cases = ((True, ""), (False, ""), (False, "new prompt"), (False, "new DONE"), (False, "detached result"),
                 (False, "slot cleared"), (False, "slot cleared with damaged ledger"),
                 (False, "slot cleared with broken dispatch link"),
                 (False, "assign after result"), (False, "retry after result"), (False, "retry after reassignment"),
                 (False, "assign during retry"), (False, "restore with pending reply"), (True, "early DONE"))
        for before_stop, later in cases:
            with self.subTest(before_stop=before_stop, later=later):
                agent.notices.clear()
                row = self.fixture.worker("impl", family="codex")
                pane = "w1:p1"
                self.fixture.world.add(row, pane, family="codex")
                dispatch, reply = self.begin_pane_pass(row)
                reply.unlink(missing_ok=True)
                delivery = pass_recorder.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
                result = f"The work is complete.\nDONE {dispatch}"
                agent.append(pane, "user", delivery.line)
                path = self.create_stopped_run(row, dispatch)
                if before_stop:
                    if later != "early DONE":
                        finished = worker_lifecycle.read_json_object(path)
                        finished["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
                        write_text_atomic(path, json.dumps(finished))
                    agent.append(pane, "assistant", result)
                    self.fixture.world.locations[pane]["agent_status"] = "done"
                else:
                    self.fixture.world.locations[pane]["agent_status"] = "working"
                if later == "early DONE":
                    self.fixture.world.locations[pane]["agent_status"] = "working"
                    with (patch.object(detached_runs, "_group_is_live", return_value=False),
                          patch.object(send, "deliver_worker_text",
                                       return_value=send.Result("retry", "worker is working")) as submit,
                          contextlib.redirect_stderr(io.StringIO())):
                        self.assertEqual(detached_runs.main(["deliver", str(path)]), 1)
                    submit.assert_called_once()
                    self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "active")
                    self.assertFalse(reply.exists())
                    self.assertEqual(agent.notices, [])
                    self.assertIn(pane, self.fixture.world.locations)
                    self.assertIs(worker_lifecycle.read_json_object(path).get("completion_pending"), True)
                    with self.subTest(delivery="early DONE after holder fallback"):
                        self.fixture.world.locations[pane]["agent_status"] = "blocked"
                        finished = cast(detached_runs.RunRecord, json.loads(path.read_text()))
                        self.assertEqual(detached_runs.deliver(finished, detached_runs.CompletedCommand(143)),
                                         "sent: private director")
                        self.assertIn(f"Detached run: {finished['run_id']}", agent.notices[-1])
                        self.fixture.world.locations[pane]["agent_status"] = "done"
                        event = turn_end.WorkerEvent(str(row.current_session), reply=result)
                        self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.WAITING_ON_REPLY)
                        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "active")
                        self.assertFalse(reply.exists())
                        self.assertIn(pane, self.fixture.world.locations)
                        final = f"The stopped run has ended.\nDONE {dispatch}"
                        agent.append(pane, "assistant", final)
                        final_event = turn_end.WorkerEvent(str(row.current_session), reply=final)
                        self.assertEqual(turn_end.handle(final_event), turn_end.TurnOutcome.DONE)
                        self.assertEqual(reply.read_text().rstrip(), final)
                        self.assertIs(worker_lifecycle.read_json_object(path).get("completion_pending"), False)
                    continue
                with patch.object(detached_runs, "_group_is_live", return_value=False):
                    self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
                if not before_stop:
                    self.fixture.world.locations[pane]["agent_status"] = "done"
                    agent.append(pane, "assistant", result)
                    late_reply = reply.with_name(f"reply_late_{dispatch}.txt")
                    if later in ("slot cleared", "slot cleared with damaged ledger",
                                 "slot cleared with broken dispatch link"):
                        passed = worker_panes.worker_pass(row, self.run_dir)
                        state = unit_runs.read_run_fields(self.run_dir)
                        state["finishing_passes"] = {dispatch: passed}
                        state["pass"] = {}
                        write_text_atomic(self.run_dir / unit_runs.STATE_FILE, json.dumps(state))
                        self.fixture.world.locations[pane]["agent_status"] = "done"
                        if later != "slot cleared":
                            newer = self.run_dir.with_name("later-dispatch")
                            newest_state = newer / unit_runs.STATE_FILE
                            if later == "slot cleared with damaged ledger":
                                newer.mkdir()
                                ledger = newer / "events.jsonl"
                                write_text_atomic(newest_state, json.dumps({
                                    unit_runs.OWNER_FIELD: self.fixture.parent.id, "history_file": str(ledger),
                                }))
                                _ = ledger.write_text("{an incomplete dispatch\n")
                                damaged = newest_state
                            else:
                                link = staff.record_path().parent / "dispatches" / row.id
                                link.unlink()
                                link.symlink_to(newest_state)
                                damaged = link
                            try:
                                self.assertEqual(turn_end.recover_stopped_in_run(self.run_dir, row.id),
                                                 worker.CompletionRecovery.PENDING_CLOSE)
                                self.assertIn(pane, self.fixture.world.locations)
                                self.assertFalse(late_reply.exists())
                            finally:
                                damaged.unlink()
                            continue
                        self.assertEqual(turn_end.recover_stopped_in_run(self.run_dir, row.id),
                                         worker.CompletionRecovery.RECOVERED)
                        self.assertNotIn(pane, self.fixture.world.locations)
                        self.assertEqual(late_reply.read_text().rstrip(), result)
                        saved = progress_history.hook_completion(progress_history.pass_for_finalization(self.run_dir, dispatch))
                        assert isinstance(saved, progress_history.HookCompletion)
                        self.assertTrue(saved.finished)
                        continue
                    if later in ("detached result", "assign after result", "restore with pending reply"):
                        write_text_atomic(late_reply, result)
                        finished = self.record(row, "late-result")
                        finished.update(status="finished", exit_code=0, pane_dispatch_id=dispatch,
                                        delivery=f"sent: worker {row.name} at {pane}")
                        write_text_atomic(Path(finished["log"]).with_suffix(".json"), json.dumps(finished))
                        agent.append(pane, "user", "Detached run: late-result")
                        if later == "restore with pending reply":
                            with contextlib.redirect_stderr(io.StringIO()) as errors, contextlib.redirect_stdout(io.StringIO()):
                                self.assertEqual(worker.restore(self.fixture.parent.id), worker.ExitCode.OK, errors.getvalue())
                            self.assertEqual(errors.getvalue(), "")
                            self.assertNotIn(pane, self.fixture.world.locations)
                            self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "canceled")
                            member = staff.by_id(row.id)
                            assert member is not None
                            self.assertEqual(member.current_session, row.current_session)
                            continue
                        self.fixture.world.locations[pane]["agent_status"] = "working"
                        with contextlib.redirect_stderr(io.StringIO()) as errors, contextlib.redirect_stdout(io.StringIO()):
                            self.assertEqual(worker.restore(self.fixture.parent.id), worker.ExitCode.UNCERTAIN)
                        self.assertEqual(errors.getvalue().splitlines(),
                                         ["impl: a detached run result awaits a matching DONE"])
                        self.assertIn(pane, self.fixture.world.locations)
                        self.fixture.world.locations[pane]["agent_status"] = "done"
                        if later == "assign after result":
                            prompt = reply.with_name("replacement-assignment.txt")
                            write_text_atomic(prompt, "Start the replacement pass.")
                            policy = worker_panes.launch_policy("impl")
                            pid, family, _ = self.fixture.world.foreground[pane]
                            self.fixture.world.foreground[pane] = (pid, family, [
                                family, *worker_panes.launch_arguments(policy, row.current_session, self.fixture.root)])
                            self.fixture.world.processes[pid].environment["CODEX_HOME"] = os.environ["CODEX_HOME"]
                            key = work_name.legacy_work_name(self.fixture.parent.current_session, "40")
                            directory = self.run_dir / "phases/40"
                            directory.mkdir(parents=True, exist_ok=True)
                            write_text_atomic(directory / work_name.WORK_NAME_FILE, key)
                            self.fixture.world.processes[pid].environment[pane_launch.BERTH_SESSION_ENV] = key
                            config = self.fixture.root / "conf/direct.conf"
                            write_text_atomic(config, config.read_text() + "# range: 1..600\nworker_settle_seconds=1\n")
                            launches = len(self.fixture.world.launches)
                            with (patch.object(subprocess, "run", side_effect=agent.run),
                                  contextlib.redirect_stderr(io.StringIO()) as errors):
                                self.assertIs(worker.dispatch(self.fixture.parent.id, staff.WorkerName.parse(row.name),
                                    "impl", prompt, session_dir=self.run_dir, slot=row.name, phase="40", kind="impl",
                                    launcher_command=["replacement-launcher"]), worker.DispatchSubmission.SUBMITTED,
                                    errors.getvalue())
                            self.assertEqual(errors.getvalue(), "")
                            self.assertEqual(len(self.fixture.world.launches), launches)
                            self.assertEqual(agent.submitted[-1][0], pane)
                            replacement = worker_panes.worker_pass(row, self.run_dir)
                            self.assertNotEqual(replacement.get("instance_id"), dispatch)
                            self.assertEqual(replacement.get("status"), "active")
                            continue
                        agent.append(pane, "assistant", result)

                    lock = worker_panes.worker_lock
                    locks = 0
                    latest = f"The final check passed.\nDONE {dispatch}"

                    def lock_after_notice(parent: staff.StaffId, name: staff.WorkerName, *, blocking: bool = False
                                          ) -> contextlib.AbstractContextManager[worker_panes.WorkerLockHold | worker_panes.Kept]:
                        nonlocal locks
                        locks += 1
                        if locks == 2:
                            self.assertTrue(pass_notices.is_settled(self.run_dir, dispatch, "stopped"))
                            if later == "new prompt":
                                agent.append(pane, "user", "Check another file.")
                                self.fixture.world.locations[pane]["agent_status"] = "working"
                            else:
                                self.assertEqual(late_reply.read_text().rstrip(), result)
                                agent.append(pane, "assistant", latest)
                        return lock(parent, name, blocking=blocking)

                    event = turn_end.WorkerEvent(str(row.current_session), reply=result)
                    closed_before = len(self.fixture.world.closed)
                    if later in ("retry after result", "retry after reassignment", "assign during retry"):
                        self.check_stopped_diagnostic_retry(agent, row, pane, dispatch, event,
                                                            reassign=later == "retry after reassignment",
                                                            assign_during_retry=later == "assign during retry")
                        continue
                    with contextlib.ExitStack() as stack:
                        errors = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                        if later in ("new prompt", "new DONE"):
                            _ = stack.enter_context(patch.object(worker_panes, "worker_lock", side_effect=lock_after_notice))
                        self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.STOPPED)
                    if later == "new prompt":
                        self.assertEqual(errors.getvalue().splitlines(), ["impl: kept pane: agent state is working"])
                        self.assertEqual(self.stopped_diagnostics(dispatch),
                                         {"impl: kept pane: agent state is working": True})
                        self.assertEqual(agent.notices[1], "impl: kept pane: agent state is working")
                        self.assertEqual(agent.notice_senders[-1], send.CodexSender(str(row.current_session)))
                        self.assertIn(pane, self.fixture.world.locations)
                        self.assertEqual(len(self.fixture.world.closed), closed_before)
                        agent.append(pane, "assistant", result)
                        self.fixture.world.locations[pane]["agent_status"] = "done"
                        self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.STOPPED)
                    if later == "new DONE":
                        self.assertEqual(errors.getvalue(), "")
                        result = latest
                    self.assertEqual(len(self.fixture.world.closed), closed_before + 1)
                passed = worker_panes.worker_pass(row, self.run_dir)
                outcome = "done" if before_stop else "stopped"
                self.assertEqual(passed.get("status"), "completed" if before_stop else "canceled")
                completion = progress_history.hook_completion(passed)
                assert isinstance(completion, progress_history.HookCompletion)
                self.assertEqual(completion.outcome, outcome)
                reply_path = reply if before_stop else reply.with_name(f"reply_late_{dispatch}.txt")
                self.assertEqual(reply_path.read_text().rstrip(), result)
                self.assertEqual(reply.exists(), before_stop)
                notice_count = 2 if later == "new prompt" else 1
                self.assertEqual(len(agent.notices), notice_count)
                self.assertIn(f"phase 40: {outcome}", agent.notices[0])
                if not before_stop:
                    self.assertEqual(completion.reply_file, str(reply_path))
                    self.assertTrue(completion.pane_closed)
                    self.assertNotIn(pane, self.fixture.world.locations)
                    saved_reply = reply_path.read_bytes()
                    with patch.object(worker, "save_reply", wraps=worker.save_reply) as save:
                        self.assertEqual(turn_end.handle(turn_end.WorkerEvent(str(row.current_session), reply=result)),
                                         turn_end.TurnOutcome.STOPPED)
                        save.assert_not_called()
                    self.assertEqual(len(agent.notices), notice_count)
                    self.assertEqual(reply_path.read_bytes(), saved_reply)

    def stopped_diagnostics(self, dispatch: str) -> dict[str, bool]:
        record = pass_notices.read(self.run_dir, dispatch)
        assert record is not None
        return {notice.text: notice.settled for notice in record.notices.values()
                if notice.kind == pass_notices.NoticeKind.DIAGNOSTIC}

    def check_stopped_diagnostic_retry(self, agent: test_worker.DispatchAgent, row: staff.StaffRow,
                                       pane: str, dispatch: str, event: turn_end.WorkerEvent,
                                       *, reassign: bool, assign_during_retry: bool = False) -> None:
        message = "impl: kept pane: agent state is working"
        self.fixture.world.locations[pane]["agent_status"] = "working"
        deliver = send.send

        def fail_diagnostic(options: send.Options) -> send.Result:
            if send.body_text(options) == message:
                return send.Result("failed", "private diagnostic send failed")
            return deliver(options)

        with (patch.object(send, "send", side_effect=fail_diagnostic),
              contextlib.redirect_stderr(io.StringIO()),
              self.assertRaisesRegex(ValueError, "private diagnostic send failed")):
            _ = turn_end.handle(event)
        self.assertEqual(self.stopped_diagnostics(dispatch), {message: False})
        self.assertEqual(len(agent.notices), 1)
        self.assertIn("phase 40: stopped", agent.notices[0])

        if reassign:
            prompt = self.fixture.root / "diagnostic-replacement.txt"
            write_text_atomic(prompt, "Start the replacement pass.")
            replacement = progress_history.begin_dispatch(
                self.run_dir, slot=row.name, phase="40", role="impl", worker_name=row.name, worker_id=row.id,
                launcher_command=["replacement-launcher"], prompt=prompt, kind="impl", lens="")
            active = progress_history.active_dispatch(row.id, self.run_dir)
            assert isinstance(active, progress_history.ActiveDispatch)
            self.assertEqual(active.instance_id, replacement)
        else:
            finished = self.record(row, "diagnostic-result")
            finished.update(status="finished", exit_code=0, pane_dispatch_id=dispatch,
                            delivery=f"sent: worker {row.name} at {pane}")
            write_text_atomic(Path(finished["log"]).with_suffix(".json"), json.dumps(finished))
            agent.append(pane, "user", "Detached run: diagnostic-result")

        if assign_during_retry:
            self.fixture.world.locations[pane]["agent_status"] = "idle"
            prompt = self.fixture.root / "assign-during-retry.txt"
            write_text_atomic(prompt, "Start the replacement pass.")
            policy = worker_panes.launch_policy("impl")
            pid, family, _ = self.fixture.world.foreground[pane]
            self.fixture.world.foreground[pane] = (pid, family, [
                family, *worker_panes.launch_arguments(policy, row.current_session, self.fixture.root)])
            self.fixture.world.processes[pid].environment["CODEX_HOME"] = os.environ["CODEX_HOME"]
            config = self.fixture.root / "conf/direct.conf"
            write_text_atomic(config, config.read_text() + "# range: 1..600\nworker_settle_seconds=1\n")

            def assign_before_delivery(options: send.Options) -> send.Result:
                if send.body_text(options) == message:
                    with (patch.object(subprocess, "run", side_effect=agent.run),
                          contextlib.redirect_stderr(io.StringIO()) as errors):
                        self.assertIs(worker.dispatch(self.fixture.parent.id, staff.WorkerName.parse(row.name),
                            "impl", prompt, session_dir=self.run_dir, slot=row.name, phase="40", kind="impl",
                            launcher_command=["replacement-launcher"]), worker.DispatchSubmission.SUBMITTED,
                            errors.getvalue())
                return deliver(options)

            with patch.object(send, "send", side_effect=assign_before_delivery):
                self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.STOPPED)
                self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.IGNORED)
            self.assertEqual(self.stopped_diagnostics(dispatch), {message: True})
            self.assertEqual(agent.notices[1:], [message])
            self.assertEqual(agent.submitted[-1][0], pane)
            passed = worker_panes.worker_pass(row, self.run_dir)
            self.assertNotEqual(passed.get("instance_id"), dispatch)
            self.assertEqual(passed.get("status"), "active")
            return

        before = (self.run_dir / unit_runs.STATE_FILE).read_bytes()
        self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.STOPPED)
        self.assertEqual(self.stopped_diagnostics(dispatch), {message: True})
        self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.STOPPED)
        self.assertEqual(agent.notices[1:], [message])
        self.assertIn(pane, self.fixture.world.locations)
        self.assertEqual((self.run_dir / unit_runs.STATE_FILE).read_bytes(), before)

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
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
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
                    self.assertIsNone(staff.by_id(identity))
            self.assertIn("private diagnostic send failed", errors.getvalue())
            self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {message: False})
            saved = progress_history.hook_completion(progress_history.pass_for_finalization(self.run_dir, case.dispatch))
            assert isinstance(saved, progress_history.HookCompletion)
            self.assertTrue(saved.finished)
            self.assertEqual(attempts, [message])
            if end_worker:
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
                elif retry == "detached":
                    self.assertEqual(detached_runs.main(["deliver", str(case.detached_record)]), 0)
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

    def test_detached_delivery_retries_diagnostics_after_retirement(self) -> None:
        self.check_diagnostic_retry_after_close(end_worker=True, retry="detached")

    def test_restore_delivers_the_diagnostic_after_detached_completion_closes_the_run(self) -> None:
        case = self.stopped_diagnostic_fixture(end_worker=True)
        parent = self.fixture.parent
        passed = progress_history.pass_for_finalization(self.run_dir, case.dispatch)
        delivery = progress_history.dispatch_delivery(passed)
        progress_history.save_dispatch_delivery(self.run_dir, case.dispatch,
            replace(delivery, actions=replace(delivery.actions, finish_run=True)))
        saved = worker_lifecycle.read_json_object(case.detached_record)
        self.assertEqual(saved["delivery"], "finished: the pane pass stopped")
        saved["completion_pending"] = True
        write_text_atomic(case.detached_record, json.dumps(saved))
        message = "detached run cleanup failed for impl: private cleanup failure"
        deliver = send.send

        def unavailable(options: send.Options) -> send.Result:
            if send.body_text(options) == message:
                return send.Result("failed", "private diagnostic send failed")
            return deliver(options)

        with (patch.object(send, "send", side_effect=unavailable),
              patch.object(detached_runs, "prune_finished", side_effect=OSError("private cleanup failure")),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            self.assertTrue(unit_runs.terminal_run(unit_runs.read_run_fields(self.run_dir)))
            self.assertIs(progress_history.end_run(self.run_dir, progress_history.RetryRunEnd.RECOVER),
                          progress_history.RunEndSettled.CLOSED)
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertIn("private diagnostic send failed", errors.getvalue())
        self.assertIsNone(staff.by_id(case.row.id))
        self.assertIsNone(unit_runs.open_run(str(parent.current_session)))
        self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics)[message], False)
        self.assertIs(worker_lifecycle.read_json_object(case.detached_record)["completion_pending"], True)

        _ = detached_runs.prune_finished(case.detached_record.parent)

        self.assertTrue(case.detached_record.is_file())
        self.assertEqual(worker.restore(parent.id), worker.ExitCode.OK)
        self.assertEqual(worker.restore(parent.id), worker.ExitCode.OK)
        self.assertIs(worker_lifecycle.read_json_object(case.detached_record)["completion_pending"], False)
        self.assertIs(self.saved_diagnostics(case.dispatch, case.diagnostics)[message], True)
        self.assertEqual(case.agent.notices.count(message), 1)

    def test_ordinary_completion_keeps_diagnostics_from_the_stopped_pass(self) -> None:
        case = self.stopped_diagnostic_fixture(end_worker=True)
        record = self.record(case.row, "ordinary-result")
        record.update(status="finished", exit_code=0, pid=DEAD_PID, completion_pending=True,
                      pane_dispatch_id=case.dispatch, delivery=f"sent: worker {case.row.name} at {case.pane}")
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        path.with_suffix(".record.lock").touch()
        case.agent.append(case.pane, "user", "Detached run: ordinary-result")
        case.agent.append(case.pane, "assistant", f"The check passed.\nDONE {case.dispatch}")
        message = "detached run cleanup failed for impl: private cleanup failure"
        deliver = send.send

        def unavailable(options: send.Options) -> send.Result:
            if send.body_text(options) == message:
                return send.Result("failed", "private diagnostic send failed")
            return deliver(options)

        with (patch.object(send, "send", side_effect=unavailable),
              patch.object(detached_runs, "prune_finished", side_effect=OSError("private cleanup failure")),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])

        self.assertIsNone(staff.by_id(case.row.id), errors.getvalue())
        self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {message: False})
        self.assertIs(worker_lifecycle.read_json_object(path)["completion_pending"], True)
        _ = detached_runs.prune_finished(path.parent)
        self.assertTrue(path.is_file())

        self.assertEqual(worker.restore(self.fixture.parent.id), worker.ExitCode.OK)

        self.assertIs(worker_lifecycle.read_json_object(path)["completion_pending"], False)
        self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {message: True})
        self.assertEqual(case.agent.notices[1:], [message])

    def test_finished_stop_preserves_an_unreadable_diagnostic_for_restore(self) -> None:
        case = self.stopped_diagnostic_fixture(end_worker=True)
        parent = self.fixture.parent
        with patch.object(detached_runs, "prune_finished", return_value=[]):
            self.assertIs(turn_end.recover_stopped_in_run(self.run_dir, case.row.id),
                          worker.CompletionRecovery.RECOVERED)
        self.assertIsNone(staff.by_id(case.row.id))
        self.assertIs(progress_history.end_run(self.run_dir, progress_history.RunEndRequested("stopped")),
                      progress_history.RunEndSettled.CLOSED)
        self.assertIsNone(unit_runs.open_run(str(parent.current_session)))
        self.assertEqual(detached_runs.main(["deliver", str(case.detached_record)]), 0)
        self.assertIs(worker_lifecycle.read_json_object(case.detached_record)["completion_pending"], False)
        write_text_atomic(case.diagnostics, "{")

        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(detached_runs.main(["deliver", str(case.detached_record)]), 1)
            self.assertIs(worker_lifecycle.read_json_object(case.detached_record)["completion_pending"], True)
            self.assertEqual(worker.restore(parent.id), worker.ExitCode.OK)

        self.assertIn("close diagnostic retry failed", errors.getvalue())
        self.assertIs(worker_lifecycle.read_json_object(case.detached_record)["completion_pending"], True)
        self.assertEqual(detached_runs.prune_finished(case.detached_record.parent), [])
        message = "Pending diagnostic."
        write_text_atomic(case.diagnostics, json.dumps({message: False}))
        self.assertEqual(worker.restore(parent.id), worker.ExitCode.OK)
        self.assertEqual(worker.restore(parent.id), worker.ExitCode.OK)
        self.assertIs(worker_lifecycle.read_json_object(case.detached_record)["completion_pending"], False)
        self.assertEqual(self.saved_diagnostics(case.dispatch, case.diagnostics), {message: True})
        self.assertEqual(case.agent.notices[1:], [message])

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
              contextlib.redirect_stderr(io.StringIO())):
            _ = detached_runs.main(["deliver", str(case.detached_record)])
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
            if not late_replies:
                # The stop notice send holds the delivery lock, so the late reply only stages its text here.
                with patch.object(pass_notices, "_deliver"):
                    late_replies.append(self.late_done(case))
            return result

        with (patch.object(send, "send", side_effect=stage_late_reply),
              patch.object(detached_runs, "_group_is_live", return_value=False)):
            self.assertEqual(detached_runs.main(["deliver", str(case.detached_record)]), 1)
        late_reply, = late_replies
        self.assertEqual(len(case.agent.notices), 1)
        self.assertFalse(pass_notices.is_settled(self.run_dir, case.dispatch, "stopped"))
        self.assertIs(worker_lifecycle.read_json_object(case.detached_record)["completion_pending"], True)
        self.assertEqual(detached_runs.main(["deliver", str(case.detached_record)]), 0)
        self.assert_stop_notices(case, late_reply)

    def test_a_late_reply_after_a_stop_notice_crash_reaches_the_director_through_retry(self) -> None:
        case = self.stopped_pane_pass()
        deliver = send.send

        def accept(options: send.Options) -> send.Result:
            result = deliver(options)
            assert options.key is not None
            message = send.Message(send.staff_queue_key(self.fixture.parent.id), case.row.name, "", "", options.key)
            send.record_acceptance(message, send.now())
            return result

        _ = self.enterContext(patch.object(send, "STATE", self.fixture.root / "message-state"))
        _ = self.enterContext(patch.object(send, "send", side_effect=accept))
        with (patch.object(pass_notices, "_settle", side_effect=KeyboardInterrupt),
              patch.object(detached_runs, "_group_is_live", return_value=False),
              self.assertRaises(KeyboardInterrupt)):
            _ = detached_runs.main(["deliver", str(case.detached_record)])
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
        for status, shared_role in (("idle", False), ("done", False), ("working", True)):
            with self.subTest(status=status, shared_role=shared_role):
                self.check_late_done_after_reassignment(include_reply=True, pane_status=status, shared_role=shared_role)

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

    def test_archived_stop_requires_done_after_its_detached_result(self) -> None:
        self.check_late_done_after_reassignment(include_reply=True, detached_result=True)

    def check_late_done_after_reassignment(self, *, include_reply: bool, later_user_message: bool = False,
                                           replacement_reply: str = "", detached_result: bool = False,
                                           pane_status: str = "idle",
                                           archive_error: Literal["", "directory", "invalid UTF-8"] = "",
                                           native_hook: bool = False, shared_role: bool = False) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        agent.pane_commands(self)
        row = self.fixture.worker("impl", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        old_delivery = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        if shared_role:
            old_delivery = replace(old_delivery, actions=progress_history.CompletionActions(held_role=row.id))
            progress_history.save_dispatch_delivery(self.run_dir, dispatch, old_delivery)
        agent.append(pane, "user", old_delivery.line)
        self.fixture.world.locations[pane]["agent_status"] = "working"
        path = self.create_stopped_run(row, dispatch)
        with patch.object(detached_runs, "_group_is_live", return_value=False):
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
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
        with patch.object(astra_roles, "release", wraps=astra_roles.release) as release:
            self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.IGNORED)
        if shared_role:
            release.assert_not_called()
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
              patch.object(detached_runs, "deliver_in_fresh_process", side_effect=deliver_in_fixture) as deliver):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
            deliver.assert_called_once_with(path)
        self.assertFalse(group_live)
        self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir), progress_history.NoActiveDispatch)
        self.assertEqual(json.loads(path.read_text())["status"], "finished")
        self.assertEqual(len(agent.notices), 1)
        self.assertIn("phase 40: stopped", agent.notices[0])

    def test_supervisor_recovers_a_stopped_pass_when_fresh_delivery_fails(self) -> None:
        for delivery_exit, retry_cleanup in ((0, False), (1, False), (1, True)):
            with self.subTest(delivery_exit=delivery_exit, retry_cleanup=retry_cleanup):
                self.notices.clear()
                row = self.fixture.worker("impl", family="codex")
                self.fixture.world.add(row, "w1:p1", family="codex")
                dispatch, _ = self.begin_pane_pass(row)
                path = self.create_stopped_run(row, dispatch)
                actual_stop = turn_end.stop_pass

                def stop_with_cleanup_retry(
                    run: Path, record: detached_runs.RunRecord,
                    guard: Callable[[], contextlib.AbstractContextManager[worker_panes.CloseAllowed | worker_panes.Kept]],
                ) -> worker_panes.StoppedRunPassCompletion | worker_panes.Kept | worker_panes.NoOwningPanePass:
                    completion = actual_stop(run, record, guard)
                    if not retry_cleanup or not isinstance(completion, worker_panes.StoppedRunPassCompletion):
                        return completion

                    def send_and_retry() -> worker_panes.StoppedPassCleanup:
                        _ = completion.send_notice()
                        return worker_panes.StoppedPassCleanup.RETRY

                    return replace(completion, send_notice=send_and_retry)

                with (patch.object(waiter_fixture, "run_command", return_value=143),
                      patch.object(detached_runs, "scope_prefix", return_value=[]),
                      patch.object(detached_runs, "_group_is_live", return_value=False),
                      patch.object(turn_end, "stop_pass", side_effect=stop_with_cleanup_retry),
                      patch.object(detached_runs, "deliver_in_fresh_process", return_value=delivery_exit) as deliver):
                    self.assertEqual(waiter_fixture.run_and_finish(path), int(retry_cleanup))
                    deliver.assert_called_once_with(path)
                if retry_cleanup:
                    pending = cast(detached_runs.RunRecord, json.loads(path.read_text()))
                    self.assertTrue(pending.get("completion_pending"))
                    self.assertFalse(pending.get("delivery"))
                    self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
                record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
                self.assertEqual((record["status"], record.get("completion_pending")), ("finished", False))
                self.assertEqual(record.get("delivery"), "finished: the pane pass stopped")
                self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
                self.assertEqual(len(self.notices), 1)

    def test_finish_delivers_the_worker_result_and_releases_its_held_role(self) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        agent.pane_commands(self)
        with self.held_worker_result(agent) as (row, pane, dispatch, path, hold):
            def deliver_and_reply(result_path: Path) -> int:
                status = deliver_in_fixture(result_path)
                self.assertEqual(status, 0)
                (target, message), = self.inputs
                self.assertEqual(target, pane)
                self.assertIn(f"Detached run: {path.stem}", message)
                self.assertIn("Result: PASS (exit 0)", message)
                agent.append(pane, "assistant", f"The check passed.\nDONE {dispatch}")
                self.fixture.world.locations[pane]["agent_status"] = "done"
                return status

            with (patch.object(detached_runs, "deliver_in_fresh_process", new=deliver_and_reply),
                  patch.object(astra_roles, "release", wraps=astra_roles.release) as release):
                self.assertEqual(waiter_fixture.finish(path, 0), 0)
            release.assert_called_once_with(row.id)
            self.assertFalse(hold.exists())
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], f"sent: worker {row.name} at {pane}")
        self.assertIn("phase 40: done", agent.notices[-1])

    @contextlib.contextmanager
    def held_worker_result(self, agent: test_worker.DispatchAgent) -> Generator[tuple[staff.StaffRow, str, str, Path, Path]]:
        row = self.fixture.worker("finish-held", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        delivery = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        progress_history.save_dispatch_delivery(self.run_dir, dispatch,
            replace(delivery, actions=progress_history.CompletionActions(held_role=row.id)))
        agent.append(pane, "user", delivery.line)
        record = self.record(row, "finish-held-result")
        record.update(pane_dispatch_id=dispatch, shell_waiter=True)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        hold_root = self.fixture.root / "held-finish"
        pid = self.fixture.world.foreground[pane][0]
        with (patch.dict(os.environ, {"ASTRA_ROLES_STATE": str(hold_root)}),
              self.fixture.world.process_starts()):
            started = process_start.Started(self.fixture.world.processes[pid].started)
            held = astra_roles.hold("reviewer", astra_roles.ExecProcess(pid, started), row.id)
            self.assertNotIsInstance(held, astra_roles.HoldWorkerUnavailable)
            hold = hold_root / f"{row.id}.json"
            self.assertTrue(hold.is_file())
            yield row, pane, dispatch, path, hold

    def test_worker_finish_and_fresh_deliver_module_budgets(self) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        world = self.fixture.world
        config = self.fixture.root / "conf"
        scratch = self.fixture.root / "scratch"
        copies = self.fixture.root / "copies"
        scratch.mkdir()
        copies.mkdir()
        _ = write_config_fixture(config / "build_folders.conf",
            f"roots.scratch={scratch}\nroots.workspace={copies}\nroots.copies={copies}\n")
        _ = write_config_fixture(config / "scratch.conf", f"holds_file={scratch / 'holds.json'}\n")
        with self.held_worker_result(agent) as (row, pane, dispatch, path, hold), short_socket_directory() as sock:
            address = str(Path(sock) / "fixture")
            exchange = self.worker_finish_exchange(agent, pane, dispatch)

            class FixtureRequest(socketserver.StreamRequestHandler):
                @override
                def handle(self) -> None:
                    verb, arguments = cast(tuple[str, list[str]], json.loads(self.rfile.readline()))
                    try:
                        reply: object = exchange(verb, arguments)
                    except (AssertionError, ValueError, herdr_types.HerdrFailure) as error:
                        reply = {"fixture_error": str(error)}
                    _ = self.wfile.write(json.dumps(reply).encode() + b"\n")

            entry, launcher, deliver_modules = self.worker_finish_cli_fixture(address)
            atomic_file.write_text_atomic(path.with_suffix(".exit"), "0\n")
            with (socketserver.UnixStreamServer(address, FixtureRequest) as server, ThreadPoolExecutor(1) as pool):
                serving = pool.submit(server.serve_forever)
                try:
                    environment = {**os.environ, "CLAUDE_PYTHON": str(launcher)}
                    finish = module_budget.loaded_modules(entry, ["finish", str(path), "--save-only"], environment)
                    completion = module_budget.loaded_modules(entry, ["deliver-finished", str(path), "--automatic"],
                                                              environment)
                finally:
                    server.shutdown()
                serving.result()
            deliver = frozenset(deliver_modules.read_text().splitlines())
            (target, message), = self.inputs
            self.assertEqual(target, pane)
            self.assertIn(f"Detached run: {path.stem}", message)
            self.assertIn("Result: PASS (exit 0)", message)
            current = worker_lifecycle.read_json_object(path)
            self.assertEqual(current["delivery"], f"sent: worker {row.name} at {pane}")
            self.assertEqual(current["status"], "finished")
            self.assertFalse(hold.exists())
            self.assertNotIn(pane, world.locations)
            self.assertTrue(any("phase 40: done" in text for _, text in self.notices), self.notices)
            self.assertIn("scripts.astra.astra_roles", completion)
            for verb, loaded, stated in (("finish", finish, detached_runs.FINISH_MODULES),
                                         ("deliver-finished", completion, detached_runs.FINISH_MODULES),
                                         ("deliver", deliver, detached_runs.DELIVER_MODULES)):
                with self.subTest(verb=verb):
                    self.assertEqual(module_budget.extra_modules(loaded, stated), [])
                    count = sum(module.startswith("scripts.") for module in loaded)
                    print(f"{verb}: {count} repo modules", file=sys.__stdout__)

    def worker_finish_exchange(self, agent: test_worker.DispatchAgent, pane: str, dispatch: str
                               ) -> Callable[[str, list[str]], object]:
        world = self.fixture.world

        def exchange(verb: str, arguments: list[str]) -> object:
            if verb == "result":
                return world.result(*arguments)
            if verb == "run":
                output = world.run(*arguments)
                if arguments[:3] == ["agent", "prompt", pane]:
                    agent.append(pane, "assistant", f"The check passed.\nDONE {dispatch}")
                    world.locations[pane]["agent_status"] = "done"
                return output
            if verb == "scan":
                read = world.scan_row_panes(staff.snapshot(), [dict(row) for row in world.locations.values()])
                self.assertEqual(read.unknown, [])
                return read.found
            if verb == "native":
                process = world.native_pane_process(arguments[0], arguments[1], 1)
                return process.current_identity, process.started, process.environment
            if verb == "notify":
                recipient, notice = arguments
                self.notices.append((recipient, notice))
                return None
            raise AssertionError(f"unexpected fixture request {verb}")

        return exchange

    def worker_finish_cli_fixture(self, address: str) -> tuple[Path, Path, Path]:
        script = Path(detached_runs.__file__).resolve()
        root = script.parents[2]
        entry = self.fixture.root / "fixture-cli.py"
        launcher = self.fixture.root / "fixture-python"
        modules = self.fixture.root / "deliver-modules"
        write_text_atomic(entry, f"""import json
import runpy
import socket
import sys
sys.path.insert(0, {str(root)!r})
from scripts.herdr import pane_reader, herdr
from scripts.message import send

def exchange(verb, *arguments):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(10)
        connection.connect({address!r})
        connection.sendall(json.dumps([verb, arguments]).encode() + b'\\n')
        with connection.makefile('r') as response:
            answer = json.loads(response.readline())
    if isinstance(answer, dict) and 'fixture_error' in answer:
        raise AssertionError(answer['fixture_error'])
    return answer

def native(self, pane, kind, timeout, **options):
    identity, started, environment = exchange('native', pane, kind)
    session = pane_reader.PaneSessionReport(identity) if kind == 'codex' else pane_reader.EnvironmentThread(identity)
    return pane_reader.NativeAgentProcess(session, started, environment)

def send_notice(options, **kwargs):
    exchange('notify', options.to, send.body_text(options))
    return send.Result('sent', 'private director')

def forbidden_transport(*args, **kwargs):
    raise AssertionError('unexpected external Herdr operation')

herdr.Herdr.run = lambda self, *args, **kw: exchange('run', *args)
herdr.Herdr.result = lambda self, *args, **kw: exchange('result', *args)
herdr.Herdr.scan_row_panes = lambda self, *args, **kw: herdr.RowPaneScan(exchange('scan'), [])
herdr.Herdr.native_pane_process = native
herdr.Herdr.socket_request = forbidden_transport
pane_reader.run_program = forbidden_transport
herdr.check_target = lambda target, *, place, **kw: target == exchange('native', place.pane, 'codex')[0]
send._send = send_notice
sys.argv[0] = {str(script)!r}
runpy.run_path(sys.argv[0], run_name='__main__')
""")
        write_text_atomic(launcher, f"""#!{sys.executable}
import os
import sys
if sys.argv[1:3] != [{str(script)!r}, 'deliver']:
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
sys.path.insert(0, {str(root)!r})
from pathlib import Path
from scripts.lib import module_budget
loaded = module_budget.loaded_modules(Path({str(entry)!r}), sys.argv[2:], os.environ)
Path({str(modules)!r}).write_text('\\n'.join(sorted(loaded)))
""")
        launcher.chmod(0o755)
        return entry, launcher, modules

    def test_deliver_keeps_done_pending_until_the_stopped_group_ends(self) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        agent.pane_commands(self)
        row = self.fixture.worker("impl", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        delivery = pass_recorder.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent.append(pane, "user", delivery.line)
        result = f"The work is complete.\nDONE {dispatch}"
        agent.append(pane, "assistant", result)
        self.fixture.world.locations[pane]["agent_status"] = "done"
        record = self.record(row)
        record.update(pid=DEAD_PID, command_group=DEAD_PID, command_started="private-start", exit_code=143,
                      pane_dispatch_id=dispatch)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        with (patch.object(detached_run_process, "supervisor_match", return_value=True),
              patch.object(process_start, "process_start", return_value=process_start.Started("private-start")),
              patch.object(detached_runs, "_signal_stopped_command"),
              contextlib.redirect_stdout(io.StringIO())):
            self.assertTrue(self.record_confirmed_group_stop(path, "Private stop."))
        event = turn_end.WorkerEvent(str(row.current_session), reply=result)
        with patch.object(detached_run_process, "supervises", return_value=False):
            with (patch.object(detached_runs, "_group_is_live", return_value=True),
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(detached_runs.main(["deliver", str(path)]), 1)
                self.assertIn("the command group has no confirmed end", errors.getvalue())
                pending = cast(detached_runs.RunRecord, json.loads(path.read_text()))
                self.assertEqual(pending["status"], "running")
                self.assertNotIn("finished_at", pending)
                identities = frozenset((row.id,))
                self.assertEqual(detached_runs.live_runs(path.parent, row.name), [pending])
                self.assertEqual(detached_runs.live_runs_for_staff(path.parent, identities), [pending])
                self.assertEqual(detached_runs.live_runs_in_folders({self.run_dir: identities}), [pending])
                self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.WAITING_ON_RUNS)
                self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir), progress_history.ActiveDispatch)
                self.assertFalse(reply.exists())
                self.assertEqual(len(agent.notices), 1)
                self.assertIn("phase 40: waiting on runs", agent.notices[0])
                self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            with patch.object(detached_runs, "_group_is_live", return_value=False):
                pending["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
                write_text_atomic(path, json.dumps(pending))
                agent.append(pane, "assistant", result)
                self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [pending["run_id"]])
            self.assertEqual(detached_runs.live_runs_in_folders({self.run_dir: identities}), [])
        completion = progress_history.hook_completion(worker_panes.worker_pass(row, self.run_dir))
        assert isinstance(completion, progress_history.HookCompletion)
        self.assertEqual(completion.outcome, "done")
        self.assertEqual(reply.read_text().rstrip(), result)
        self.assertEqual(len(agent.notices), 2)
        self.assertIn("phase 40: done", agent.notices[1])

    def test_supervisor_recovers_a_pane_stop_staged_by_an_interrupted_stopper(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        record = self.record(row)
        record.update(pid=DEAD_PID, command_group=DEAD_PID, command_started="private-start",
                      pane_dispatch_id=dispatch)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        reason = "Interrupted pane stop."
        write_text_atomic(path.with_suffix(".stop-staged"),
                          json.dumps({**record, "stop_pass_requested": True, "stop_reason": reason}))
        path.with_suffix(detached_runs.PENDING_STOP_SUFFIX).touch()

        with (patch.object(waiter_fixture, "run_command", return_value=143) as run,
              patch.object(detached_runs, "scope_prefix", return_value=["fixture-scope"]),
              patch.object(detached_runs, "_group_is_live", return_value=False)):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        self.assertEqual(run.call_count, 1)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved.get("stop_reason"), reason)
        self.assertIs(saved.get("stop_pass_requested"), True)
        self.assertFalse(path.with_suffix(".stop-staged").exists())
        self.assertFalse(path.with_suffix(detached_runs.PENDING_STOP_SUFFIX).exists())
        self.assertEqual(len(self.notices), 1)
        self.assertIn("phase 40: stopped", self.notices[0][1])

    def test_a_failed_record_rename_preserves_the_latest_confirmed_pane_stop(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        path = Path(self.record(row)["log"]).with_suffix(".json")
        replace = os.replace

        def fail_record_rename(source: Path, target: Path) -> None:
            if target == path:
                raise OSError("fixture record rename failure")
            replace(source, target)

        def verify_group() -> detached_runs.CommandGroup:
            return detached_runs.CommandGroup(DEAD_PID, "private-start")

        with (patch.object(os, "replace", side_effect=fail_record_rename),
              patch.object(process_group, "send_process_group") as send_group,
              contextlib.redirect_stderr(io.StringIO())):
            self.assertTrue(detached_runs.stop_with_reason(
                path, "Build hold.", verify_group=verify_group, signal_group=process_group.send_process_group))
            self.assertTrue(detached_runs.stop_with_reason(
                path, "Pane stop.", verify_group=verify_group, signal_group=process_group.send_process_group,
                stop_pass=True))
        self.assertEqual(send_group.call_count, 2)
        confirmed = worker_lifecycle.read_json_object(path.with_suffix(".stop-confirmed"))
        self.assertEqual(confirmed.get("stop_reason"), "Pane stop.")
        self.assertIs(confirmed.get("stop_pass_requested"), True)

    def test_reap_recovers_a_staged_self_stop_without_canceling_the_pass(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        record = self.record(row)
        record.update(pid=DEAD_PID, command_group=DEAD_PID, command_started="private-start",
                      pane_dispatch_id=dispatch, exit_code=143)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        reason = "The check is obsolete."
        staged = {**record, "stop_pass_requested": True, "stop_reason": reason, "self_stop": True}
        write_text_atomic(path.with_suffix(".stop-staged"), json.dumps(staged))
        path.with_suffix(detached_runs.PENDING_STOP_SUFFIX).touch()

        with patch.object(detached_runs, "_group_is_live", return_value=False):
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [path.stem])
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual((saved.get("status"), saved.get("self_stop")), ("finished", True))
        self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir),
                              progress_history.ActiveDispatch)
        (pane, text), = self.inputs
        self.assertEqual(pane, "w1:p1")
        self.assertIn("Result: STOPPED (exit 143)", text)
        self.assertIn(f"Stop reason: {reason}", text)
        self.assertEqual(self.notices, [])

    def test_confirmed_stop_keeps_the_pane_request_after_a_failed_record_rename(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        record = self.record(row)
        record.update(pid=DEAD_PID, command_group=DEAD_PID, command_started="private-start",
                      pane_dispatch_id=dispatch, tree_key="private-tree")
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        saved = path.read_bytes()
        replace = os.replace

        def fail_record_rename(source: Path, target: Path) -> None:
            if target == path:
                raise OSError("fixture record rename failure")
            replace(source, target)

        reason = "Private stop."
        with (patch.object(os, "replace", side_effect=fail_record_rename),
              patch.object(detached_run_process, "supervisor_match", return_value=True),
              patch.object(process_start, "process_start", return_value=process_start.Started("private-start")),
              patch.object(detached_runs, "_signal_stopped_command") as send_group,
              contextlib.redirect_stderr(io.StringIO())):
            self.assertTrue(self.record_confirmed_group_stop(
                path, reason, signal_group=send_group))
        send_group.assert_called_once_with(detached_runs.CommandGroup(DEAD_PID, "private-start"), signal.SIGTERM)
        self.assertEqual(path.read_bytes(), saved)

        identities = frozenset({row.id})
        pending = {**record, "stop_pass_requested": True, "stop_reason": reason}
        with (patch.object(detached_run_process, "supervises", return_value=False),
              patch.object(detached_run_process, "supervisor_records", return_value={})):
            with patch.object(detached_runs, "_group_is_live", return_value=True):
                self.assertEqual(detached_runs.live_twin(path.parent, row.id, ["true"], "private-tree"), pending)
                self.assertEqual(detached_runs.live_runs(path.parent, row.name), [pending])
                self.assertEqual(detached_runs.live_runs_in_folders({self.run_dir: identities}), [pending])
                self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            with patch.object(detached_runs, "_group_is_live", return_value=False):
                self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [path.stem])
        self.assertFalse(path.with_suffix(detached_runs.PENDING_STOP_SUFFIX).exists())
        self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir), progress_history.NoActiveDispatch)
        self.assertEqual(len(self.notices), 1)
        self.assertIn("phase 40: stopped", self.notices[0][1])

    def test_stop_keeps_pass_with_another_runs_live_group(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        path = self.create_stopped_run(row, dispatch)
        other = self.record(row, "orphan-with-live-group")
        group = DEAD_PID + 1
        other.update(pid=group, command_group=group, pane_dispatch_id=dispatch)
        other_path = Path(other["log"]).with_suffix(".json")
        write_text_atomic(other_path, json.dumps(other))

        def group_is_live(value: int, **_options: object) -> bool:
            return value == group

        with (patch.object(detached_run_process, "supervises", return_value=False),
              patch.object(detached_runs, "_group_is_live", side_effect=group_is_live),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
        self.assertIn(f"another detached run can still be live: {other['run_id']}", errors.getvalue())
        self.assertIsInstance(progress_history.active_dispatch(row.id, self.run_dir), progress_history.ActiveDispatch)
        self.assertEqual(json.loads(other_path.read_text())["status"], "running")

    def test_unavailable_pass_lookup_does_not_allow_legacy_stop(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        reason = "The fixture pass lookup failed."
        with (patch.dict(os.environ, {"CODEX_THREAD_ID": row.current_session}),
              patch.object(progress_history, "active_dispatch", return_value=progress_history.ActiveDispatchUnavailable(reason)),
              patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=DEAD_PID)),
              patch.object(treekey, "tree_key", return_value="private-tree"),
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(detached_runs.main(["start", "--", "true"]), 0)
        runs = self.run_dir / detached_runs.DETACHED_RUNS_DIR
        path, = runs.glob("*.json")
        record = cast(detached_runs.RunRecord, json.loads(path.read_text()))
        self.assertEqual(record.get("pane_dispatch_id"), {"unavailable": reason})
        record.update(stop_pass_requested=True, stop_reason="Private stop.", exit_code=143, command_group=DEAD_PID)
        write_text_atomic(path, json.dumps(record))
        # Round 18 rule: unknown ownership stays pending until restore or the director acts.
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 1)
        saved = cast(detached_runs.RunRecord, json.loads(path.read_text()))
        self.assertEqual(saved.get("delivery"), "deferred: the result's pass ownership is unknown")
        self.assertIn(reason, errors.getvalue())
        active = progress_history.active_dispatch(row.id, self.run_dir)
        assert isinstance(active, progress_history.ActiveDispatch)
        self.assertEqual(active.instance_id, dispatch)

    def test_stopped_notice_survives_replacement_and_retries_after_failure(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        dispatch, reply = self.begin_pane_pass(row)
        path = self.create_stopped_run(row, dispatch)
        commit = progress_history.stop_dispatch
        replacement = ""

        def replace_after_commit(run: Path, slot: str, instance_id: str, owner: staff.StaffRow, director: staff.StaffId,
                                 *, run_id: str, reason: str,
                                 ) -> progress_history.StoppedPassNotice | progress_history.StopDispatchRefused:
            nonlocal replacement
            notice = commit(run, slot, instance_id, owner, director, run_id=run_id, reason=reason)
            replacement = progress_history.begin_dispatch(
                run, slot=slot, phase="40", role="impl", worker_name=row.name, worker_id=row.id,
                launcher_command=["new-launcher"], prompt=reply.with_name("assignment.txt"), kind="impl", lens="")
            return notice

        with (patch.object(detached_runs, "_group_is_live", return_value=False),
              patch.object(progress_history, "stop_dispatch", side_effect=replace_after_commit),
              patch.object(send, "_send", return_value=send.Result("failed", "Director unavailable.")) as sender,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 1)
            sender.assert_called_once()
        self.assertIn("Director unavailable.", errors.getvalue())
        pending = cast(detached_runs.RunRecord, json.loads(path.read_text()))
        self.assertTrue(pending.get("completion_pending"))
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
        self.assertEqual(len(self.notices), 1)
        self.assertIn(f"Pass {dispatch}.", self.notices[0][1])
        active = progress_history.active_dispatch(row.id, self.run_dir)
        assert isinstance(active, progress_history.ActiveDispatch)
        self.assertEqual(active.instance_id, replacement)
        self.assertFalse(cast(detached_runs.RunRecord, json.loads(path.read_text())).get("completion_pending"))

    def test_stop_and_phase_finish_keep_the_pass_outcome_and_status_together(self) -> None:
        row = self.fixture.worker("impl", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        self.fixture.world.locations[pane]["agent_status"] = "working"
        agent = test_worker.DispatchAgent(self.fixture)
        commit = progress_history.stop_dispatch
        state_path = self.run_dir / unit_runs.STATE_FILE
        cases = ((True, False, ""), (False, False, ""), (True, True, ""),
                 (True, False, "before delivery"), (True, False, "before reap"))
        for phase_first, retry, done_at in cases:
            with self.subTest(phase_first=phase_first, retry=retry, done_at=done_at):
                self.inputs.clear()
                self.notices.clear()
                dispatch, reply = self.begin_pane_pass(row)
                stopped = self.create_stopped_run(row, dispatch)
                done = f"The check ended.\nDONE {dispatch}"
                if done_at:
                    delivery = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
                    agent.append(pane, "user", delivery.line)
                writes: list[tuple[object, progress_history.HookCompletion | progress_history.NoHookCompletion]] = []

                def observe_write(path: Path, contents: str) -> None:
                    if path == state_path:
                        saved = cast(dict[str, object], json.loads(contents))
                        slots = cast(dict[str, dict[str, object]], saved.get("pass", {}))
                        passed = slots[row.name]
                        writes.append((passed.get("status"), progress_history.hook_completion(passed)))
                        for lock in (self.run_dir / ".progress_history.lock", stopped.parent / ".start.lock"):
                            with lock.open("a") as other, self.assertRaises(BlockingIOError):
                                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    write_text_atomic(path, contents)

                def finish_phase() -> None:
                    arguments = ["progress_history.py", "finish-phase", "--session-dir", str(self.run_dir),
                                 "--status", "completed"]
                    with patch.object(progress_history, "_close_interrupted_workers"), patch.object(sys, "argv", arguments):
                        progress_history.main()

                def race_phase_finish(run: Path, slot: str, instance_id: str, owner: staff.StaffRow, director: staff.StaffId,
                                      *, run_id: str, reason: str,
                                      ) -> progress_history.StoppedPassNotice | progress_history.StopDispatchRefused:
                    if phase_first:
                        finish_phase()
                    if done_at == "before delivery":
                        agent.append(pane, "assistant", done)
                    with patch.object(pass_recorder, "write_text_atomic", side_effect=observe_write):
                        return commit(run, slot, instance_id, owner, director, run_id=run_id, reason=reason)

                with (patch.object(detached_runs, "_group_is_live", return_value=False),
                      patch.object(progress_history, "stop_dispatch", side_effect=race_phase_finish),
                      contextlib.redirect_stderr(io.StringIO())):
                    if retry:
                        refusal = send.RefusedRelayRequest("failed", "Director unavailable.")
                        with patch.object(send, "_send", return_value=refusal):
                            self.assertEqual(detached_runs.main(["deliver", str(stopped)]), 1)
                        self.assertTrue(worker_lifecycle.read_json_object(stopped)["completion_pending"])
                    if done_at == "before reap":
                        with (patch.object(detached_runs, "_clear_completion_pending",
                                           side_effect=SystemExit("interrupted after result delivery")),
                              self.assertRaisesRegex(SystemExit, "interrupted after result delivery")):
                            _ = detached_runs.main(["deliver", str(stopped)])
                        saved = worker_lifecycle.read_json_object(stopped)
                        self.assertTrue(saved["completion_pending"])
                        self.assertTrue(str(saved["delivery"]).startswith(detached_runs.INTERRUPTED_PASS_DELIVERY))
                        agent.append(pane, "assistant", done)
                        self.fixture.world.locations[pane]["agent_status"] = "done"
                        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
                    else:
                        self.assertEqual(detached_runs.main(["deliver", str(stopped)]), 0)
                        if phase_first:
                            self.assertEqual(detached_runs.main(["deliver", str(stopped)]), 0)
                self.assertEqual(self.inputs, [])
                if not phase_first:
                    finish_phase()
                passed = worker_panes.worker_pass(row, self.run_dir)
                self.assertEqual(passed.get("status"), "interrupted" if phase_first else "canceled")
                completion = progress_history.hook_completion(passed)
                if phase_first:
                    self.assertEqual(writes, [])
                    saved = worker_lifecycle.read_json_object(stopped)
                    self.assertFalse(saved["completion_pending"])
                    if done_at == "before delivery":
                        self.assertIs(completion, progress_history.NoHookCompletion.UNRECORDED)
                        self.assertEqual(saved["delivery"], detached_runs.COVERED_BY_DONE)
                        self.assertEqual(self.notices, [])
                        continue
                    if done_at == "before reap":
                        self.assertIsInstance(completion, progress_history.HookCompletion)
                        assert isinstance(completion, progress_history.HookCompletion)
                        self.assertEqual(completion.outcome, turn_end.TurnOutcome.LATE_DONE)
                        late = reply.with_name(f"reply_late_{dispatch}.txt")
                        self.assertEqual(late.read_text().rstrip(), done)
                        self.assertEqual(len(self.notices), 2)
                        self.assertIn("phase 40: late DONE", self.notices[1][1])
                    else:
                        self.assertIs(completion, progress_history.NoHookCompletion.UNRECORDED)
                        self.assertEqual(len(self.notices), 1)
                    target, message = self.notices[0]
                    self.assertEqual(target, f"session:{self.fixture.parent.current_session}")
                    self.assertIn(f"Detached run: {stopped.stem}", message)
                    self.assertIn("Private stop.", message)
                else:
                    assert isinstance(completion, progress_history.HookCompletion)
                    self.assertEqual(completion.outcome, "stopped")
                    self.assertEqual(writes, [("canceled", completion)])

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

    def test_orphan_with_a_stale_reap_claim_delivers_the_saved_exit(self) -> None:
        row = self.fixture.worker()
        record = self.record(row, "dead-reaper-claim")
        record.update(pid=DEAD_PID, exit_code=9)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        path.with_suffix(".reap").touch()

        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [record["run_id"]])
        finished = worker_lifecycle.read_json_object(path)
        self.assertEqual((finished["status"], finished["exit_code"]), ("finished", 9))
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertEqual(len(self.notices), 1)
        self.assertIn("FAIL (exit 9)", self.notices[0][1])

    def test_refused_result_push_finishes_and_can_replay_the_saved_exit(self) -> None:
        row = self.fixture.worker(family="codex")
        record = self.record(row)
        dispatch, _ = self.begin_pane_pass(row)
        record.update(pid=DEAD_PID, tree_key="fixture-tree", pane_dispatch_id=dispatch)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        refusal = send.RefusedRelayRequest("failed", "the relay refused the fixture request")
        with (patch.object(send, "_send", return_value=refusal),
              patch.object(send, "send", return_value=send.Result("sent", "director received the alert")),
              patch.object(time, "sleep"),
              patch.object(waiter_fixture, "run_command", return_value=9)):
            self.assertEqual(waiter_fixture.run_and_finish(path), 1)
        pending = worker_lifecycle.read_json_object(path)
        self.assertEqual((pending["status"], pending["exit_code"]), ("finished", 9))
        self.assertTrue(pending["finished_at"])
        self.assertEqual(pending["delivery"], detached_runs.FAILED_RESULT_PUSH + "failed: " + refusal.detail)
        self.assertNotIn("delivered_at", pending)
        with patch.object(detached_run_process, "supervises", return_value=True):
            self.assertEqual(detached_runs.live_runs(path.parent, row.name), [])
            self.assertIsNone(detached_runs.live_twin(path.parent, row.id, record["command"], "fixture-tree"))
        receipts, other_passes = detached_runs.worker_results(path.parent, row, since=0, pane_dispatch_id=dispatch)
        self.assertEqual(set(receipts), {record["run_id"]})
        self.assertEqual(other_passes, set())
        self.assertIs(receipts[record["run_id"]].delivered_at, detached_runs.WorkerResultDeferred.PENDING)

        self.fixture.world.add(row, "w1:p1", family="codex")
        self.assertIsInstance(detached_runs.submit_finished_worker_result(self.run_dir, row,
            worker_input=detached_runs.WorkerResultInput.TYPE), detached_runs.ConfirmedPaneResult)
        (_, text), = self.inputs
        self.assertIn("FAIL (exit 9)", text)
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], f"sent: worker {row.name} at w1:p1")

    def test_result_retries_a_credit_refusal_on_the_account_selected_after_a_move(self) -> None:
        director = self.fixture.parent
        old_session = staff.native_id(fixture_runtime_id("director-before-move"))
        new_session = staff.native_id(fixture_runtime_id("director-after-move"))
        _ = staff.update_current_session(director.current_session, old_session)
        record = self.record(director)
        path = Path(record["log"]).with_suffix(".json")
        notes = self.fixture.root / "notes"
        notes.mkdir()
        home = self.fixture.root / "home"
        _ = write_registry(home / ".claude/config/models.conf")
        write_text_atomic(home / ".claude.json", "{}")
        _ = write_config_fixture(self.fixture.root / "conf/accounts.conf", "claude_credit_accounts=none")
        groups = fixture_groups_file(home)
        groups.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(groups, json.dumps({"units": "claude1"}))
        previous_home = accounts.account_dir("claude1")
        current_home = accounts.account_dir("claude3")
        current_login = "claude3@example.invalid"
        launches: list[tuple[Path, str]] = []
        outcomes: list[str] = []

        def finish_command(command: list[str], environment: dict[str, str], log: Path) -> int:
            del command, environment, log
            _ = staff.update_current_session(old_session, new_session)
            write_text_atomic(checked_groups_file(groups), json.dumps({"units": "claude3"}))
            return 0

        def relay_result(options: send.Options, *, membership: staff.StaffSnapshot) -> send.Result:
            member = membership.by_id(staff.StaffId(options.to))
            assert member is not None
            attempt = send.ClaudeDeliveryAttempt(
                send.ConversationRecipient(send.machine(), str(member.current_session)),
                os.getpid(), "fixture-start", "/fixture.sock")
            message = send.Message(f"session:{member.current_session}", "detached-runs", record["label"],
                                   options.text or "", None, stamp=send.sender_stamp(), claude_attempt=attempt)
            result = send.relay(message, options.timeout)
            outcomes.append(result.outcome)
            return result

        def launch(message: send.Message, timeout: float, command: list[str], env: dict[str, str],
                   attempt: send.ClaudeDeliveryAttempt) -> send.Result:
            del timeout, command, attempt
            launches.append((Path(env["CLAUDE_CONFIG_DIR"]), message.to))
            self.assertIn(f"Detached run: {record['run_id']}", message.text)
            return send.Result("sent", "the director received the result")

        def before_retry(seconds: float) -> None:
            self.assertEqual(seconds, 5)
            saved = worker_lifecycle.read_json_object(path)
            self.assertNotIn("delivered_at", saved)
            self.assertIn("result push failed: refused: accounts: claude3 has credit use off", str(saved["delivery"]))
            self.assertEqual(launches, [])
            with usage_store.read_lock():
                usage_store.write({})

        with (patch.dict(os.environ, {"AGENT_NOTES_DIR": str(notes), "CLAUDE_CONFIG_DIR": str(previous_home),
                                     "CLAUDE_CODE_SESSION_ID": old_session, "CODEX_THREAD_ID": "",
                                     "SESSION_TEMP_ROOT": str(self.fixture.root / "relay-sessions")}),
              patch.object(waiter_fixture, "run_command", new=finish_command),
              patch.object(accounts, "role_account", new=role_account),
              patch.object(send, "_send", new=relay_result),
              patch.object(send, "claude_binary", return_value="/fixture/claude"),
              patch.object(send, "_bound_relay", new=launch),
              patch.object(time, "sleep", side_effect=before_retry)):
            for label, home in (("claude1", previous_home), ("claude3", current_home)):
                login = f"{label}@example.invalid"
                write_text_atomic(notes / f"{label}.md", f"---\nlogin: {login}\n---\n")
                self.assertEqual(accounts.setup(label), [])
                write_text_atomic(home / ".claude.json", json.dumps({"oauthAccount": {"emailAddress": login}}))
            now = datetime.now(timezone.utc)
            with usage_store.read_lock():
                usage_store.write({current_login: usage_store.StoredUsage(weekly=usage_store.StoredWindow(
                    left=0, at=now.isoformat(), resets=(now + timedelta(days=1)).isoformat()))})
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
            self.assertEqual(os.environ["CLAUDE_CONFIG_DIR"], str(previous_home))
        self.assertEqual(outcomes, ["refused", "sent"])
        self.assertEqual(launches, [(current_home, f"session:{new_session}")])
        saved = worker_lifecycle.read_json_object(path)
        self.assertIn("delivered_at", saved)
        self.assertEqual(saved["delivery"], "sent: the director received the result")

    def test_exhausted_result_push_retries_the_alert_until_the_director_accepts(self) -> None:
        row = self.fixture.worker()
        for outcome, response, retries, seconds in (
            ("sent", send.Result("sent", "fixture alert result"), 3, 5),
            ("failed", send.Result("failed", "fixture alert result"), 3, 5),
            ("sender-exit", SystemExit(2), 2, 0.25),
            ("refused", send.Result("refused", "fixture account refusal"), 2, 0.25),
            ("transport-held", send.Result("failed", "fixture alert result"), 3, 5),
            ("failure-during-pause", send.Result("failed", "fixture alert result"), 3, 5),
        ):
            with self.subTest(outcome=outcome), ForkChildren() as children:
                _ = write_config_fixture(
                    self.fixture.root / "conf/detached_runs.conf",
                    f"result_push_retries={retries}\nresult_push_retry_seconds={seconds}\n",
                )
                record = self.record(row, f"alert-{outcome}")
                path = Path(record["log"]).with_suffix(".json")
                refusal = send.RefusedRelayRequest("failed", "fixture push error")
                alerts = [response]
                failed = outcome != "sent"
                if outcome == "refused":
                    alerts = [response] * retries
                elif failed:
                    alerts.append(send.Result("sent", "director received the retry"))
                with (patch.object(send, "deliver_worker_text", return_value=refusal) as deliver,
                      patch.object(send, "send", side_effect=alerts) as alert,
                      patch.object(time, "sleep") as delay,
                      patch.object(waiter_fixture, "run_command", return_value=7),
                      contextlib.redirect_stderr(io.StringIO()) as errors,
                      contextlib.ExitStack() as scopes):
                    if outcome == "transport-held":
                        transport = path.with_name(f".{path.stem}.transport.lock")
                        ready, notify = children.pipe()
                        release, finish = children.pipe()
                        guard = LauncherHangGuard("contended alert retry")
                        holder: ForkChild | None = None

                        def hold_transport() -> int:
                            with transport.open("a") as lock:
                                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                _ = os.write(notify, b"1")
                                return int(os.read(release, 1) != b"1")

                        @contextlib.contextmanager
                        def compete_for_transport(run_path: Path, lock_path: Path, *,
                                                  blocking: bool = True, create: bool = True) -> Generator[bool]:
                            nonlocal holder
                            with process_stop.run_file_lock(run_path, lock_path, blocking=blocking,
                                                            create=create) as claimed:
                                yield claimed
                            if lock_path != transport or alert.call_count != 1:
                                return
                            if holder is None and claimed:
                                holder = children.start(hold_transport, pass_fds=(notify, release))
                                self.assertTrue(select.select([ready], [], [], guard.remaining())[0])
                                self.assertEqual(os.read(ready, 1), b"1")
                            elif holder is not None and not claimed:
                                _ = os.write(finish, b"1")
                                completed = holder.result(timeout=guard.remaining())
                                self.assertEqual(completed.returncode, 0, completed.stderr)

                        _ = scopes.enter_context(patch.object(detached_runs, "run_file_lock", new=compete_for_transport))
                    elif outcome == "failure-during-pause":
                        def save_concurrent_failure(pause_seconds: float) -> None:
                            if delay.call_count != retries:
                                return
                            self.assertEqual(pause_seconds, seconds)
                            transport = path.with_name(f".{path.stem}.transport.lock")
                            with process_stop.run_file_lock(path, transport, blocking=False) as claimed:
                                self.assertTrue(claimed)
                                with detached_runs.record_lock(path):
                                    saved = worker_lifecycle.read_json_object(path)
                                    self.assertEqual(saved["push_alert_failed_sends"], 1)
                                    saved["push_alert_failed_sends"] = 2
                                    write_text_atomic(path, json.dumps(saved))

                        delay.side_effect = save_concurrent_failure
                    self.assertEqual(waiter_fixture.run_and_finish(path), 1)
                    self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
                self.assertEqual(deliver.call_count, retries)
                extra_pause = outcome in ("transport-held", "failure-during-pause")
                self.assertEqual(delay.call_args_list,
                                 [call(seconds)] * (retries - 1 + len(alerts) - 1 + int(extra_pause)))
                self.assertEqual(alert.call_count, len(alerts))
                options = cast(send.Options, alert.call_args.args[0])
                self.assertEqual(options.to, self.fixture.parent.id)
                self.assertEqual(options.key, f"detached-result-alert:{path.stem}")
                self.assertTrue(options.once_per_key)
                self.assertIn("Result delivery failed.", options.text or "")
                for detail in (path.stem, record["label"], row.name, "exit 7", refusal.detail):
                    self.assertIn(detail, options.text or "")
                saved = worker_lifecycle.read_json_object(path)
                if outcome == "refused":
                    self.assertNotIn("push_alert_attempted", saved)
                    self.assertNotIn("delivered_at", saved)
                    self.assertEqual(saved["push_alert_failed_sends"], "exhausted")
                    self.assertIn("director alert retry limit reached", errors.getvalue())
                else:
                    self.assertIs(saved["push_alert_attempted"], True)
                self.assertNotIn("push_alert_delivery", saved)
                self.assertEqual(saved["push_retries"], retries)
                self.assertEqual(saved["delivery"], detached_runs.FAILED_RESULT_PUSH + "failed: " + refusal.detail)
                self.assertEqual(errors.getvalue().count("anomaly:"), int(outcome != "sent"))
                if outcome == "sender-exit":
                    self.assertIn("could not alert the director: 2", errors.getvalue())

    def finish_retries(self, path: Path) -> None:
        """Run each queued attempt with the fixture sender."""
        queue = Path(os.environ["DEVTOOLS_TEST_RUN_FOLDER"]) / "state" / detached_runs.FINISH_QUEUE_NAME
        job = queue / path.with_suffix(".delivery-job").name
        for attempt in range(conf.read("detached_runs").whole("result_push_retries") + 1):
            if not job.is_symlink():
                return
            status = detached_runs.main(["deliver-finished", str(path), "--automatic"])
            self.assertIn(status, (0, detached_runs.FINISH_RETRY, detached_runs.FINISH_RETRY_NOW), attempt)
        self.assertFalse(job.is_symlink())

    def test_alert_retry_stops_when_the_staff_snapshot_stays_unreadable(self) -> None:
        _ = write_config_fixture(self.fixture.root / "conf/detached_runs.conf",
                                 "result_push_retries=3\nresult_push_retry_seconds=5\n")
        record = self.record(self.fixture.parent, "unreadable-alert-staff")
        path = Path(record["log"]).with_suffix(".json")
        failure = detached_runs.FAILED_RESULT_PUSH + "fixture result failure"
        record.update(status="finished", pid=DEAD_PID, exit_code=7, delivery=failure, push_retries=3)
        write_text_atomic(path, json.dumps(record))

        with (patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("fixture staff read failed")) as read,
              patch.object(send, "send") as alert,
              patch.object(time, "sleep", side_effect=[None, None]) as delay,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            with patch.object(detached_runs, "_wake_finisher"):
                _ = detached_runs._retry_result_delivery(path)  # pyright: ignore[reportPrivateUsage]
            self.finish_retries(path)
        self.assertEqual(read.call_count, 3)
        alert.assert_not_called()
        self.assertEqual(delay.call_args_list, [call(5), call(5)])
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual((saved["status"], saved["exit_code"], saved["delivery"]), ("finished", 7, failure))
        self.assertEqual(saved["push_alert_failed_sends"], "exhausted")
        self.assertNotIn("push_alert_delivery", saved)

        anomaly, limit = errors.getvalue().splitlines()
        self.assertIn("fixture staff read failed", anomaly)
        prefix = f"detached_runs: {record['run_id']}: director alert retry limit reached. Run "
        self.assertTrue(limit.startswith(prefix), limit)
        _, script, *retry = shlex.split(limit.removeprefix(prefix))
        self.assertEqual(Path(script).name, "detached_runs.py")
        self.assertEqual(retry, ["deliver", str(path)])
        with patch.object(send, "send", return_value=send.Result("sent", "fixture result received")) as resend:
            self.assertEqual(detached_runs.main(retry), 0)
        resend.assert_called_once()
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], "sent: fixture result received")

    def test_alert_remains_staged_when_the_director_lookup_fails(self) -> None:
        row = self.fixture.worker()
        record = self.record(row, "alert-owner-unreadable")
        path = Path(record["log"]).with_suffix(".json")
        record.update(status="finished", exit_code=7, delivery=detached_runs.FAILED_RESULT_PUSH + "fixture refusal")
        write_text_atomic(path, json.dumps(record))
        self.assertIsNotNone(staff.retire(row.id))
        state_path = self.run_dir / unit_runs.STATE_FILE
        write_text_atomic(state_path, "{")

        with (patch.object(send, "send") as alert, contextlib.redirect_stderr(io.StringIO()) as errors):
            detached_runs._alert_failed_push(path)  # pyright: ignore[reportPrivateUsage]
        alert.assert_not_called()
        self.assertEqual(errors.getvalue().count("anomaly:"), 1)
        self.assertIn(str(state_path), errors.getvalue())
        saved = worker_lifecycle.read_json_object(path)
        self.assertNotIn("push_alert_attempted", saved)
        self.assertEqual(saved["push_alert_delivery"], record.get("delivery"))
        self.assertEqual(saved["delivery"], record.get("delivery"))
        self.assertNotIn("delivered_at", saved)

    def test_missing_staff_record_ends_the_director_alert(self) -> None:
        record = self.record(self.fixture.parent, "missing-alert-staff")
        path = Path(record["log"]).with_suffix(".json")
        failure = detached_runs.FAILED_RESULT_PUSH + "fixture refusal"
        record.update(status="finished", pid=DEAD_PID, exit_code=7, delivery=failure, push_alert_delivery=failure)
        write_text_atomic(path, json.dumps(record))
        absent = self.fixture.root / "absent-staff.json"

        with (patch.dict(os.environ, {"STAFF_FILE": str(absent)}),
              patch.object(send, "send") as alert,
              patch.object(time, "sleep", side_effect=AssertionError("the alert retried")),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(detached_runs.main(["deliver-deferred", str(path)]), 0)
            self.assertEqual(detached_runs.main(["deliver-deferred", str(path)]), 0)

        alert.assert_not_called()
        self.assertEqual(errors.getvalue().count("anomaly:"), 1)
        self.assertIn(f"'{absent}'", errors.getvalue())
        saved = worker_lifecycle.read_json_object(path)
        self.assertIs(saved["push_alert_attempted"], True)
        self.assertNotIn("push_alert_delivery", saved)
        self.assertEqual((saved["delivery"], saved["exit_code"]), (failure, 7))

    def test_retry_reports_a_missing_director_once_per_result(self) -> None:
        _ = write_config_fixture(self.fixture.root / "conf/detached_runs.conf", "result_push_retries=4\n")
        row = self.fixture.worker()
        record = self.record(row, "missing-alert-director")
        path = Path(record["log"]).with_suffix(".json")
        failure = detached_runs.FAILED_RESULT_PUSH + "fixture refusal"
        record.update(status="finished", exit_code=7, delivery=failure, push_alert_delivery=failure)
        write_text_atomic(path, json.dumps(record))
        self.assertIsNotNone(staff.retire(row.id))
        state_path = self.run_dir / unit_runs.STATE_FILE
        director_state = state_path.read_text()
        write_text_atomic(state_path, "{")
        retries = 0

        def restore_director(_seconds: float) -> None:
            nonlocal retries
            retries += 1
            self.assertEqual(worker_lifecycle.read_json_object(path)["push_alert_delivery"], failure)
            if retries == 3:
                write_text_atomic(state_path, director_state)

        with (patch.object(time, "sleep", new=restore_director),
              patch.object(send, "send", return_value=send.Result("sent", "director received the alert")) as alert,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            with patch.object(detached_runs, "_wake_finisher"):
                _ = detached_runs._retry_result_delivery(path)  # pyright: ignore[reportPrivateUsage]
            self.finish_retries(path)
        self.assertEqual(retries, 3)
        self.assertEqual(errors.getvalue().count("anomaly:"), 1)
        alert.assert_called_once()
        saved = worker_lifecycle.read_json_object(path)
        self.assertIs(saved["push_alert_attempted"], True)
        self.assertNotIn("push_alert_delivery", saved)

    def test_unusable_result_config_ends_delivery_retry(self) -> None:
        row = self.fixture.worker()
        self.fixture.world.add(row, "w1:p1")
        self.fixture.world.locations["w1:p1"]["agent_status"] = "idle"
        record = self.record(row)
        path = Path(record["log"]).with_suffix(".json")
        record.update(status="finished", pid=DEAD_PID, exit_code=0, pane_dispatch_id="",
                      delivery="deferred: worker is working")
        write_text_atomic(path, json.dumps(record))
        settings = conf.path("detached_runs")
        _ = write_config_fixture(settings, "result_line_chars=bad\n")

        with (patch.object(time, "sleep", side_effect=[None, AssertionError("delivery retried")]) as delay,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(detached_runs.main(["deliver-deferred", str(path)]), os.EX_CONFIG)

        delay.assert_not_called()
        diagnostics = [line for line in errors.getvalue().splitlines() if not line.startswith("warning: ")]
        self.assertEqual(len(diagnostics), 1, errors.getvalue())
        (diagnostic,) = diagnostics
        self.assertTrue(diagnostic.startswith(f"detached_runs: {settings}: result_line_chars"), diagnostic)
        self.assertIn("no usable committed value", diagnostic)
        self.assertEqual(self.inputs, [])

    def test_supervisor_keeps_the_result_after_unusable_delivery_config(self) -> None:
        record = self.record(self.fixture.parent)
        path = Path(record["log"]).with_suffix(".json")
        settings = conf.path("detached_runs")
        _ = write_config_fixture(settings, "result_line_chars=bad\n")

        with (patch.object(waiter_fixture, "run_command", return_value=7),
              patch.object(detached_runs, "deliver_in_fresh_process", new=deliver_in_fresh_process),
              patch.object(time, "sleep", side_effect=AssertionError("delivery retried")),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(waiter_fixture.run_and_finish(path), os.EX_CONFIG)

        diagnostics = [line for line in errors.getvalue().splitlines() if not line.startswith("warning: ")]
        self.assertEqual(len(diagnostics), 1, errors.getvalue())
        self.assertIn(f"detached_runs: {settings}: result_line_chars", diagnostics[0])
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["exit_code"], 7)
        self.assertNotIn("delivery", saved)

    def test_alert_retry_reports_each_lookup_failure_once(self) -> None:
        _ = write_config_fixture(self.fixture.root / "conf/detached_runs.conf", "result_push_retries=5\n")
        row = self.fixture.worker()
        record = self.record(row, "alert-lookup-failures")
        path = Path(record["log"]).with_suffix(".json")
        failure = detached_runs.FAILED_RESULT_PUSH + "fixture refusal"
        record.update(status="finished", exit_code=7, delivery=failure, push_alert_delivery=failure)
        write_text_atomic(path, json.dumps(record))
        self.assertIsNotNone(staff.retire(row.id))
        membership = staff.snapshot()
        state_path = self.run_dir / unit_runs.STATE_FILE
        director_state = state_path.read_text()
        write_text_atomic(state_path, "{")
        lookups = 0
        retries = 0

        def read_staff() -> staff.StaffSnapshot:
            nonlocal lookups
            lookups += 1
            if lookups <= 2:
                raise staff.StaffUnreadable(f"fixture staff read {lookups} failed")
            return membership

        def restore_lookup(_seconds: float) -> None:
            nonlocal retries
            retries += 1
            self.assertLessEqual(retries, 4)
            self.assertEqual(worker_lifecycle.read_json_object(path)["push_alert_delivery"], failure)
            if retries == 4:
                write_text_atomic(state_path, director_state)

        with (patch.object(staff, "snapshot", new=read_staff), patch.object(time, "sleep", new=restore_lookup),
              patch.object(send, "send", return_value=send.Result("sent", "director received the alert")) as alert,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            with patch.object(detached_runs, "_wake_finisher"):
                _ = detached_runs._retry_result_delivery(path)  # pyright: ignore[reportPrivateUsage]
            self.finish_retries(path)
        self.assertEqual(retries, 4)
        self.assertEqual(errors.getvalue().count("anomaly:"), 2)
        self.assertIn("fixture staff read 1 failed", errors.getvalue())
        self.assertIn(str(state_path), errors.getvalue())
        alert.assert_called_once()

    def test_alert_retry_distinguishes_an_unreadable_snapshot_from_a_missing_recorded_director(self) -> None:
        _ = write_config_fixture(self.fixture.root / "conf/detached_runs.conf", "result_push_retries=5\n")
        record = self.record(self.fixture.parent, "missing-recorded-director")
        path = Path(record["log"]).with_suffix(".json")
        failure = detached_runs.FAILED_RESULT_PUSH + "fixture refusal"
        record.update(status="finished", exit_code=7, delivery=failure, push_alert_delivery=failure)
        write_text_atomic(path, json.dumps(record))
        membership = staff.snapshot()
        state_path = self.run_dir / unit_runs.STATE_FILE
        director_state = state_path.read_text()
        missing_director = fixture_runtime_id("missing-director")
        write_text_atomic(state_path, json.dumps({"owner_staff_id": missing_director}))
        retries = 0

        def read_staff() -> staff.StaffSnapshot:
            if retries < 2:
                raise staff.StaffUnreadable("fixture staff snapshot failed")
            return membership

        def restore_director(_seconds: float) -> None:
            nonlocal retries
            retries += 1
            self.assertLessEqual(retries, 4)
            if retries == 4:
                write_text_atomic(state_path, director_state)

        with (patch.object(staff, "snapshot", new=read_staff), patch.object(time, "sleep", new=restore_director),
              patch.object(send, "send", return_value=send.Result("sent", "director received the alert")) as alert,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            with patch.object(detached_runs, "_wake_finisher"):
                _ = detached_runs._retry_result_delivery(path)  # pyright: ignore[reportPrivateUsage]
            self.finish_retries(path)
        self.assertEqual(retries, 4)
        self.assertEqual(errors.getvalue().count("anomaly:"), 2)
        self.assertIn("fixture staff snapshot failed", errors.getvalue())
        self.assertIn(f"run owner {missing_director}: unit staff row is unavailable", errors.getvalue())
        alert.assert_called_once()

    def test_result_delivery_matrix(self) -> None:
        all_owners = ("worker", "director", "retired", "self-stop")
        relay_owners = ("worker", "director", "retired")
        remote_owners = ("director", "retired")
        pane_owners = ("worker", "self-stop")
        mismatch = "SendMessage used a different target or payload"
        cases = (
            ("local-sent", all_owners, send.Result("sent", "received"), "sent"),
            ("local-refused", relay_owners, send.RefusedRelayRequest("failed", "fixture refusal"), "retry"),
            ("local-relay-failed", relay_owners, send.Result("failed", mismatch), "receipt"),
            ("pane-launch-failed", pane_owners, send.WorkerResultNotSubmitted("retry", "fixture launch failed"), "retry"),
            ("remote-sent", remote_owners, (0, "SENT: received\n", ""), "sent"),
            ("remote-refused", remote_owners, (2, "REFUSED: fixture refusal\n", ""), "retry"),
            ("remote-relay-failed", remote_owners, (3, f"FAILED: {mismatch}\n", ""), "receipt"),
            ("lost-ssh-reply", remote_owners, (255, "", "connection lost"), "receipt"),
            ("staff-lookup-failed", all_owners, None, "retry"),
            ("pane-unconfirmed", all_owners, send.WorkerResultUnconfirmed("retry", "no receipt"), "receipt"),
        )
        read_staff = staff.authority_snapshot
        director = self.fixture.parent
        for name, owners, first, action in cases:
            for owner in owners:
                recovery_expected = (name == "pane-launch-failed" or name == "staff-lookup-failed" and owner != "director")
                recoveries = (True,) if recovery_expected else (True, False) if action == "retry" else (False,)
                for recovered in recoveries:
                    with self.subTest(outcome=name, owner=owner, recovered=recovered):
                        row = director if owner == "director" else self.fixture.worker()
                        retired_after_input = owner == "retired" and name == "pane-unconfirmed"
                        record = self.record(row, f"matrix-{name}-{owner}-{recovered}")
                        record["pid"] = DEAD_PID
                        if owner in ("retired", "self-stop"):
                            record.update(self_stop=True, stop_reason="The check is obsolete.")
                        if owner == "retired" and not retired_after_input:
                            self.assertIsNotNone(staff.retire(row.id))
                        path = Path(record["log"]).with_suffix(".json")
                        write_text_atomic(path, json.dumps(record))
                        results: list[send.Result] = []
                        alerts: list[str] = []
                        receipt_checks: list[staff.StaffId] = []
                        lookup_failures = 0

                        def lookup_staff() -> staff.StaffSnapshot:
                            nonlocal lookup_failures
                            if first is None and lookup_failures < (1 if recovered else 3):
                                lookup_failures += 1
                                raise staff.StaffUnreadable("fixture staff lookup failed")
                            return read_staff()

                        def transport_result(options: send.Options | None = None) -> send.Result:
                            reply = first
                            if reply is not None and not isinstance(reply, send.Result):
                                assert options is not None
                                message = send.Message(options.to, "detached-runs", name, options.text or "", None)
                                response = (0, "SENT: received\n", "") if results and recovered else reply
                                with patch.object(send, "run", return_value=response):
                                    reply = send.remote(message, "fixture-host", options)
                            elif reply is None or (results and recovered):
                                reply = send.Result("sent", "received")
                            elif isinstance(reply, send.WorkerResultUnconfirmed) and options is not None:
                                reply = send.WorkerMessageUnconfirmed("failed", reply.detail)
                            results.append(reply)
                            return reply

                        def send_result(options: send.Options, *, membership: staff.StaffSnapshot) -> send.Result:
                            del membership
                            self.assertEqual(options.to, director.id)
                            body = options.text or ""
                            if body.startswith(f"Detached run: {path.stem}\n"):
                                self.assertIn(owner, remote_owners)
                                return transport_result(options)
                            alerts.append(body)
                            return send.Result("sent", "alert received")

                        def send_to_worker(member: staff.StaffRow, _membership: staff.StaffSnapshot, _text: str, *,
                                           receipt: send.WorkerResultReceipt, **_options: object) -> send.Result:
                            self.assertEqual(member.id, row.id)
                            self.assertTrue(owner in pane_owners or retired_after_input)
                            self.assertEqual(receipt.worker_only, owner in ("self-stop", "retired"))
                            result = transport_result()
                            if retired_after_input:
                                self.assertIsNotNone(staff.retire(row.id))
                            return result

                        def check_receipt(member: staff.StaffRow, _membership: staff.StaffSnapshot, _marker: str) -> bool:
                            delivery = str(worker_lifecycle.read_json_object(path).get("delivery", ""))
                            if delivery.startswith(detached_runs.UNCONFIRMED_WORKER_RESULT):
                                receipt_checks.append(member.id)
                            return False

                        accepted = action == "sent" or recovered
                        with (patch.object(staff, "authority_snapshot", side_effect=lookup_staff),
                              patch.object(staff, "local_snapshot", new=read_staff),
                              patch.object(send, "_send", side_effect=send_result),
                              patch.object(send, "deliver_worker_text", side_effect=send_to_worker),
                              patch.object(detached_runs, "_result_received", side_effect=check_receipt),
                              patch.object(detached_runs, "_complete_worker_dispatch",
                                           return_value=detached_runs.CompletionReplay.HANDLED),
                              patch.object(waiter_fixture, "run_command", return_value=7),
                              patch.object(time, "sleep") as delay):
                            self.assertEqual(waiter_fixture.run_and_finish(path), int(not accepted))
                            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])

                        attempts = 1 if action != "retry" else (2 if recovered else 3)
                        self.assertEqual(len(results) + lookup_failures, attempts)
                        self.assertEqual(sum(result.outcome == "sent" for result in results), int(accepted))
                        delay_count = 0 if action == "sent" else 1 if recovered or (
                            name == "pane-unconfirmed" and owner in ("worker", "self-stop", "retired")) else 3
                        if action == "retry" and not recovered:
                            delay_count = 2
                        if name == "staff-lookup-failed" and owner == "retired":
                            delay_count = 0
                        self.assertEqual(delay.call_args_list, [call(5)] * delay_count)
                        saved = worker_lifecycle.read_json_object(path)
                        self.assertEqual((saved["status"], saved["exit_code"]), ("finished", 7))
                        self.assertEqual(len(alerts), int(not accepted))
                        self.assertEqual("push_alert_attempted" in saved, not accepted)
                        self.assertEqual("delivered_at" in saved, accepted)
                        if action == "receipt":
                            targets = [director.id] if owner in remote_owners else [row.id]
                            if name == "local-relay-failed" and owner == "worker":
                                targets.append(director.id)
                            if name == "pane-unconfirmed" and owner != "director":
                                checked = [director.id] if retired_after_input else [row.id, row.id]
                                self.assertEqual(receipt_checks, checked)
                            else:
                                self.assertEqual(receipt_checks, targets * 3)
                            self.assertIn("The result may have arrived.", alerts[0])
                            if "relay-failed" in name:
                                self.assertIn(mismatch, alerts[0])
                            if name == "remote-relay-failed":
                                self.assertIn("on fixture-host:", alerts[0])
                        else:
                            self.assertEqual(receipt_checks, [])

    def test_ambiguous_result_push_checks_receipts_and_never_resends(self) -> None:
        director = self.fixture.parent
        cases = (
            ("timeout", send.Result("failed", "timed out after 1 s"), True),
            ("interrupted", TimeoutError("the transport started"), False),
        )
        for name, result, received in cases:
            with self.subTest(name=name):
                record = self.record(director, f"push-{name}")
                path = Path(record["log"]).with_suffix(".json")

                def send_result(options: send.Options) -> send.Result:
                    if (options.text or "").startswith("Detached run: "):
                        pending = worker_lifecycle.read_json_object(path)
                        self.assertTrue(str(pending["delivery"]).startswith(detached_runs.UNCONFIRMED_RESULT_PUSH))
                        if isinstance(result, TimeoutError):
                            raise result
                        return result
                    return send.Result("sent", "director received the alert")

                def first_delivery(record_path: Path) -> int:
                    try:
                        return deliver_in_fixture(record_path)
                    except TimeoutError:
                        return 1

                with (patch.object(send, "send", side_effect=send_result) as push,
                      patch.object(detached_runs, "_result_received", return_value=received) as receipt,
                      patch.object(detached_runs, "deliver_in_fresh_process", side_effect=first_delivery),
                      patch.object(waiter_fixture, "run_command", return_value=7),
                      patch.object(time, "sleep") as delay):
                    self.assertEqual(waiter_fixture.run_and_finish(path), int(not received))
                    self.assertEqual(push.call_count, 1 if received else 2)
                    self.assertEqual(receipt.call_count, 1 if received else 3)
                    self.assertEqual(delay.call_args_list, [call(5)] * (1 if received else 3))
                    if not received:
                        alert = cast(send.Options, push.call_args.args[0])
                        self.assertIn("Result delivery is unconfirmed. The result may have arrived.", alert.text or "")
                        self.assertIn("the transport started", alert.text or "")
                saved = worker_lifecycle.read_json_object(path)
                if received:
                    self.assertEqual(saved["delivery"], f"already delivered: {path.stem}")
                else:
                    self.assertNotIn("delivered_at", saved)
                    self.assertIs(saved["push_alert_attempted"], True)
                    self.assertTrue(str(saved["delivery"]).startswith(detached_runs.UNCONFIRMED_RESULT_PUSH))
                    self.assertIn("the transport started", str(saved["delivery"]))

    def test_publish_finished_preserves_a_concurrent_delivery(self) -> None:
        save_finish_time = detached_runs._save_finish_time  # pyright: ignore[reportPrivateUsage]
        for accepted in (True, False):
            with self.subTest(accepted=accepted):
                record = self.record(self.fixture.parent, f"concurrent-delivery-{accepted}")
                path = Path(record["log"]).with_suffix(".json")
                refusal = send.RefusedRelayRequest("failed", "fixture refusal")
                concurrent = send.Result("sent", "received") if accepted else TimeoutError("reply lost")

                def delivery_before_publish(target: Path) -> detached_runs.RunRecord:
                    stale = save_finish_time(target)
                    self.assertEqual(stale["status"], "running")
                    self.assertEqual(detached_runs.deliver(stale, detached_runs.CompletedCommand(7)),
                                     detached_runs.FAILED_RESULT_PUSH + "failed: fixture refusal")
                    if accepted:
                        self.assertEqual(detached_runs.deliver(stale, detached_runs.CompletedCommand(7)), "sent: received")
                    else:
                        with self.assertRaisesRegex(TimeoutError, "reply lost"):
                            _ = detached_runs.deliver(stale, detached_runs.CompletedCommand(7))
                    return stale

                with (patch.object(send, "send", side_effect=[
                          refusal, concurrent, send.Result("sent", "alert received")]) as push,
                      patch.object(detached_runs, "_save_finish_time", side_effect=delivery_before_publish),
                      patch.object(waiter_fixture, "run_command", return_value=7),
                      patch.object(detached_runs, "_result_received", return_value=False) as receipt,
                      patch.object(time, "sleep") as delay):
                    self.assertEqual(waiter_fixture.run_and_finish(path), int(not accepted))

                saved = worker_lifecycle.read_json_object(path)
                self.assertEqual((saved["status"], saved["exit_code"]), ("finished", 7))
                messages = [cast(send.Options, attempt.args[0]).text or "" for attempt in push.call_args_list]
                self.assertEqual(sum(body.startswith(f"Detached run: {path.stem}\n") for body in messages), 2)
                self.assertEqual(len(messages), 2 if accepted else 3)
                if accepted:
                    self.assertEqual(saved["delivery"], "sent: received")
                    delay.assert_not_called()
                    receipt.assert_not_called()
                else:
                    self.assertTrue(str(saved["delivery"]).startswith(detached_runs.UNCONFIRMED_RESULT_PUSH))
                    self.assertIn("The result may have arrived.", messages[-1])
                    self.assertEqual(receipt.call_count, 3)

    def test_late_pane_delivery_alerts_once_without_resending(self) -> None:
        row = self.fixture.worker("late-pane", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        stage = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        test_worker.DispatchAgent(self.fixture).append(pane, "user", stage.line)
        record = self.record(row)
        record["pane_dispatch_id"] = dispatch
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        self.fixture.world.locations[pane]["agent_status"] = "working"

        with (patch.object(waiter_fixture, "run_command", return_value=0),
              patch.object(detached_runs, "scope_prefix", return_value=[]),
              patch.object(time, "sleep", side_effect=SystemExit("supervisor exited during retry")) as retry_delay):
            with self.assertRaisesRegex(SystemExit, "supervisor exited during retry"):
                _ = waiter_fixture.run_and_finish(path)
        retry_delay.assert_called_once_with(5)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual((saved["status"], saved["exit_code"]), ("finished", 0))
        self.assertTrue(str(saved["delivery"]).startswith(detached_runs.DEFERRED_WORKER_RESULT))
        self.assertNotIn("push_retries", saved)
        self.assertEqual(self.inputs, [])

        self.fixture.world.locations[pane]["agent_status"] = "idle"
        self.defer_transcript = True
        with patch.object(subprocess, "Popen") as spawn:
            self.assertEqual(turn_end.run_finished(row.id, dispatch), detached_runs.CompletionReplay.RETRY)
        spawn.assert_called_once()
        self.assertEqual(self.notices, [])
        argv = cast(list[str], spawn.call_args.args[0])
        with patch.object(detached_runs, "_retry_result_delivery", side_effect=worker_lifecycle.read_json_object) as retry:
            self.assertEqual(detached_runs.main(argv[2:]), 0)
        retry.assert_called_once_with(path)
        saved = worker_lifecycle.read_json_object(path)
        self.assertTrue(str(saved["delivery"]).startswith(detached_runs.UNCONFIRMED_WORKER_RESULT))
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(len(self.notices), 1)
        (recipient, alert), = self.notices
        self.assertEqual(recipient, self.fixture.parent.id)
        self.assertIn(f"Detached run {record['run_id']}. Result delivery is unconfirmed.", alert)
        self.assertIn("exit 0", alert)
        self.assertIs(saved["push_alert_attempted"], True)

        _ = turn_end.run_finished(row.id, dispatch)
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(self.notices, [(recipient, alert)])

    def test_late_pane_delivery_interrupted_after_input_checkpoint_alerts(self) -> None:
        row = self.fixture.worker("late-interruption", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        stage = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        test_worker.DispatchAgent(self.fixture).append(pane, "user", stage.line)
        record = self.record(row)
        record.update(status="finished", exit_code=0, pane_dispatch_id=dispatch, pid=DEAD_PID,
                      delivery=detached_runs.DEFERRED_WORKER_RESULT + "worker is working", completion_pending=True)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        server = self.fixture.world.run
        attempts = 0

        def interrupt_prompt(*arguments: str, deadline: float = math.inf) -> str:
            nonlocal attempts
            if arguments[:3] == ("agent", "prompt", pane):
                attempts += 1
                self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], detached_runs.WORKER_INPUT_CHECKPOINT)
                raise KeyboardInterrupt
            return server(*arguments, deadline=deadline)

        with (patch.object(self.fixture.world, "run", new=interrupt_prompt),
              patch.object(subprocess, "Popen") as spawn):
            with self.assertRaises(KeyboardInterrupt):
                _ = turn_end.run_finished(row.id, dispatch)
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual(saved["delivery"], detached_runs.WORKER_INPUT_CHECKPOINT)
            self.assertNotIn("push_alert_attempted", saved)
            self.assertEqual(self.notices, [])
            spawn.assert_called_once()
            argv = cast(list[str], spawn.call_args.args[0])
            with patch.object(detached_runs, "_retry_result_delivery", side_effect=worker_lifecycle.read_json_object) as retry:
                self.assertEqual(detached_runs.main(argv[2:]), 0)
            retry.assert_called_once_with(path)
            _ = turn_end.run_finished(row.id, dispatch)
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertEqual(attempts, 1)
        (recipient, alert), = self.notices
        self.assertEqual(recipient, self.fixture.parent.id)
        self.assertIn("Result delivery is unconfirmed.", alert)

    def test_late_result_read_error_before_input_keeps_the_result_pending(self) -> None:
        row = self.fixture.worker("late-read-error", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        stage = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        test_worker.DispatchAgent(self.fixture).append(pane, "user", stage.line)
        message = self.run_dir / "done-message.txt"
        _ = message.write_bytes(b"\xff")
        record = self.record(row)
        deferred = detached_runs.DEFERRED_WORKER_RESULT + "worker is working"
        record.update(status="finished", exit_code=0, pane_dispatch_id=dispatch, pid=DEAD_PID,
                      done_message_file=str(message), delivery=deferred, completion_pending=True)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        with patch.object(detached_run_process, "supervises", return_value=True):
            with self.assertRaises(UnicodeDecodeError):
                _ = turn_end.run_finished(row.id, dispatch)
            self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], deferred)
            self.assertEqual(self.notices, [])

        with self.assertRaises(UnicodeDecodeError):
            _ = turn_end.run_finished(row.id, dispatch)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], deferred)
        self.assertNotIn("push_alert_attempted", saved)
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertEqual(self.inputs, [])
        self.assertEqual(self.notices, [])
        write_text_atomic(message, "The fixture passed.")
        _ = turn_end.run_finished(row.id, dispatch)
        self.assertEqual(len(self.inputs), 1)

    def test_late_pane_refusal_leaves_the_live_supervisor_its_retry(self) -> None:
        row = self.fixture.worker("late-refusal", family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        stage = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        test_worker.DispatchAgent(self.fixture).append(pane, "user", stage.line)
        record = self.record(row)
        record["pane_dispatch_id"] = dispatch
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        self.fixture.world.locations[pane]["agent_status"] = "working"
        server = self.fixture.world.run
        attempts = 0

        def defer_before_completion(record_path: Path) -> int:
            code = deliver_in_fixture(record_path)
            saved = worker_lifecycle.read_json_object(record_path)
            self.assertTrue(str(saved["delivery"]).startswith(detached_runs.DEFERRED_WORKER_RESULT))
            self.fixture.world.locations[pane]["agent_status"] = "idle"
            return code

        def refuse_first_prompt(*arguments: str, deadline: float = math.inf) -> str:
            nonlocal attempts
            if arguments[:3] == ("agent", "prompt", pane):
                attempts += 1
                if attempts == 1:
                    raise pane_reader.HerdrCommandNotStarted("fixture refused the prompt")
            return server(*arguments, deadline=deadline)

        def before_retry(_delay: float) -> None:
            saved = worker_lifecycle.read_json_object(path)
            self.assertTrue(str(saved["delivery"]).startswith(detached_runs.FAILED_WORKER_SUBMISSION))
            self.assertNotIn("push_retries", saved)
            self.assertNotIn("push_alert_attempted", saved)
            self.assertEqual(self.inputs, [])
            self.assertEqual(self.notices, [])

        with (patch.object(waiter_fixture, "run_command", return_value=0),
              patch.object(detached_runs, "scope_prefix", return_value=[]),
              patch.object(detached_runs, "deliver_in_fresh_process", side_effect=defer_before_completion),
              patch.object(detached_run_process, "supervises", return_value=True) as live,
              patch.object(self.fixture.world, "run", side_effect=refuse_first_prompt),
              patch.object(time, "sleep", side_effect=before_retry) as delay):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        live.assert_not_called()
        delay.assert_called_once_with(5)
        self.assertEqual(attempts, 2)
        self.assertEqual(len(self.inputs), 1)
        self.assertFalse(any(text.startswith(f"Detached run {record['run_id']}.") for _, text in self.notices))
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], f"sent: worker {row.name} at {pane}")
        self.assertNotIn("push_alert_attempted", saved)

    def test_reaper_alerts_after_the_supervisor_exits_during_a_retry_delay(self) -> None:
        record = self.record(self.fixture.parent, "orphan-during-delay")
        path = Path(record["log"]).with_suffix(".json")
        refusal = send.RefusedRelayRequest("failed", "fixture refusal")

        def exit_during_delay(_delay: float) -> None:
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual(saved["status"], "finished")
            self.assertNotIn("ended", saved)
            with patch.object(detached_run_process, "supervises", return_value=True) as live:
                self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
                live.assert_called_once()
            self.assertNotIn("push_alert_attempted", worker_lifecycle.read_json_object(path))
            raise SystemExit("supervisor exited during retry delay")

        with (patch.object(send, "send", side_effect=[refusal, send.Result("sent", "alert received")]) as push,
              patch.object(waiter_fixture, "run_command", return_value=7),
              patch.object(time, "sleep", side_effect=exit_during_delay) as delay):
            with self.assertRaisesRegex(SystemExit, "supervisor exited during retry delay"):
                _ = waiter_fixture.run_and_finish(path)
            with patch.object(detached_run_process, "supervises", return_value=False) as gone:
                self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
                gone.assert_called_once()
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])

        delay.assert_called_once_with(5)
        self.assertEqual(push.call_count, 2)
        alert = cast(send.Options, push.call_args.args[0])
        self.assertEqual(alert.to, self.fixture.parent.id)
        self.assertIn("Result delivery failed.", alert.text or "")
        saved = worker_lifecycle.read_json_object(path)
        self.assertIs(saved["push_alert_attempted"], True)
        self.assertNotIn("delivered_at", saved)

    def test_reaper_recovers_an_interrupted_alert(self) -> None:
        record = self.record(self.fixture.parent, "interrupted-alert")
        record.update(status="finished", pid=DEAD_PID, exit_code=7,
                      delivery=detached_runs.FAILED_RESULT_PUSH + "fixture refusal")
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        attempts = 0

        def alert_director(options: send.Options) -> send.Result:
            nonlocal attempts
            self.assertEqual(options.to, self.fixture.parent.id)
            self.assertNotIn("push_alert_attempted", worker_lifecycle.read_json_object(path))
            with path.with_name(f".{path.stem}.delivery.lock").open("r") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            attempts += 1
            return send.Result("sent", "director received the alert")

        def save_alert(target: Path, text: str) -> None:
            if target == path and attempts == 1 and '"push_alert_attempted": true' in text:
                raise SystemExit("process exited before it saved the alert outcome")
            write_text_atomic(target, text)

        with (patch.object(send, "send", side_effect=alert_director),
              patch.object(detached_runs, "write_text_atomic", side_effect=save_alert),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            self.assertNotIn("push_alert_attempted", worker_lifecycle.read_json_object(path))
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            self.assertIs(worker_lifecycle.read_json_object(path)["push_alert_attempted"], True)
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertIn("process exited before it saved the alert outcome", errors.getvalue())
        self.assertEqual(attempts, 2)

    def test_reaper_confirms_an_unconfirmed_result_before_alerting(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        record = self.record(row, "receipt-before-alert")
        record.update(status="finished", pid=DEAD_PID, exit_code=7)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        self.interrupt_after_input = True

        with patch.object(send, "send") as alert:
            with self.assertRaisesRegex(SystemExit, "interrupted after pane input"):
                _ = detached_runs.deliver(record, detached_runs.CompletedCommand(7))
            pending = worker_lifecycle.read_json_object(path)
            self.assertTrue(str(pending["delivery"]).startswith(detached_runs.UNCONFIRMED_WORKER_RESULT))
            self.assertIn("interrupted after pane input", str(pending["delivery"]))
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        alert.assert_not_called()
        self.assertEqual(len(self.inputs), 1)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], f"already delivered: {path.stem}")
        self.assertIn("delivered_at", saved)
        self.assertNotIn("push_alert_attempted", saved)

    def test_reap_saves_finished_before_a_staff_lookup_fails(self) -> None:
        row = self.fixture.worker(family="codex")
        record = self.record(row, "orphan-lookup")
        finished_at = "2026-11-19T13:00:00+00:00"
        record.update(pid=DEAD_PID, exit_code=9, finished_at=finished_at)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        def unreadable_staff() -> staff.StaffSnapshot:
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual((saved["status"], saved["exit_code"], saved["finished_at"]),
                             ("finished", 9, finished_at))
            self.assertTrue(str(saved["delivery"]).startswith(detached_runs.DEFERRED_WORKER_RESULT))
            raise staff.StaffUnreadable("fixture staff lookup failed")

        def lookup_staff() -> staff.StaffSnapshot:
            if worker_lifecycle.read_json_object(path)["delivery"] == detached_runs.ORPHAN_RESULT_PENDING:
                return unreadable_staff()
            return staff.local_snapshot()

        with (patch.object(staff, "snapshot", side_effect=lookup_staff) as lookup,
              patch.object(send, "send", return_value=send.Result("sent", "alert received")) as alert,
              patch.object(detached_runs, "_retry_result_delivery") as retry):
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [path.stem])
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertEqual(lookup.call_count, 2)
        alert.assert_not_called()
        retry.assert_not_called()
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["status"], "finished")
        self.assertEqual(saved["delivery"], detached_runs.ORPHAN_RESULT_PENDING)
        self.fixture.world.add(row, "w1:p1", family="codex")
        self.assertIsInstance(detached_runs.submit_finished_worker_result(self.run_dir, row,
            worker_input=detached_runs.WorkerResultInput.TYPE), detached_runs.ConfirmedPaneResult)

    def test_reap_retries_a_stopped_run_without_delivery_after_a_staff_read_failure(self) -> None:
        record = self.record(self.fixture.parent, "orphan-stop-staff-read")
        record.update(pid=DEAD_PID, exit_code=143, stop_pass_requested=True, stop_reason="fixture stop")
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        read_staff = staff.snapshot
        failures = 0

        def read_staff_after_failure() -> staff.StaffSnapshot:
            nonlocal failures
            if failures < 2:
                failures += 1
                raise staff.StaffUnreadable("fixture staff lookup failed")
            return read_staff()

        with (patch.object(staff, "snapshot", new=read_staff_after_failure),
              patch.object(send, "send", return_value=send.Result("sent", "director received the result")) as push,
              contextlib.redirect_stderr(io.StringIO()), patch.object(subprocess, "Popen") as spawn):
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [path.stem])
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual(saved["status"], "finished")
            self.assertIs(saved["completion_pending"], True)
            self.assertNotIn("delivery", saved)
            push.assert_not_called()
            spawn.assert_called_once()
            argv = cast(list[str], spawn.call_args.args[0])
            self.assertEqual(argv[2:4], ["deliver-deferred", str(path)])
            with patch.object(time, "sleep") as delay, patch.object(detached_runs, "_wake_finisher") as wake:
                self.assertEqual(detached_runs.main(argv[2:]), 0)
                wake.assert_called_once_with(record=path)
                self.finish_retries(path)
            delay.assert_not_called()

        self.assertEqual(failures, 2)
        push.assert_called_once()
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], "sent: director received the result")
        self.assertIs(saved["completion_pending"], False)

    def test_reap_alerts_when_a_stopped_runs_worker_retires_before_delivery(self) -> None:
        row = self.fixture.worker()
        record = self.record(row, "orphan-stop-retired-before-delivery")
        record.update(pid=DEAD_PID, exit_code=143, stop_pass_requested=True, stop_reason="fixture stop")
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        def receive_alert(options: send.Options) -> send.Result:
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual(saved["push_alert_delivery"], saved["delivery"])
            self.assertEqual(options.to, self.fixture.parent.id)
            self.assertIn("Result delivery failed.", options.text or "")
            self.assertIn("exit 143", options.text or "")
            return send.Result("sent", "director received the alert")

        with (patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("fixture staff lookup failed")),
              patch.object(subprocess, "Popen") as spawn, contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [path.stem])
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["status"], "finished")
        self.assertIs(saved["completion_pending"], True)
        self.assertNotIn("delivery", saved)
        spawn.assert_called_once()
        argv = cast(list[str], spawn.call_args.args[0])
        self.assertIsNotNone(staff.retire(row.id))

        with (patch.object(time, "sleep") as delay,
              patch.object(send, "send", side_effect=receive_alert) as alert):
            self.assertEqual(detached_runs.main(argv[2:]), 0)
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        alert.assert_called_once()
        delay.assert_not_called()
        saved = worker_lifecycle.read_json_object(path)
        self.assertIs(saved["push_alert_attempted"], True)
        self.assertNotIn("push_alert_delivery", saved)

    def test_reap_alerts_once_when_a_director_result_push_fails(self) -> None:
        for retired in (False, True):
            with self.subTest(retired=retired):
                row = self.fixture.worker() if retired else self.fixture.parent
                record = self.record(row, f"orphan-director-result-{retired}")
                record.update(pid=DEAD_PID, exit_code=7)
                if retired:
                    record.update(self_stop=True, stop_reason="The check is obsolete.")
                    self.assertIsNotNone(staff.retire(row.id))
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))

                refusal = send.RefusedRelayRequest("failed", "fixture refusal")
                with (patch.object(send, "send", side_effect=[
                          refusal, send.Result("sent", "alert received")]) as push,
                      patch.object(detached_runs, "_retry_result_delivery") as retry):
                    self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [path.stem])
                    self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
                retry.assert_not_called()
                self.assertEqual(push.call_count, 2)
                result, alert = [cast(send.Options, attempt.args[0]) for attempt in push.call_args_list]
                self.assertEqual(result.to, self.fixture.parent.id)
                self.assertEqual(alert.to, self.fixture.parent.id)
                self.assertIn(f"Detached run: {path.stem}", result.text or "")
                self.assertIn("Result delivery failed.", alert.text or "")
                self.assertIn("exit 7", alert.text or "")
                saved = worker_lifecycle.read_json_object(path)
                self.assertEqual(saved["status"], "finished")
                self.assertEqual(saved["delivery"], detached_runs.FAILED_RESULT_PUSH + "failed: " + refusal.detail)
                self.assertIs(saved["push_alert_attempted"], True)
                self.assertNotIn("push_retries", saved)
                self.assertNotIn("delivered_at", saved)

    def test_remote_staff_lookup_failure_precedes_the_result_checkpoint(self) -> None:
        record = self.record(self.fixture.parent, "remote-staff-lookup")
        path = Path(record["log"]).with_suffix(".json")
        membership = staff.snapshot()
        error = f"{staff.OWNER_MACHINE} not reached"

        def fail_lookup(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertIn("show --snapshot", command[-1])
            self.assertNotIn("delivery", worker_lifecycle.read_json_object(path))
            return subprocess.CompletedProcess(command, 255, stdout="", stderr="connection lost")

        # Keep the fixture's local read separate from the remote staff read.
        with (patch.object(staff, "local_snapshot", return_value=membership),
              patch.object(staff, "is_owner", return_value=False),
              patch.object(subprocess, "run", side_effect=fail_lookup) as remote,
              patch.object(send, "send") as push):
            self.assertEqual(detached_runs.deliver(record, detached_runs.CompletedCommand(7)),
                             detached_runs.FAILED_RESULT_PUSH + error)
        remote.assert_called_once()
        push.assert_not_called()
        self.assertNotIn("delivered_at", worker_lifecycle.read_json_object(path))

    def test_supervisor_retries_after_staff_lookup_fails_before_the_send(self) -> None:
        record = self.record(self.fixture.parent)
        path = Path(record["log"]).with_suffix(".json")
        snapshot = staff.local_snapshot()

        def check_failure(_delay: float) -> None:
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual((saved["status"], saved["exit_code"]), ("finished", 9))
            self.assertEqual(saved["delivery"], detached_runs.FAILED_RESULT_PUSH + "fixture staff lookup failed")

        with (patch.object(staff, "snapshot", side_effect=[
                  staff.StaffUnreadable("fixture staff lookup failed"), snapshot]),
              patch.object(send, "send", return_value=send.Result("sent", "result received")) as push,
              patch.object(time, "sleep", side_effect=check_failure) as delay,
              patch.object(waiter_fixture, "run_command", return_value=9)):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        delay.assert_called_once_with(5)
        push.assert_called_once()
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], "sent: result received")

    def test_supervisor_retries_successful_delivery_exit_without_an_outcome(self) -> None:
        record = self.record(self.fixture.parent, "missing-outcome")
        path = Path(record["log"]).with_suffix(".json")
        with (patch.object(detached_runs, "deliver_in_fresh_process", return_value=0),
              patch.object(waiter_fixture, "run_command", return_value=0),
              patch.object(time, "sleep") as delay,
              patch.object(send, "send", return_value=send.Result("sent", "director received the result")) as push):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        push.assert_called_once()
        delay.assert_called_once_with(5)
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], "sent: director received the result")

    def test_supervisor_retries_a_worker_lock_held_at_first_delivery(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        record = self.record(row)
        record["pane_dispatch_id"] = ""
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        def first_delivery(target: Path) -> int:
            with worker_panes.worker_id_lock(row.id):
                code = deliver_in_fixture(target)
            saved = worker_lifecycle.read_json_object(target)
            self.assertEqual(saved.get("delivery"), detached_runs.WORKER_INPUT_LOCK_HELD)
            self.assertEqual(self.inputs, [])
            return code

        def before_retry(_seconds: float) -> None:
            saved = worker_lifecycle.read_json_object(path)
            self.assertIs(saved.get("completion_pending"), True)
            self.assertNotIn("push_retries", saved)

        with (patch.object(detached_runs, "deliver_in_fresh_process", new=first_delivery),
              patch.object(waiter_fixture, "run_command", return_value=0),
              patch.object(turn_end, "run_finished", return_value=detached_runs.CompletionReplay.RETRY),
              patch.object(time, "sleep", side_effect=before_retry) as delay):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        delay.assert_called_once_with(5)
        self.assertEqual(len(self.inputs), 1)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], f"sent: worker {row.name} at {pane}")
        self.assertNotIn("push_retries", saved)

    def test_waiter_ends_when_the_completion_waits_on_a_worker_that_is_not_in_a_turn(self) -> None:
        statuses: tuple[herdr.AgentStatus | None, ...] = (
            None, herdr.AgentStatus.IDLE, herdr.AgentStatus.DONE, herdr.AgentStatus.WORKING)
        for index, status in enumerate(statuses):
            with self.subTest(status=status):
                row = self.fixture.worker(family="codex")
                pane = f"w1:p{index}"
                record = self.record(row, f"reply-wait-{index}")
                record.update(status="finished", exit_code=0, completion_pending=True, shell_waiter=True,
                              delivery=f"sent: worker {row.name} at {pane}")
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))
                observed = (worker_panes.ClosedWorker(row) if status is None
                            else worker_panes.OpenWorker(row, pane, f"terminal-{pane}", status))

                with (patch.object(turn_end, "run_finished",
                                   return_value=detached_runs.CompletionReplay.RETRY) as finished,
                      patch.object(worker_panes, "observe_worker", return_value=observed),
                      patch.object(time, "sleep") as delay):
                    expected = detached_runs.FINISH_RETRY if status == herdr.AgentStatus.WORKING else 0
                    self.assertEqual(waiter_fixture.finish(path, 0), expected)
                finished.assert_called_once()
                delay.assert_not_called()
                self.assertIs(worker_lifecycle.read_json_object(path)["completion_pending"], True)

    def test_supervisor_completes_a_stopped_run_with_no_delivery_outcome(self) -> None:
        record = self.record(self.fixture.parent, "stopped-without-outcome")
        record.update(stop_pass_requested=True, stop_reason="fixture stop")
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        def finish_without_delivery(target: Path) -> int:
            saved = worker_lifecycle.read_json_object(target)
            saved.update(status="finished", completion_pending=True)
            write_text_atomic(target, json.dumps(saved))
            return 0

        with (patch.object(detached_runs, "deliver_in_fresh_process", new=finish_without_delivery),
              patch.object(waiter_fixture, "run_command", return_value=143),
              patch.object(detached_runs, "_stopped_group_has_ended", return_value=True),
              patch.object(send, "send", return_value=send.Result("sent", "director received the result")) as push):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        push.assert_called_once()
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], "sent: director received the result")

    def test_finish_confirms_a_stop_saved_before_the_exit(self) -> None:
        record = self.record(self.fixture.parent, "late-stop")
        record.update(stop_pass_requested=True, stop_reason="fixture stop", command_group=DEAD_PID)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        with (patch.object(waiter_fixture, "run_command", return_value=143),
              patch.object(detached_runs, "_finish_stopped_group", side_effect=[False, True]),
              patch.object(time, "sleep") as delay,
              patch.object(send, "send", return_value=send.Result("sent", "director received the result")) as push):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        delay.assert_called_once_with(5)
        push.assert_called_once()
        summary = worker_lifecycle.read_json_object(path)
        self.assertEqual((summary["status"], summary["exit_code"], summary["delivery"]),
                         ("finished", 143, "sent: director received the result"))

    def test_deliver_reports_contention_when_no_delivery_outcome_exists(self) -> None:
        record = self.record(self.fixture.parent, "contended-first-delivery")
        path = Path(record["log"]).with_suffix(".json")
        with patch.object(send, "send", return_value=send.Result("sent", "director received the result")) as push:
            with path.with_name(f".{path.stem}.transport.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.assertEqual(detached_runs.main(["deliver", str(path)]), 1)
                push.assert_not_called()
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
        push.assert_called_once()
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], "sent: director received the result")

    def test_a_held_worker_lock_does_not_spend_the_relay_retry_budget(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        record = self.record(row)
        record["pane_dispatch_id"] = ""
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        def refuse_first_delivery(target: Path) -> int:
            saved = worker_lifecycle.read_json_object(target)
            saved["delivery"] = detached_runs.FAILED_RESULT_PUSH + "fixture first relay failed"
            write_text_atomic(target, json.dumps(saved))
            return 1

        checks = 0
        with contextlib.ExitStack() as worker_lock:
            def wait_for_retry(_seconds: float) -> None:
                nonlocal checks
                checks += 1
                self.assertLessEqual(checks, 2)
                self.assertEqual(worker_lifecycle.read_json_object(path)["push_retries"], 1)
                if checks == 1:
                    _ = worker_lock.enter_context(worker_panes.worker_id_lock(row.id))
                else:
                    worker_lock.close()

            with (patch.object(detached_runs, "deliver_in_fresh_process", new=refuse_first_delivery),
                  patch.object(waiter_fixture, "run_command", return_value=0),
                  patch.object(time, "sleep", side_effect=wait_for_retry)):
                self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        self.assertEqual(checks, 2)
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], f"sent: worker {row.name} at {pane}")

    def test_reap_preserves_the_alert_when_the_supervisor_exits_after_worker_retirement(self) -> None:
        row = self.fixture.worker()
        record = self.record(row, "retirement-before-finished")
        record["pid"] = DEAD_PID
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        def deliver_then_exit(target: Path) -> int:
            saved = worker_lifecycle.read_json_object(target)
            self.assertEqual((saved["status"], saved["exit_code"]), ("finished", 7))
            self.assertIsNotNone(staff.retire(row.id))
            _ = deliver_in_fixture(target)
            raise SystemExit("supervisor exited after delivery")

        with (patch.object(detached_runs, "deliver_in_fresh_process", new=deliver_then_exit),
              contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(waiter_fixture.finish(path, 7), detached_runs.FINISH_RETRY)

        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["status"], "finished")
        self.assertEqual(saved.get("push_alert_delivery"), saved["delivery"])

        refusal = send.RefusedRelayRequest("failed", "director is unavailable")
        accepted = send.Result("sent", "director received the alert")
        with (patch.object(send, "send", side_effect=[refusal, accepted]) as alert,
              patch.object(subprocess, "Popen") as spawn, contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            self.assertEqual(detached_runs.prune_finished(path.parent), [])
            self.assertTrue(Path(record["log"]).is_file())
            spawn.assert_called_once()
            argv = cast(list[str], spawn.call_args.args[0])
            self.assertEqual(detached_runs.main(argv[2:]), 0)
        self.assertEqual(alert.call_count, 2)
        options = cast(send.Options, alert.call_args.args[0])
        self.assertEqual(options.to, self.fixture.parent.id)
        self.assertIn("exit 7", options.text or "")
        self.assertIs(worker_lifecycle.read_json_object(path)["push_alert_attempted"], True)
        self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])

    def test_reap_delivers_the_confirmed_result_even_when_a_newer_run_exists(self) -> None:
        row = self.fixture.worker()
        older = self.record(row, "older-confirmed-result")
        older.update(pid=DEAD_PID, exit_code=7)
        newer = self.record(row, "newer-without-result")
        newer.update(pid=DEAD_PID, started_at=older["started_at"] + 1)
        path = Path(older["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(older))
        write_text_atomic(Path(newer["log"]).with_suffix(".json"), json.dumps(newer))
        self.assertIsNotNone(staff.retire(row.id))

        def accept_alert(options: send.Options) -> send.Result:
            self.assertEqual(options.to, self.fixture.parent.id)
            self.assertIn(path.stem, options.text or "")
            self.assertIn("exit 7", options.text or "")
            self.assertNotIn(path.stem, detached_runs.prune_finished(path.parent))
            self.assertTrue(path.is_file())
            self.assertTrue(Path(older["log"]).is_file())
            return send.Result("sent", "director received the alert")

        with (patch.object(send, "send", side_effect=accept_alert) as alert,
              patch.object(subprocess, "Popen") as spawn, contextlib.redirect_stderr(io.StringIO())):
            self.assertCountEqual(detached_runs.reap_orphans(str(self.run_dir)), [path.stem, newer["run_id"]])
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        alert.assert_called_once()
        spawn.assert_not_called()
        self.assertIn(path.stem, detached_runs.prune_finished(path.parent))

    def test_reap_recovers_a_confirmed_result_previously_marked_superseded(self) -> None:
        row = self.fixture.worker()
        record = self.record(row, "confirmed-result-marked-superseded")
        record.update(pid=DEAD_PID, status="finished", exit_code=0, completion_pending=False,
                      ended="supervisor gone", delivery=detached_runs.SUPERSEDED_ORPHAN_DELIVERY)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        self.assertIsNotNone(staff.retire(row.id))

        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        self.assertTrue(path.is_file())
        with patch.object(send, "send", return_value=send.Result("sent", "director received the alert")) as alert:
            detached_runs.reap_orphan(path)
            detached_runs.reap_orphan(path)
        alert.assert_called_once()
        options = cast(send.Options, alert.call_args.args[0])
        self.assertEqual(options.to, self.fixture.parent.id)
        self.assertIn("exit 0", options.text or "")
        self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])

    def test_supervisor_alerts_the_director_when_a_busy_worker_retires(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        self.fixture.world.locations[pane]["agent_status"] = "working"
        record = self.record(row, "retired-before-retry")
        record.update(pane_dispatch_id="", shell_waiter=True)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        def retire_worker(_seconds: float) -> None:
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual((saved["status"], saved["delivery"]), ("finished", detached_runs.BUSY_WORKER_RESULT))
            self.fixture.world.remove_pane(pane)
            self.assertIsNotNone(staff.retire(row.id))

        def receive_alert(options: send.Options) -> send.Result:
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual(saved["push_alert_delivery"], saved["delivery"])
            self.assertEqual(options.to, self.fixture.parent.id)
            self.assertEqual(options.key, f"detached-result-alert:{path.stem}")
            self.assertTrue(options.once_per_key)
            self.assertIn("exit 7", options.text or "")
            self.assertIn(row.name, options.text or "")
            return send.Result("sent", "director received the alert")

        with (patch.object(waiter_fixture, "run_command", return_value=7),
              patch.object(time, "sleep", side_effect=retire_worker) as delay,
              patch.object(send, "send", side_effect=receive_alert) as alert):
            _ = waiter_fixture.run_and_finish(path)
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        alert.assert_called_once()
        delay.assert_called_once_with(5)
        self.assertEqual(self.inputs, [])
        self.assertEqual(self.notices, [])
        saved = worker_lifecycle.read_json_object(path)
        self.assertIs(saved["push_alert_attempted"], True)
        self.assertNotIn("push_alert_delivery", saved)
        self.assertNotIn("push_retries", saved)

    def test_prune_removes_the_run_after_the_director_accepts_a_retirement_alert(self) -> None:
        row = self.fixture.worker()
        record = self.record(row, "accepted-retirement-alert")
        log = Path(record["log"])
        path = log.with_suffix(".json")
        failure = detached_runs.FAILED_RESULT_PUSH + f"{row.name}: detached run has no worker or director staff row"
        record.update(status="finished", exit_code=7, completion_pending=True, pid=DEAD_PID,
                      delivery=failure, push_alert_delivery=failure)
        write_text_atomic(path, json.dumps(record))
        self.assertIsNotNone(staff.retire(row.id))
        self.assertEqual(detached_runs.prune_finished(path.parent), [])
        self.assertTrue(log.is_file())
        with patch.object(send, "send", return_value=send.Result("sent", "director received the alert")) as alert:
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        alert.assert_called_once()
        self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])
        self.assertFalse(path.exists())
        self.assertFalse(log.exists())

    def test_finish_settles_the_pending_result_when_neither_owner_nor_director_remains(self) -> None:
        row = self.fixture.worker()
        record = self.record(row, "retirement-without-director")
        record.update(status="finished", shell_waiter=True, exit_code=7, completion_pending=True,
                      director_dir=str(self.fixture.root / "retired-director"),
                      delivery=detached_runs.BUSY_WORKER_RESULT, push_alert_delivery="pending alert")
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        self.assertIsNotNone(staff.retire(row.id))
        with patch.object(send, "send") as push:
            self.assertEqual(waiter_fixture.finish(path, 7), 0)
        push.assert_not_called()
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], "nothing delivered: the run has no staff row")
        self.assertIs(saved["completion_pending"], False)
        self.assertNotIn("push_alert_delivery", saved)

    def test_supervisor_retries_a_self_stop_after_the_workers_pane_closes(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        self.fixture.world.remove_pane(pane)
        record = self.record(row)
        record.update(self_stop=True, stop_pass_requested=True, stop_reason="fixture stop", pane_dispatch_id="")
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        def reopen_pane(_seconds: float) -> None:
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual(saved.get("delivery"), detached_runs.WORKER_CLOSED_RESULT)
            self.assertNotIn("push_retries", saved)
            self.fixture.world.add(row, pane, family="codex")

        with (patch.object(waiter_fixture, "run_command", return_value=143),
              patch.object(detached_runs, "_stopped_group_has_ended", return_value=True),
              patch.object(turn_end, "run_finished", return_value=detached_runs.CompletionReplay.RETRY),
              patch.object(time, "sleep", side_effect=reopen_pane) as delay):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        delay.assert_called_once_with(5)
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], f"sent: worker {row.name} at {pane}")

    def test_supervisor_retries_if_the_delivery_process_exits_before_the_send(self) -> None:
        for launched in (False, True):
            with self.subTest(launched=launched):
                record = self.record(self.fixture.parent, f"delivery-start-{launched}")
                path = Path(record["log"]).with_suffix(".json")

                def delivery_process(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    if not launched:
                        raise FileNotFoundError(2, "fixture launch error", command[0])
                    return subprocess.CompletedProcess(command, 1, stderr="fixture process error\n")

                def first_delivery(record_path: Path) -> int:
                    with patch.object(subprocess, "run", side_effect=delivery_process):
                        return deliver_in_fresh_process(record_path)

                def check_failure(_delay: float) -> None:
                    saved = worker_lifecycle.read_json_object(path)
                    self.assertEqual((saved["status"], saved["exit_code"]), ("finished", 9))
                    self.assertTrue(str(saved["delivery"]).startswith(detached_runs.FAILED_RESULT_PUSH))
                    self.assertIn("fixture process error" if launched else "fixture launch error", str(saved["delivery"]))

                with (patch.object(detached_runs, "deliver_in_fresh_process", side_effect=first_delivery),
                      patch.object(send, "send", return_value=send.Result("sent", "result received")) as push,
                      patch.object(time, "sleep", side_effect=check_failure) as delay,
                      patch.object(waiter_fixture, "run_command", return_value=9)):
                    self.assertEqual(waiter_fixture.run_and_finish(path), 0)
                delay.assert_called_once_with(5)
                push.assert_called_once()
                self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], "sent: result received")

    def test_start_does_not_wait_for_another_runs_push_retry(self) -> None:
        director = self.fixture.parent
        record = self.record(director, "old-result")
        path = Path(record["log"]).with_suffix(".json")
        record["tree_key"] = "private-tree"
        write_text_atomic(path, json.dumps(record))

        def start_during_delay(_delay: float) -> None:
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual((saved["status"], saved["exit_code"]), ("finished", 9))
            for lock_path in (path.with_suffix(".completion.lock"), path.parent / ".start.lock",
                              path.with_name(f".{path.stem}.delivery.lock"), path.with_suffix(".record.lock")):
                with lock_path.open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(detached_runs.live_runs(path.parent, director.name), [])
            with patch.object(detached_run_process, "supervises", return_value=True):
                self.assertEqual(detached_runs.main(["start", "--session-dir", str(self.run_dir), "--", "true"]), 0)

        refusal = send.Result("refused", "fixture refusal")
        accepted = send.Result("sent", "result received")
        with (patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": director.current_session}),
              patch.object(treekey, "tree_key", return_value="private-tree"),
              patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=DEAD_PID)) as spawn,
              patch.object(send, "send", side_effect=[refusal, accepted]),
              patch.object(waiter_fixture, "run_command", return_value=9),
              patch.object(time, "sleep", side_effect=start_during_delay) as delay):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        spawn.assert_called_once()
        self.assertEqual(Path(cast(str, spawn.call_args.args[0][0])).name, "detached_wait.sh")
        delay.assert_called_once_with(5)

    def test_start_leaves_an_older_alert_for_a_detached_process(self) -> None:
        director = self.fixture.parent
        record = self.record(director, "older-alert")
        path = Path(record["log"]).with_suffix(".json")
        failure = detached_runs.FAILED_RESULT_PUSH + "fixture refusal"
        record.update(status="finished", pid=DEAD_PID, exit_code=7, delivery=failure)
        write_text_atomic(path, json.dumps(record))
        relay = self.record(director, "older-relay")
        relay.update(status="finished", pid=DEAD_PID, exit_code=7, completion_pending=True, pane_dispatch_id="",
                     delivery=detached_runs.ORPHAN_RESULT_PENDING)
        relay_path = Path(relay["log"]).with_suffix(".json")
        write_text_atomic(relay_path, json.dumps(relay))

        with (patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": director.current_session}),
              patch.object(treekey, "tree_key", return_value="private-tree"),
              patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=0, wait=lambda: 0)) as spawn,
              patch.object(send, "send", return_value=send.Result("sent", "director received the message")) as push):
            self.assertEqual(detached_runs.main(["start", "--session-dir", str(self.run_dir), "--", "true"]), 0)
            push.assert_not_called()
            self.assertEqual(worker_lifecycle.read_json_object(path)["push_alert_delivery"], failure)
            self.assertEqual(worker_lifecycle.read_json_object(relay_path)["delivery"], detached_runs.RESULT_RELAY_PENDING)
            supervisor, alert_helper, relay_helper = spawn.call_args_list
            self.assertEqual(Path(cast(str, supervisor.args[0][0])).name, "detached_wait.sh")
            for helper, expected in ((alert_helper, [str(path)]), (relay_helper, [str(relay_path), "--complete"])):
                self.assertTrue(helper.kwargs["start_new_session"])
                argv = cast(list[str], helper.args[0])
                self.assertEqual(argv[2:], ["deliver-deferred", *expected])
                self.assertEqual(detached_runs.main(argv[2:]), 0)
        self.assertEqual(push.call_count, 2)
        self.assertNotIn("push_alert_delivery", worker_lifecycle.read_json_object(path))
        saved_relay = worker_lifecycle.read_json_object(relay_path)
        self.assertEqual(saved_relay["delivery"], "sent: director received the message")
        self.assertIs(saved_relay["completion_pending"], False)

    def test_a_failed_completion_event_keeps_other_orphans_and_retries_next_pass(self) -> None:
        row = self.fixture.worker(family="codex")
        records = [self.record(row, name) for name in ("first-result", "second-result")]
        for record in records:
            record["pid"] = DEAD_PID
            record["command"] = ["echo", record["run_id"]]
            write_text_atomic(Path(record["log"]).with_suffix(".json"), json.dumps(record))
        complete = turn_end.run_finished
        calls: list[str] = []

        def fail_once(owner: staff.StaffId) -> detached_runs.CompletionReplay:
            calls.append(owner)
            runs = self.run_dir / detached_runs.DETACHED_RUNS_DIR
            with (runs / ".start.lock").open("a") as admission:
                fcntl.flock(admission, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if len(calls) == 1:
                raise ValueError("director unavailable")
            return complete(owner)

        with patch.object(turn_end, "run_finished", side_effect=fail_once), contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), ["first-result", "second-result"])
            self.assertEqual(len(calls), 2)
            self.assertEqual(errors.getvalue().count("anomaly:"), 1)
            self.assertIn("director unavailable", errors.getvalue())
            pending = cast(dict[str, object], json.loads(Path(records[0]["log"]).with_suffix(".json").read_text()))
            self.assertTrue(pending["completion_pending"])
            with patch.object(detached_run_process, "supervisor_match", return_value=True) as supervisor_match:
                self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
                self.assertEqual(len(calls), 2)
                supervisor_match.assert_called_once_with(DEAD_PID, Path(records[0]["log"]).with_suffix(".json"))
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            self.assertEqual(len(calls), 3)
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            self.assertEqual(len(calls), 3)
        self.assertEqual(len(self.notices), 2)
        for record in records:
            finished = cast(dict[str, object], json.loads(Path(record["log"]).with_suffix(".json").read_text()))
            self.assertEqual(finished["status"], "finished")
            self.assertFalse(finished["completion_pending"])

    def test_delayed_transcript_publication_confirms_one_submission(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        record = self.record(row)
        self.defer_transcript = True
        read_records = worker_admission.transcript_stream_records

        # Publish the input after the confirmation scan reaches the end of the stream.
        def delayed_records(stream: BinaryIO, *, offset: int = 0,
                            boundary: worker_admission.TranscriptRecordBoundary = worker_admission.TranscriptRecordBoundary.ALL_RECORDS,
                            ) -> Iterator[dict[str, object] | worker_admission.TornTranscriptRecord]:
            yield from read_records(stream, offset=offset, boundary=boundary)
            for pending_source, entry in self.pending_transcripts:
                write_text_atomic(pending_source, pending_source.read_text() + entry)
            self.pending_transcripts.clear()

        with (patch.object(worker_admission, "transcript_stream_records", delayed_records),
              ThreadPoolExecutor(max_workers=2) as pool):
            futures = (pool.submit(detached_runs.deliver, record, detached_runs.CompletedCommand(0)), pool.submit(detached_runs.deliver, record, detached_runs.CompletedCommand(0)))
            results = [future.result() for future in futures]
        self.assertEqual(len(self.inputs), 1)
        self.assertFalse(any(result.startswith("unconfirmed: ") for result in results), results)
        path = Path(record["log"]).with_suffix(".json")
        saved = worker_lifecycle.read_json_object(path)
        receipt = detached_runs.read_worker_result_receipt(saved)
        assert isinstance(receipt, detached_runs.WorkerResultReceipt)
        self.assertTrue(send.worker_result_input_matches(row, staff.snapshot(), record["run_id"],
                                                         receipt.cursor, receipt.input_digest))
        self.assertIn("already delivered", detached_runs.deliver(record, detached_runs.CompletedCommand(0)))

    def test_codex_appends_the_result_after_the_transcript_watch_starts(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        record = self.record(row)
        self.defer_transcript = True
        read_records = worker_admission.transcript_stream_records
        scans = 0

        def publish(stream: BinaryIO, *, offset: int = 0,
                    boundary: worker_admission.TranscriptRecordBoundary = worker_admission.TranscriptRecordBoundary.ALL_RECORDS,
                    ) -> Generator[dict[str, object] | worker_admission.TornTranscriptRecord]:
            nonlocal scans
            yield from read_records(stream, offset=offset, boundary=boundary)
            if not self.pending_transcripts:
                return
            scans += 1
            if scans == 2:
                source, line = self.pending_transcripts.pop()
                text = cast(str, json.loads(line)["message"]["content"])
                item = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}
                with source.open("a") as output:
                    _ = output.write('{"type":"event_msg","payload":{"type":"task_started"}}\n')
                    _ = output.write(json.dumps({"type": "response_item", "payload": item}) + "\n")

        with patch.object(worker_admission, "transcript_stream_records", publish):
            _ = detached_runs.deliver(record, detached_runs.CompletedCommand(0))
        self.assertEqual(scans, 2)
        self.assertEqual(len(self.inputs), 1)
        path = Path(record["log"]).with_suffix(".json")
        self.assertIn("worker_result_receipt", worker_lifecycle.read_json_object(path))

    def test_an_idle_codex_worker_retries_a_missing_result_after_the_grace_period(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        record = self.record(row)
        record.update(status="finished", exit_code=0)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        self.defer_transcript = True
        result = detached_runs.deliver(record, detached_runs.CompletedCommand(0))
        self.assertTrue(result.startswith(detached_runs.UNCONFIRMED_WORKER_RESULT), result)
        saved = detached_runs._read_record(path)  # pyright: ignore[reportPrivateUsage]
        self.assertFalse(detached_runs._waits_for_worker(saved))  # pyright: ignore[reportPrivateUsage]
        assert "worker_result_attempt" in saved
        saved["worker_result_attempt"]["submitted_at"] -= 60
        write_text_atomic(path, json.dumps(saved))
        self.defer_transcript = False
        _ = detached_runs._retry_result_delivery_once(path)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(len(self.inputs), 2)
        self.assertEqual(self.inputs[0], self.inputs[1])
        self.assertIn("worker_result_receipt", worker_lifecycle.read_json_object(path))

    def test_a_prompt_launch_failure_allows_one_retry(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        record = self.record(row)
        path = Path(record["log"]).with_suffix(".json")
        run = self.fixture.world.run
        attempts = 0

        def launch(*arguments: str, deadline: float = math.inf) -> str:
            nonlocal attempts
            if arguments[:3] == ("agent", "prompt", pane):
                attempts += 1
                if attempts == 1:
                    error = FileNotFoundError(2, "prompt command unavailable", self.fixture.world.binary)
                    raise pane_reader.HerdrCommandNotStarted(str(error)) from error
                saved = worker_lifecycle.read_json_object(path)
                self.assertEqual(saved.get("delivery"), "unconfirmed: the prompt may have sent input")
            return run(*arguments, deadline=deadline)

        with patch.object(self.fixture.world, "run", side_effect=launch):
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 1)
            saved = worker_lifecycle.read_json_object(path)
            self.assertTrue(str(saved.get("delivery")).startswith("submission failed: "))
            self.assertEqual(self.inputs, [])
            saved.update(status="finished", exit_code=0, completion_pending=True, pid=DEAD_PID)
            write_text_atomic(path, json.dumps(saved))
            self.assertIsInstance(detached_runs.submit_finished_worker_result(self.run_dir, row,
                worker_input=detached_runs.WorkerResultInput.TYPE), detached_runs.ConfirmedPaneResult)
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertEqual(attempts, 2)
        self.assertEqual(len(self.inputs), 1)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved.get("delivery"), f"sent: worker {row.name} at {pane}")
        self.assertIs(saved.get("completion_pending"), False)

    def test_deadline_after_the_input_checkpoint_allows_one_retry(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        record = self.record(row)
        path = Path(record["log"]).with_suffix(".json")
        run = self.fixture.world.run
        herdr_run = super(pane_support.PaneWorld, self.fixture.world).run

        def expire_before_launch(*arguments: str, deadline: float = math.inf) -> str:
            if arguments[:3] == ("agent", "prompt", pane):
                saved = worker_lifecycle.read_json_object(path)
                self.assertEqual(saved.get("delivery"), "unconfirmed: the prompt may have sent input")
                with (worker_lifecycle.operation_deadline(deadline=0.0),
                      patch.object(pane_reader, "run_program", side_effect=AssertionError("the prompt started"))):
                    return herdr_run(*arguments, deadline=deadline)
            return run(*arguments, deadline=deadline)

        with patch.object(self.fixture.world, "run", side_effect=expire_before_launch):
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 1)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved.get("delivery"), "submission failed: deadline passed")
        self.assertEqual(self.inputs, [])
        saved.update(status="finished", exit_code=0, completion_pending=True, pid=DEAD_PID)
        write_text_atomic(path, json.dumps(saved))
        self.assertIsInstance(detached_runs.submit_finished_worker_result(self.run_dir, row,
            worker_input=detached_runs.WorkerResultInput.TYPE), detached_runs.ConfirmedPaneResult)

        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(worker_lifecycle.read_json_object(path).get("delivery"), f"sent: worker {row.name} at {pane}")

    def test_a_late_transcript_does_not_repeat_input_on_turn_end(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        record = self.record(row)
        record["pid"] = DEAD_PID
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        self.defer_transcript = True

        self.assertEqual(detached_runs.main(["deliver", str(path)]), 1)
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [record["run_id"]])
        event = turn_end.WorkerEvent(str(row.current_session))
        self.assertIs(turn_end.handle(event), turn_end.TurnOutcome.RETRY_EVIDENCE)
        self.assertEqual(len(self.inputs), 1)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved.get("status"), "finished")
        self.assertIs(saved.get("completion_pending"), True)

        (source, receipt), = self.pending_transcripts
        write_text_atomic(source, source.read_text() + receipt)
        self.assertIs(detached_runs.submit_finished_worker_result(self.run_dir, row,
            worker_input=detached_runs.WorkerResultInput.TYPE), detached_runs.WorkerResultReplay.NONE)
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertEqual(len(self.inputs), 1)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved.get("delivery"), f"already delivered: {record['run_id']}")
        self.assertIs(saved.get("completion_pending"), False)

    def test_a_result_from_a_busy_turn_waits_for_idle_and_a_transcript_receipt(self) -> None:
        row = self.fixture.worker(family="claude")
        pane = "w1:p1"
        self.fixture.world.add(row, pane)
        self.fixture.world.locations[pane]["agent_status"] = "working"
        record = self.record(row)
        path = Path(record["log"]).with_suffix(".json")
        event = turn_end.WorkerEvent(str(row.current_session))
        start = Barrier(2, timeout=TEST_HANG_GUARD_SECS)

        def finish_turn() -> turn_end.TurnOutcome:
            _ = start.wait()
            return turn_end.handle(event)

        def run_hooks(_seconds: float) -> None:
            finished = worker_lifecycle.read_json_object(path)
            self.assertEqual(finished.get("status"), "finished")
            self.assertEqual(finished.get("delivery"), "deferred: worker is working")
            self.assertIs(finished.get("completion_pending"), True)
            self.assertEqual(self.inputs, [])
            self.assertEqual(self.pending_transcripts, [])
            self.fixture.world.locations[pane]["agent_status"] = "idle"
            with ThreadPoolExecutor(max_workers=2) as pool:
                hooks = (pool.submit(finish_turn), pool.submit(finish_turn))
                outcomes = [hook.result(timeout=TEST_HANG_GUARD_SECS) for hook in hooks]
            self.assertEqual(outcomes.count(turn_end.TurnOutcome.SUBMITTED), 1)
            self.assertIs(worker_lifecycle.read_json_object(path).get("completion_pending"), True)

        with patch.object(time, "sleep", side_effect=run_hooks) as delay:
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        delay.assert_called_once_with(5)
        self.assertEqual(len(self.inputs), 1)
        self.assertIn(f"Detached run: {record['run_id']}", self.inputs[0][1])
        self.assertEqual(self.pending_transcripts, [])
        saved = cast(detached_runs.RunRecord, json.loads(path.read_text()))
        self.assertEqual(saved.get("delivery"), f"sent: worker {row.name} at {pane}")
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertIs(worker_lifecycle.read_json_object(path).get("completion_pending"), False)
        self.assertEqual(self.notices, [])

    def test_a_done_pane_keeps_a_result_pending_until_it_accepts_input(self) -> None:
        _ = write_config_fixture(self.fixture.root / "conf/send.conf", "delivery_timeout=40\n")
        row = self.fixture.worker(family="claude")
        pane = "w1:p1"
        self.fixture.world.add(row, pane)
        self.fixture.world.locations[pane]["agent_status"] = "done"
        record = self.record(row)
        path = Path(record["log"]).with_suffix(".json")
        ready = False
        attempts = conf.read("detached_runs").whole("result_push_retries") + 1
        delays: list[float] = []

        def readiness(target: str) -> herdr.WorkerReadiness:
            self.assertEqual(target, pane)
            return {"agent_status": herdr.AgentStatus.DONE, "interactive_ready": ready}

        def advance_readiness(seconds: float) -> None:
            nonlocal ready
            delays.append(seconds)
            self.assertLessEqual(len(delays), attempts)
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual(saved.get("delivery"), "deferred: worker is not ready for input")
            self.assertIs(saved.get("completion_pending"), True)
            self.assertNotIn("push_retries", saved)
            self.assertEqual(self.inputs, [])
            self.assertEqual(self.notices, [])
            with worker_panes.worker_id_lock(row.id), path.with_suffix(".completion.lock").open("r") as claim:
                fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)
            ready = len(delays) == attempts

        with (patch.object(self.fixture.world, "readiness", side_effect=readiness),
              patch.object(self.fixture.world, "wait_for_prompt_input", return_value=herdr.PromptInputTimedOut()) as wait,
              patch.object(time, "sleep", side_effect=advance_readiness)):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        wait.assert_called_once()
        self.assertEqual(delays, [5] * attempts)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved.get("delivery"), f"sent: worker {row.name} at {pane}")
        self.assertIs(saved.get("completion_pending"), False)
        self.assertEqual(len(self.inputs), 1)
        self.assertIn(f"Detached run: {record['run_id']}", self.inputs[0][1])

    def test_supervisor_retry_rechecks_readiness_after_lock_and_before_input(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        location = self.fixture.world.locations[pane]
        worker_lock = worker_panes.worker_id_lock

        for transition in ("at lock", "at checkpoint"):
            with self.subTest(transition=transition):
                record = self.record(row, f"result-{transition.replace(' ', '-')}")
                path = Path(record["log"]).with_suffix(".json")
                location["agent_status"] = "working"
                self.inputs.clear()
                attempts = 0

                @contextlib.contextmanager
                def start_at_lock(identity: staff.StaffId) -> Generator[None]:
                    with worker_lock(identity):
                        if attempts == 1 and transition == "at lock":
                            location["agent_status"] = "working"
                        yield

                def start_at_checkpoint(target: Path, content: str) -> None:
                    if (target == path and detached_runs.WORKER_INPUT_CHECKPOINT in content
                            and attempts == 1 and transition == "at checkpoint"):
                        location["agent_status"] = "working"
                    write_text_atomic(target, content)

                def before_retry(_seconds: float) -> None:
                    nonlocal attempts
                    attempts += 1
                    self.assertLessEqual(attempts, 2)
                    self.assertEqual(self.inputs, [])
                    if attempts == 2:
                        self.assertEqual(location["agent_status"], "working")
                        saved = worker_lifecycle.read_json_object(path)
                        expected = (detached_runs.BUSY_WORKER_RESULT if transition == "at lock"
                                    else detached_runs.WORKER_READINESS_PENDING)
                        self.assertEqual(saved.get("delivery"), expected)
                        self.assertNotIn("delivered_at", saved)
                    location["agent_status"] = "idle"

                with (patch.object(worker_panes, "worker_id_lock", new=start_at_lock),
                      patch.object(turn_end, "run_finished", return_value=detached_runs.CompletionReplay.RETRY),
                      patch.object(detached_runs, "write_text_atomic", new=start_at_checkpoint),
                      patch.object(time, "sleep", side_effect=before_retry)):
                    self.assertEqual(waiter_fixture.run_and_finish(path), 0)
                self.assertEqual(len(self.inputs), 1)
                self.assertEqual(attempts, 2, "the first retry sent input to a busy pane")
                self.assertIn(f"Detached run: {record['run_id']}", self.inputs[0][1])

    def test_supervisor_retry_keeps_result_pending_when_a_pane_read_fails(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        self.fixture.world.locations[pane]["agent_status"] = "working"
        record = self.record(row)
        path = Path(record["log"]).with_suffix(".json")
        attempts = 0
        read_readiness = self.fixture.world.readiness
        read_pane_row = self.fixture.world.pane_row

        def readiness(target: str) -> herdr.WorkerReadiness:
            if attempts == 2:
                raise OSError("fixture readiness is unavailable")
            return read_readiness(target)

        def pane_row(target: str) -> pane_reader.PaneIdentity | pane_reader.NoPane:
            if attempts == 3:
                raise OSError("fixture prompt target is unavailable")
            return read_pane_row(target)

        def before_retry(_seconds: float) -> None:
            nonlocal attempts
            attempts += 1
            self.assertLessEqual(attempts, 4)
            self.assertEqual(self.notices, [])
            self.assertEqual(self.inputs, [])
            saved = worker_lifecycle.read_json_object(path)
            expected = detached_runs.BUSY_WORKER_RESULT if attempts == 1 else detached_runs.WORKER_READINESS_PENDING
            self.assertEqual(saved.get("delivery"), expected)
            self.assertIs(saved.get("completion_pending"), True)
            self.assertNotIn("push_retries", saved)
            self.assertNotIn("delivered_at", saved)
            self.fixture.world.unreadable = attempts == 1
            self.fixture.world.locations[pane]["agent_status"] = "idle"

        with (patch.object(turn_end, "run_finished", return_value=detached_runs.CompletionReplay.RETRY),
              patch.object(self.fixture.world, "readiness", new=readiness),
              patch.object(self.fixture.world, "pane_row", new=pane_row),
              patch.object(time, "sleep", side_effect=before_retry)):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        self.assertEqual(self.notices, [])
        self.assertEqual(attempts, 4)
        self.assertEqual(len(self.inputs), 1)
        self.assertIn(f"Detached run: {record['run_id']}", self.inputs[0][1])

    def test_supervisor_retry_keeps_result_pending_when_a_transcript_read_fails(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        self.fixture.world.locations[pane]["agent_status"] = "working"
        record = self.record(row)
        path = Path(record["log"]).with_suffix(".json")
        attempts = 0
        reads_failed: list[int] = []
        read_transcript = worker_admission.transcript_stream_records
        boundaries = worker_admission.TranscriptRecordBoundary

        def transcript_records(stream: BinaryIO, *, offset: int = 0,
                               boundary: worker_admission.TranscriptRecordBoundary = boundaries.ALL_RECORDS,
                               ) -> Generator[dict[str, object] | worker_admission.TornTranscriptRecord]:
            if attempts == 1 and boundary is boundaries.ALL_RECORDS:
                reads_failed.append(attempts)
                raise OSError("fixture receipt read failed")
            if attempts == 2 and boundary is boundaries.COMPLETE_LINES_WITH_TAIL:
                reads_failed.append(attempts)
                raise subprocess.CalledProcessError(1, "fixture transcript decoder")
            if attempts == 3 and boundary is boundaries.ALL_RECORDS:
                reads_failed.append(attempts)
                yield worker_admission.TornTranscriptRecord()
                return
            yield from read_transcript(stream, offset=offset, boundary=boundary)

        def before_retry(_seconds: float) -> None:
            nonlocal attempts
            attempts += 1
            self.assertLessEqual(attempts, 4)
            self.assertEqual(self.notices, [])
            self.assertEqual(self.inputs, [])
            saved = worker_lifecycle.read_json_object(path)
            expected = detached_runs.BUSY_WORKER_RESULT if attempts == 1 else detached_runs.WORKER_READINESS_PENDING
            self.assertEqual(saved.get("delivery"), expected)
            self.assertIs(saved.get("completion_pending"), True)
            self.assertNotIn("push_retries", saved)
            self.assertNotIn("delivered_at", saved)
            self.fixture.world.locations[pane]["agent_status"] = "idle"

        with (patch.object(turn_end, "run_finished", return_value=detached_runs.CompletionReplay.RETRY),
              patch.object(worker_admission, "transcript_stream_records", new=transcript_records),
              patch.object(time, "sleep", side_effect=before_retry)):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        self.assertEqual(self.notices, [])
        self.assertEqual(reads_failed, [1, 2, 3])
        self.assertEqual(attempts, 4)
        self.assertEqual(len(self.inputs), 1)
        self.assertIn(f"Detached run: {record['run_id']}", self.inputs[0][1])

    def test_supervisor_retries_after_a_pass_read_fails_during_completion(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        stage = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        test_worker.DispatchAgent(self.fixture).append(pane, "user", stage.line)
        record = self.record(row)
        record["pane_dispatch_id"] = dispatch
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        self.fixture.world.locations[pane]["agent_status"] = "working"
        attempts = 0

        def replay(_owner: staff.StaffId, _dispatch: str) -> detached_runs.CompletionReplay:
            if attempts == 0:
                self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], detached_runs.BUSY_WORKER_RESULT)
                with patch.object(worker_panes, "worker_pass", side_effect=OSError("fixture pass read failed")):
                    _ = detached_runs.deliver(record, detached_runs.CompletedCommand(0))
                return detached_runs.CompletionReplay.RETRY
            return detached_runs.CompletionReplay.HANDLED

        def before_retry(_seconds: float) -> None:
            nonlocal attempts
            attempts += 1
            self.assertEqual(attempts, 1)
            self.assertNotIn("push_retries", worker_lifecycle.read_json_object(path))
            self.fixture.world.locations[pane]["agent_status"] = "idle"

        with (patch.object(turn_end, "run_finished", side_effect=replay),
              patch.object(waiter_fixture, "run_command", return_value=0),
              patch.dict(os.environ, {"BUILDLOG_SCOPE": "0"}),
              patch.object(time, "sleep", side_effect=before_retry)):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        self.assertEqual(attempts, 1)
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(self.notices, [])

    def test_worker_stop_waits_when_a_failed_submit_is_followed_by_a_busy_pane(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        record = self.record(row)
        record.update(status="finished", exit_code=0, completion_pending=True)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        server = self.fixture.world.run

        def refuse_prompt(*arguments: str, deadline: float = math.inf) -> str:
            if arguments[:3] == ("agent", "prompt", pane):
                raise pane_reader.HerdrCommandNotStarted("fixture could not start the prompt")
            return server(*arguments, deadline=deadline)

        def wait_for_idle(target: str, _timeout_ms: int) -> herdr.ObservedAgentState:
            self.assertEqual(target, pane)
            with (worker_panes.worker_id_lock(row.id),
                  path.with_name(f".{path.stem}.delivery.lock").open("a") as lock):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual(saved["delivery"], detached_runs.FAILED_WORKER_SUBMISSION + "fixture could not start the prompt")
            self.assertNotIn("push_retries", saved)
            self.fixture.world.locations[pane]["agent_status"] = "idle"
            return herdr.ObservedAgentState(herdr.AgentStatus.IDLE)

        with patch.object(self.fixture.world, "run", new=refuse_prompt):
            _ = detached_runs.deliver(record, detached_runs.CompletedCommand(0))
        self.assertEqual(self.inputs, [])
        self.fixture.world.locations[pane]["agent_status"] = "working"
        with patch.object(self.fixture.world, "wait_turn_end", side_effect=wait_for_idle) as wait:
            self.assertIs(turn_end.handle(turn_end.WorkerEvent(str(row.current_session))), turn_end.TurnOutcome.SUBMITTED)
        wait.assert_called_once()
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(self.notices, [])
        self.assertEqual(worker_lifecycle.read_json_object(path)["push_retries"], 1)

    def test_supervisor_delivers_once_after_read_failures_busy_checks_and_a_failed_submit(self) -> None:
        _ = write_config_fixture(self.fixture.root / "conf/detached_runs.conf",
                                 "result_push_retries=2\nresult_push_retry_seconds=5\n")
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        location = self.fixture.world.locations[pane]
        location["agent_status"] = "working"
        record = self.record(row)
        path = Path(record["log"]).with_suffix(".json")
        read_staff = staff.snapshot
        read_transcript = worker_admission.transcript_source
        read_record = worker_lifecycle.read_json_object
        server = self.fixture.world.run
        steps = ("run record read", "staff read", "pane read", "busy", "failed submit", "busy", "busy", "busy", "submit",
                 "receipt read", "busy after submit", "empty receipt", "alert", "accept")
        step = ""
        record_read_failed = False
        prompts = 0

        def read_run_record(target: Path) -> dict[str, object]:
            nonlocal record_read_failed
            if target == path and step == "run record read" and not record_read_failed:
                record_read_failed = True
                raise worker_lifecycle.WorkerStateUnreadable(target, "fixture run record read failed")
            return read_record(target)

        def read_membership() -> staff.StaffSnapshot:
            if step == "staff read":
                raise staff.StaffUnreadable("fixture staff read failed")
            return read_staff()

        def transcript_source(worker: staff.StaffRow, backend: staff.ClaudeBackend | staff.CodexBackend) -> Path:
            if step == "receipt read":
                raise OSError("fixture receipt read failed")
            return read_transcript(worker, backend)

        def submit(*arguments: str, deadline: float = math.inf) -> str:
            nonlocal prompts
            if arguments[:3] == ("agent", "prompt", pane):
                prompts += 1
                if step == "failed submit":
                    raise pane_reader.HerdrCommandNotStarted("fixture could not start the prompt")
            return server(*arguments, deadline=deadline)

        def worker_event(event: str) -> None:
            nonlocal step
            saved = worker_lifecycle.read_json_object(path)
            self.assertIs(saved["completion_pending"], True)
            if step in ("empty receipt", "alert"):
                self.assertEqual(saved["push_retries"], 2)
            elif step in ("submit", "receipt read", "busy after submit"):
                self.assertEqual(saved["push_retries"], 1)
            else:
                self.assertNotIn("push_retries", saved)
            self.assertNotIn("delivered_at", saved)
            self.assertEqual(len(self.notices), int(step == "alert"))
            self.assertEqual(len(self.inputs), int(prompts == 2))
            step = event
            self.fixture.world.unreadable = step == "pane read"
            location["agent_status"] = "working" if step in ("busy", "busy after submit") else "idle"
            self.defer_transcript = step == "submit"
            if step == "accept":
                (source, receipt), = self.pending_transcripts
                write_text_atomic(source, source.read_text() + receipt)
                self.pending_transcripts.clear()

        with (patch.object(turn_end, "run_finished", return_value=detached_runs.CompletionReplay.RETRY),
              patch.object(waiter_fixture, "run_command", return_value=0),
              patch.dict(os.environ, {"BUILDLOG_SCOPE": "0"}),
              patch.object(staff, "snapshot", new=read_membership),
              patch.object(worker_lifecycle, "read_json_object", new=read_run_record),
              patch.object(worker_admission, "transcript_source", new=transcript_source),
              patch.object(self.fixture.world, "run", new=submit),
              patch.object(time, "sleep") as delay):
            status = waiter_fixture.run_and_finish(path, retry=False)
            self.assertEqual(status, detached_runs.FINISH_RETRY)
            for event in steps:
                worker_event(event)
                status = waiter_fixture.finish_or_deliver(path)
            self.assertEqual(status, 0)
            delay.assert_not_called()
        self.assertEqual(step, "accept")
        self.assertTrue(record_read_failed)
        self.assertEqual(prompts, 2)
        self.assertEqual(len(self.inputs), 1)
        (recipient, alert), = self.notices
        self.assertEqual(recipient, self.fixture.parent.id)
        self.assertIn("Result delivery is unconfirmed.", alert)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], f"already delivered: {record['run_id']}")
        self.assertEqual(saved["push_retries"], 2)

    def test_parked_result_waits_after_a_failed_restore_and_the_park_event_delivers_it_once(self) -> None:
        self.check_parked_result("w1:p1")

    def test_unpark_delivers_the_waiting_result_once_to_a_new_pane(self) -> None:
        self.check_parked_result("w1:p2")

    def check_parked_result(self, destination: str) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        stage = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        test_worker.DispatchAgent(self.fixture).append(pane, "user", stage.line)
        launch = progress_history.ParkedWorkerLaunch(row.current_session, "codex", "fixture-model", "", "", "", "")
        self.assertTrue(progress_history.record_worker_park(self.run_dir, row.id, dispatch, stage.completion_id,
                                                            launch=launch))
        self.fixture.world.remove_pane(pane)
        record = self.record(row)
        record["pane_dispatch_id"] = dispatch
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        def restore(member: staff.StaffRow, parent: staff.StaffId, hold: worker_panes.WorkerLockHold) -> bool:
            self.assertEqual(member.id, row.id)
            self.assertEqual(parent, self.fixture.parent.id)
            self.assertTrue(hold.owns(member))
            with path.with_name(f".{path.stem}.delivery.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.fixture.world.add(row, destination, family="codex")
            return True

        with (patch.object(worker, "restore_parked_worker", return_value=False) as fail_restore,
              patch.object(waiter_fixture, "run_command", return_value=0),
              patch.dict(os.environ, {"BUILDLOG_SCOPE": "0"}),
              patch.object(time, "sleep", side_effect=AssertionError("the parked result must wait"))):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
            fail_restore.assert_called_once()
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual(saved.get("delivery"), detached_runs.PARKED_RESULT_HELD)
            self.assertIs(saved.get("completion_pending"), True)
            self.assertNotIn("delivered_at", saved)
            self.assertEqual(detached_runs.main(["finish", str(path)]), 0)
            self.assertEqual(detached_runs.main(["deliver-deferred", str(path), "--complete"]), 0)
            fail_restore.assert_called_once()
            self.assertEqual(worker_lifecycle.read_json_object(path), saved)
            self.assertEqual(self.inputs, [])

        with patch.object(worker, "restore_parked_worker", side_effect=restore) as resume:
            _ = turn_end.run_finished(row.id, dispatch)
            _ = turn_end.run_finished(row.id, dispatch)
        resume.assert_called_once()
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(self.inputs[0][0], destination)
        self.assertIn(f"Detached run: {record['run_id']}", self.inputs[0][1])
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], f"sent: worker {row.name} at {destination}")
        self.assertFalse(progress_history.parked_worker_pass(worker_panes.worker_pass(row, self.run_dir)))

    def test_supervisor_counts_a_stalled_prompt_with_no_receipt(self) -> None:
        self.check_prompt_without_receipt(herdr_types.HerdrFailure(
            "agent_prompt_stalled: no working or blocked state", code="agent_prompt_stalled"))

    def test_manual_delivery_restores_a_parked_worker_for_the_selected_result(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        stage = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        test_worker.DispatchAgent(self.fixture).append(pane, "user", stage.line)
        launch = progress_history.ParkedWorkerLaunch(row.current_session, "codex", "fixture-model", "", "", "", "")
        self.assertTrue(progress_history.record_worker_park(self.run_dir, row.id, dispatch, stage.completion_id,
                                                            launch=launch))
        self.fixture.world.remove_pane(pane)
        record = self.record(row)
        record.update(status="finished", exit_code=0, pid=DEAD_PID, pane_dispatch_id=dispatch,
                      delivery=detached_runs.PARKED_RESULT_HELD, completion_pending=True)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        def restore(member: staff.StaffRow, parent: staff.StaffId, hold: worker_panes.WorkerLockHold) -> bool:
            self.assertEqual((member.id, parent), (row.id, self.fixture.parent.id))
            self.assertTrue(hold.owns(member))
            self.fixture.world.add(row, pane, family="codex")
            return True

        with patch.object(worker, "restore_parked_worker", side_effect=restore) as resume:
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
        resume.assert_called_once()
        (destination, text), = self.inputs
        self.assertEqual(destination, pane)
        self.assertIn(f"Detached run: {record['run_id']}", text)
        self.assertFalse(progress_history.parked_worker_pass(worker_panes.worker_pass(row, self.run_dir)))

    def test_unreadable_worker_without_launch_record_keeps_the_receipt_pending(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p2"
        self.fixture.world.add(self.fixture.parent, "w1:p1")
        self.fixture.world.add(row, pane, family="codex")
        record = self.record(row)
        record["pane_dispatch_id"] = ""
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        self.defer_transcript = True
        checks = 0

        def before_retry(_seconds: float) -> None:
            nonlocal checks
            checks += 1
            saved = worker_lifecycle.read_json_object(path)
            self.assertIs(saved["completion_pending"], True)
            self.assertNotIn("push_retries", saved)
            self.assertEqual(self.notices, [])
            if checks == 1:
                self.fixture.world.unknown[pane] = "fixture process read failed"
                (pane_launch.record_directory() / f"{self.fixture.world.session}.json").unlink()
                member = next(state for state in worker_panes.observe(self.fixture.parent.id, staff.snapshot())
                              if state.row.id == row.id)
                self.assertIsInstance(member, worker_panes.UncertainWorker)
            else:
                self.assertEqual(checks, 2)
                (source, receipt), = self.pending_transcripts
                write_text_atomic(source, source.read_text() + receipt)

        with (patch.object(waiter_fixture, "run_command", return_value=0),
              patch.dict(os.environ, {"BUILDLOG_SCOPE": "0"}),
              patch.object(time, "sleep", new=before_retry)):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        self.assertEqual(checks, 2)
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], f"already delivered: {record['run_id']}")

    def test_stop_hook_delivery_cancels_the_alert_at_exhausted_budget(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        stage = pass_recorder.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        test_worker.DispatchAgent(self.fixture).append(pane, "user", stage.line)
        record = self.record(row)
        record.update(status="finished", exit_code=0, pane_dispatch_id=dispatch, completion_pending=True,
                      delivery=detached_runs.FAILED_WORKER_SUBMISSION + "fixture refusal", push_retries=3)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        server = self.fixture.world.run

        def check_staged_alert(*arguments: str, deadline: float = math.inf) -> str:
            if arguments[:3] == ("agent", "prompt", pane):
                self.assertIn("fixture refusal", str(worker_lifecycle.read_json_object(path).get("push_alert_delivery")))
            return server(*arguments, deadline=deadline)

        with (patch.object(self.fixture.world, "run", new=check_staged_alert),
              patch.object(send, "send", return_value=send.Result("sent", "director received the alert")) as alert,
              patch.object(subprocess, "Popen") as spawn):
            self.assertIs(turn_end.handle(turn_end.WorkerEvent(str(row.current_session))), turn_end.TurnOutcome.SUBMITTED)
        alert.assert_not_called()
        spawn.assert_not_called()
        self.assertEqual(len(self.inputs), 1)
        saved = worker_lifecycle.read_json_object(path)
        self.assertNotIn("push_alert_delivery", saved)
        self.assertNotIn("push_alert_attempted", saved)

    def test_stop_hook_leaves_an_unsent_alert_for_a_detached_process(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        dispatch, _ = self.begin_pane_pass(row)
        stage = pass_recorder.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        test_worker.DispatchAgent(self.fixture).append(pane, "user", stage.line)
        record = self.record(row)
        record.update(status="finished", exit_code=0, pane_dispatch_id=dispatch, completion_pending=True,
                      delivery=detached_runs.FAILED_WORKER_SUBMISSION + "fixture refusal", push_retries=3, pid=DEAD_PID)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        def alert_after_unlock(options: send.Options) -> send.Result:
            self.assertIn("Result delivery failed.", options.text or "")
            with (worker_panes.worker_id_lock(row.id),
                  path.with_name(f".{path.stem}.delivery.lock").open("a") as delivery_lock):
                fcntl.flock(delivery_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return send.Result("sent", "director received the alert")

        refused = send.WorkerResultNotSubmitted("retry", "fixture refused the next prompt")
        with (patch.object(send, "deliver_worker_text", return_value=refused),
              patch.object(send, "send", side_effect=alert_after_unlock) as alert,
              patch.object(subprocess, "Popen") as spawn):
            _ = turn_end.handle(turn_end.WorkerEvent(str(row.current_session)))
            alert.assert_not_called()
            self.assertFalse(worker_lifecycle.read_json_object(path).get("push_alert_attempted"))
            self.assertIn("fixture refusal", str(worker_lifecycle.read_json_object(path).get("push_alert_delivery")))
            spawn.assert_called_once()
            argv = cast(list[str], spawn.call_args.args[0])
            self.assertTrue(spawn.call_args.kwargs["start_new_session"])
            self.assertEqual(detached_runs.main(argv[2:]), 0)
            self.assertIs(worker_lifecycle.read_json_object(path).get("push_alert_attempted"), True)
        alert.assert_called_once()

    def test_stop_hook_leaves_the_holder_relay_for_a_detached_process(self) -> None:
        row, stage, record, path = self.prepare_holder_pass("closed")
        record.update(pid=DEAD_PID, completion_pending=True, delivery=detached_runs.WORKER_READINESS_PENDING)
        write_text_atomic(path, json.dumps(record))

        with patch.object(subprocess, "Popen") as spawn:
            _ = turn_end.run_finished(row.id, stage.completion_id)
        self.assertEqual(self.notices, [])
        self.assertEqual(worker_lifecycle.read_json_object(path).get("delivery"), detached_runs.RESULT_RELAY_PENDING)
        spawn.assert_called_once()
        argv = cast(list[str], spawn.call_args.args[0])
        with contextlib.ExitStack() as worker_lock:
            _ = worker_lock.enter_context(worker_panes.worker_id_lock(row.id))

            with patch.object(time, "sleep") as delay:
                self.assertEqual(detached_runs.main(argv[2:]), 0)
                self.assertEqual(self.notices, [])
                delay.assert_not_called()
        with patch.object(subprocess, "Popen") as wake:
            detached_runs.resume_pending_worker_results(self.run_dir, row.id)
        wake.assert_called_once()
        resumed = cast(list[str], wake.call_args.args[0])
        self.assertEqual(detached_runs.main(resumed[2:]), 0)
        self.assertEqual(len(self.notices), 1)
        self.assertIn("worker pane is closed", self.notices[0][1])
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], "sent: holder received the result")

    def test_one_turn_end_attempts_delivery_only_once_when_the_input_box_is_hidden(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        record = self.record(row)
        record.update(status="finished", pid=DEAD_PID, exit_code=0, pane_dispatch_id="",
                      delivery=detached_runs.WORKER_READINESS_PENDING)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        path.with_suffix(".delivery-wait").touch()
        hidden = send.WorkerInputBoxNotReady("retry", "the Codex input box is not shown")
        with (patch.object(send, "deliver_worker_text", return_value=hidden) as push,
              patch.object(detached_runs, "_wake_finisher") as wake):
            with worker_panes.worker_lock(self.fixture.parent.id, staff.WorkerName.parse(row.name)) as hold:
                assert isinstance(hold, worker_panes.WorkerLockHold)
                replay = detached_runs.submit_finished_worker_result(
                    self.run_dir, row, worker_input=detached_runs.WorkerResultInput.TURN_ENDED, input_lock=hold)
            self.assertIs(replay, detached_runs.WorkerResultReplay.RETRY)
            self.finish_retries(path)
            push.assert_called_once()
            wake.assert_not_called()
        self.assertEqual(worker_lifecycle.read_json_object(path)["input_box_waits"], 1)

    def test_hidden_input_box_wait_takes_no_message_lock_and_starts_one_finisher_for_three_results(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        reason = "the Codex input box is not shown"
        paths: list[Path] = []
        for name in ("first", "second", "third"):
            record = self.record(row, name)
            record.update(status="finished", pid=DEAD_PID, exit_code=0, pane_dispatch_id="",
                          delivery=detached_runs.DEFERRED_WORKER_RESULT + reason)
            path = Path(record["log"]).with_suffix(".json")
            write_text_atomic(path, json.dumps(record))
            paths.append(path)
        with patch.object(subprocess, "Popen") as launch:
            detached_runs.resume_pending_worker_results(self.run_dir, row.id)
        launch.assert_called_once()
        self.assertIn(str(paths[0]), cast(list[str], launch.call_args.args[0]))
        pending = send.WorkerInputBoxNotReady("retry", reason)
        with (patch.object(send, "deliver_worker_text", return_value=pending) as push,
              patch.object(time, "sleep") as delay):
            for path in paths:
                self.assertEqual(detached_runs.main(["deliver-finished", str(path), "--automatic"]), 0)
                self.assertEqual(worker_lifecycle.read_json_object(path)["input_box_waits"], 1)
            self.assertEqual(push.call_count, 3)
            with (patch.object(review_hold, "lock_message_state") as lock,
                  patch.object(transcripts, "open_transcript") as opened,
                  patch.object(detached_runs, "deliver") as deliver,
                  patch.object(subprocess, "Popen") as child):
                self.assertEqual(detached_runs.main(["finish-pending"]), 0)
                child.assert_not_called()
                opened.assert_not_called()
                lock.assert_not_called()
                deliver.assert_not_called()
            delay.assert_not_called()

    def test_a_busy_worker_wake_survives_a_saved_submission_failure(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        self.fixture.world.locations[pane]["agent_status"] = "working"
        record = self.record(row)
        failure = detached_runs.FAILED_WORKER_SUBMISSION + "fixture did not start"
        record.update(status="finished", pid=DEAD_PID, exit_code=0, pane_dispatch_id="", delivery=failure)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        queue = self.fixture.root / "state" / detached_runs.FINISH_QUEUE_NAME
        queue.mkdir(parents=True, exist_ok=True)
        job = queue / path.with_suffix(".delivery-job").name
        job.symlink_to(path)

        def become_idle(pin: dict[str, str]) -> None:
            self.assertEqual(pin, {})
            self.assertEqual(detached_run_record.read_detached_record(path).get("delivery"), failure)
            self.assertEqual(self.inputs, [])
            self.fixture.world.locations[pane]["agent_status"] = "idle"
            Context().run(detached_runs.resume_pending_worker_results, self.run_dir, row.id)

        with (patch.object(detached_runs, "_wake_finisher") as wake,
              patch.object(detached_runs, "_remove_waiter_pin", new=become_idle)):
            self.assertEqual(detached_runs.main(["deliver-finished", str(path), "--automatic"]),
                             detached_runs.FINISH_RETRY_NOW)
        wake.assert_called_once_with(record=path)
        self.finish_retries(path)
        self.assertEqual(len(self.inputs), 1)
        self.assertIn(f"Detached run: {path.stem}", self.inputs[0][1])

    def test_direct_delivery_wakes_the_finisher_for_the_next_unsent_result(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        first = self.record(row, "first")
        first.update(status="finished", pid=DEAD_PID, exit_code=0, pane_dispatch_id="",
                     delivery=detached_runs.WORKER_READINESS_PENDING)
        path = Path(first["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(first))
        path.with_suffix(".delivery-wait").touch()
        second = self.record(row, "second")
        second.update(status="finished", pid=DEAD_PID, exit_code=0, pane_dispatch_id="")
        next_path = Path(second["log"]).with_suffix(".json")
        write_text_atomic(next_path, json.dumps(second))
        queue = self.fixture.root / "state" / detached_runs.FINISH_QUEUE_NAME
        queue.mkdir(parents=True, exist_ok=True)
        (queue / next_path.with_suffix(".delivery-job").name).symlink_to(next_path)
        with patch.object(detached_runs, "_wake_finisher") as wake:
            self.assertIsInstance(detached_runs.submit_finished_worker_result(self.run_dir, row,
                worker_input=detached_runs.WorkerResultInput.TYPE), detached_runs.ConfirmedPaneResult)
        wake.assert_called_once_with(record=path)
        self.assertFalse(path.with_suffix(".delivery-wait").exists())
        self.finish_retries(next_path)
        self.assertEqual(len(self.inputs), 2)
        self.assertIn("Detached run: first", self.inputs[0][1])
        self.assertIn("Detached run: second", self.inputs[1][1])

    def test_turn_end_delivers_in_finish_order_when_the_second_run_finishes_first(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        for name, finish in (("first", "2026-12-12T04:02:00+00:00"), ("second", "2026-12-12T04:01:00+00:00")):
            record = self.record(row, name)
            record.update(status="finished", pid=DEAD_PID, exit_code=0, pane_dispatch_id="", finished_at=finish,
                          delivery=detached_runs.WORKER_READINESS_PENDING)
            write_text_atomic(Path(record["log"]).with_suffix(".json"), json.dumps(record))
        for name in ("second", "first"):
            self.assertIsInstance(detached_runs.submit_finished_worker_result(self.run_dir, row,
                worker_input=detached_runs.WorkerResultInput.TURN_ENDED), detached_runs.ConfirmedPaneResult)
            self.assertIn(f"Detached run: {name}", self.inputs[-1][1])
        self.assertEqual(len(self.inputs), 2)

    def test_a_worker_wake_before_job_removal_retries_the_deferred_result_once(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        record = self.record(row)
        record.update(status="finished", pid=DEAD_PID, exit_code=0, pane_dispatch_id="",
                      delivery=detached_runs.WORKER_READINESS_PENDING)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        queue = Path(os.environ["DEVTOOLS_TEST_RUN_FOLDER"]) / "state" / detached_runs.FINISH_QUEUE_NAME
        queue.mkdir(parents=True, exist_ok=True)
        job = queue / path.with_suffix(".delivery-job").name
        job.symlink_to(path)
        pending = send.WorkerResultNotReady("retry", "worker is not ready for input")

        def wake_before_removal(pin: dict[str, str]) -> None:
            self.assertEqual(pin, {})
            self.assertEqual(detached_run_record.read_detached_record(path).get("delivery"),
                             detached_runs.WORKER_READINESS_PENDING)
            # The worker event comes from outside the delivery process.
            Context().run(detached_runs.resume_pending_worker_results, self.run_dir, row.id)

        with (patch.object(send, "deliver_worker_text", side_effect=[pending, send.Result("sent", "received")]) as push,
              patch.object(detached_runs, "_wake_finisher") as wake):
            with patch.object(detached_runs, "_remove_waiter_pin", new=wake_before_removal):
                self.assertEqual(detached_runs.main(["deliver-finished", str(path), "--automatic"]),
                                 detached_runs.FINISH_RETRY_NOW)
            wake.assert_called_once_with(record=path)
            self.finish_retries(path)
            self.assertEqual(push.call_count, 2)
            self.assertEqual(detached_run_record.read_detached_record(path).get("delivery"), "sent: received")
            self.assertFalse(job.is_symlink())

    def test_a_waiting_worker_result_reads_no_transcript_and_attempts_once_per_event(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        backend = staff.backend(row)
        assert isinstance(backend, staff.CodexBackend)
        transcript = worker_admission.transcript_source(row, backend)
        transcript.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(transcript, "")
        append_transcript_message(transcript, "user", "x" * 1_000_000)
        record = self.record(row)
        record.update(status="finished", pid=DEAD_PID, exit_code=0, pane_dispatch_id="",
                      delivery=detached_runs.WORKER_READINESS_PENDING)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        pending = send.WorkerResultNotReady("retry", "worker is not ready for input")
        with (patch.object(send, "deliver_worker_text", side_effect=[pending, send.Result("sent", "received")]) as push,
              patch.object(time, "sleep") as delay):
            for count in (1, 2):
                with patch.object(subprocess, "Popen") as spawn:
                    detached_runs.resume_pending_worker_results(self.run_dir, row.id)
                spawn.assert_called_once()
                argv = cast(list[str], spawn.call_args.args[0])
                self.assertEqual(detached_runs.main(argv[2:]), 0)
                self.assertEqual(push.call_count, count)
                if count == 1:
                    with patch.object(transcripts, "open_transcript", wraps=transcripts.open_transcript) as opened:
                        finish_fixture_start_cleanup(path.parent, detached_runs.OrphanReapResult(), path, self.run_dir)
                        self.assertEqual(detached_runs.main(["finish-pending"]), 0)
                        opened.assert_not_called()
                    self.assertEqual(push.call_count, 1)
            delay.assert_not_called()
            with patch.object(subprocess, "Popen") as spawn:
                detached_runs.resume_pending_worker_results(self.run_dir, row.id)
            spawn.assert_not_called()
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], "sent: received")

    def test_three_failed_pushes_after_a_readiness_wait_send_one_alert(self) -> None:
        row = self.fixture.worker()
        record = self.record(row)
        record.update(status="finished", pid=DEAD_PID, exit_code=7,
                      delivery=detached_runs.WORKER_READINESS_PENDING)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        queue = self.fixture.root / "state" / detached_runs.FINISH_QUEUE_NAME
        queue.mkdir(parents=True, exist_ok=True)
        (queue / path.with_suffix(".delivery-job").name).symlink_to(path)
        pending = send.WorkerResultNotReady("retry", "worker is not ready for input")
        refusal = send.RefusedRelayRequest("failed", "fixture refusal")
        with (patch.object(send, "deliver_worker_text", return_value=pending) as push,
              patch.object(send, "send", return_value=send.Result("sent", "alert received")) as alert,
              patch.object(detached_runs, "_wake_finisher")):
            self.finish_retries(path)
            push.assert_called_once()
            self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], detached_runs.WORKER_READINESS_PENDING)
            push.reset_mock()
            push.return_value = refusal
            detached_runs.resume_pending_worker_results(self.run_dir, row.id)
            for count in (1, 2, 3):
                status = detached_runs.main(["deliver-finished", str(path), "--automatic"])
                self.assertEqual(status, detached_runs.FINISH_RETRY if count < 3 else detached_runs.FINISH_RETRY_NOW)
                self.assertEqual(push.call_count, count)
                alert.assert_not_called()
            self.finish_retries(path)
            self.assertEqual(push.call_count, 3)
            alert.assert_called_once()

    def test_a_failed_push_stops_at_the_retry_limit_and_resumes_once_on_a_worker_event(self) -> None:
        row = self.fixture.worker()
        record = self.record(row)
        record.update(status="finished", pid=DEAD_PID, exit_code=7)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        queue = self.fixture.root / "state" / detached_runs.FINISH_QUEUE_NAME
        queue.mkdir(parents=True, exist_ok=True)
        (queue / path.with_suffix(".delivery-job").name).symlink_to(path)
        refusal = send.RefusedRelayRequest("failed", "fixture refusal")
        with (patch.object(send, "deliver_worker_text", side_effect=[refusal] * 3 + [send.Result("sent", "received")]) as push,
              patch.object(send, "send", return_value=send.Result("sent", "alert received")) as alert,
              patch.object(time, "sleep")):
            for count in (1, 2, 3):
                self.assertEqual(detached_runs.main(["deliver-finished", str(path), "--automatic"]),
                                 detached_runs.FINISH_RETRY if count < 3 else detached_runs.FINISH_RETRY_NOW)
                self.assertEqual(push.call_count, count)
                alert.assert_not_called()
            self.finish_retries(path)
            self.assertEqual(push.call_count, 3)
            alert.assert_called_once()
            with patch.object(detached_runs, "_wake_finisher") as resume:
                detached_runs.resume_pending_worker_results(self.run_dir, row.id)
            resume.assert_called_once_with(record=path)
            self.finish_retries(path)
            self.assertEqual(push.call_count, 4)
            alert.assert_called_once()
            self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], "sent: received")

    def test_deferred_delivery_retries_when_the_reopened_pane_is_not_ready(self) -> None:
        row, stage, record, path = self.prepare_holder_pass("closed")
        record.update(pid=DEAD_PID, completion_pending=True, delivery=detached_runs.WORKER_READINESS_PENDING)
        write_text_atomic(path, json.dumps(record))
        with patch.object(subprocess, "Popen") as spawn:
            _ = turn_end.run_finished(row.id, stage.completion_id)
        spawn.assert_called_once()
        argv = cast(list[str], spawn.call_args.args[0])
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], detached_runs.RESULT_RELAY_PENDING)

        pane = "w1:p2"
        self.fixture.world.add(row, pane, family="codex")
        read_readiness = self.fixture.world.readiness
        ready = False

        def readiness(target: str) -> herdr.WorkerReadiness:
            if target == pane and not ready:
                return {"agent_status": herdr.AgentStatus.DONE, "interactive_ready": False}
            return read_readiness(target)

        with (patch.object(self.fixture.world, "readiness", new=readiness),
              patch.object(time, "sleep") as delay):
            self.assertEqual(detached_runs.main(argv[2:]), 0)
            self.assertFalse(ready)
            self.assertEqual(self.inputs, [])
            self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], detached_runs.WORKER_READINESS_PENDING)
            ready = True
            with patch.object(subprocess, "Popen") as wake:
                detached_runs.resume_pending_worker_results(self.run_dir, row.id)
            wake.assert_called_once()
            resumed = cast(list[str], wake.call_args.args[0])
            self.assertEqual(detached_runs.main(resumed[2:]), 0)
        delay.assert_not_called()
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(self.notices, [])
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], f"sent: worker {row.name} at {pane}")

    def test_orphaned_pane_result_gets_a_retry_after_timeout_or_retirement(self) -> None:
        _ = write_config_fixture(self.fixture.root / "conf/send.conf", "delivery_timeout=40\n")
        for retired in (False, True):
            with self.subTest(retired=retired):
                row = self.fixture.worker(f"unowned-result-{retired}", family="codex")
                pane = "w1:p1"
                self.fixture.world.add(row, pane, family="codex")
                self.fixture.world.locations[pane]["agent_status"] = "done"
                record = self.record(row, row.name)
                record.update(status="finished", exit_code=7, pane_dispatch_id="", pid=DEAD_PID,
                              delivery=(detached_runs.WORKER_CLOSED_RESULT if retired
                                        else detached_runs.WORKER_READINESS_PENDING),
                              completion_pending=not retired)
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))

                with patch.object(subprocess, "Popen") as spawn:
                    if retired:
                        self.fixture.world.remove_pane(pane)
                        self.assertIsNotNone(staff.retire(row.id))
                        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir), row.name), [])
                    else:
                        with (patch.object(self.fixture.world, "readiness", return_value={
                                  "agent_status": herdr.AgentStatus.DONE, "interactive_ready": False}),
                              patch.object(self.fixture.world, "wait_for_prompt_input",
                                           return_value=herdr.PromptInputTimedOut()) as wait):
                            self.assertIs(turn_end.handle(turn_end.WorkerEvent(str(row.current_session))),
                                          turn_end.TurnOutcome.RETRY_EVIDENCE)
                        wait.assert_called_once()
                spawn.assert_called_once()
                argv = cast(list[str], spawn.call_args.args[0])
                self.assertEqual(argv[2:4], ["deliver-deferred", str(path)])
                with (patch.object(time, "sleep") as delay,
                      patch.object(send, "send", return_value=send.Result("sent", "director received the alert")) as alert):
                    self.assertEqual(detached_runs.main(argv[2:]), 0)
                delay.assert_not_called()
                saved = worker_lifecycle.read_json_object(path)
                if retired:
                    alert.assert_called_once()
                    self.assertIs(saved["push_alert_attempted"], True)
                else:
                    alert.assert_not_called()
                    self.assertEqual(saved["delivery"], f"sent: worker {row.name} at {pane}")

    def test_supervisor_counts_a_herdr_timeout_with_no_receipt(self) -> None:
        self.check_prompt_without_receipt(subprocess.TimeoutExpired("herdr agent prompt", 10), through_herdr=True)

    def test_supervisor_counts_transport_errors_with_no_receipt(self) -> None:
        for error in (herdr_types.HerdrFailure("fixture transport failure"), OSError("fixture I/O failure"),
                      ValueError("fixture invalid transport response"), subprocess.SubprocessError("fixture process failure"),
                      SystemExit("fixture interrupted delivery after the input checkpoint")):
            with self.subTest(error=type(error).__name__):
                case = PaneRunDeliveryTests("runTest")
                case.setUp()
                try:
                    case.check_prompt_without_receipt(error)
                finally:
                    _ = case.doCleanups()

    def check_prompt_without_receipt(self, error: BaseException, *, through_herdr: bool = False) -> None:
        _ = write_config_fixture(self.fixture.root / "conf/detached_runs.conf",
                                 "result_push_retries=1\nresult_push_retry_seconds=5\n")
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        record = self.record(row)
        record["pane_dispatch_id"] = ""
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        self.defer_transcript = True
        server = self.fixture.world.run
        herdr_run = super(pane_support.PaneWorld, self.fixture.world).run
        checks = 0

        def fail_after_input(*arguments: str, deadline: float = math.inf) -> str:
            result = server(*arguments, deadline=deadline)
            if arguments[:3] == ("agent", "prompt", pane):
                if through_herdr:
                    with patch.object(pane_reader, "run_program", side_effect=error):
                        return herdr_run(*arguments, deadline=deadline)
                raise error
            return result

        def finish_delivery_process(record_path: Path) -> int:
            try:
                return deliver_in_fixture(record_path)
            except SystemExit as interrupted:
                self.assertIs(interrupted, error)
                return 1

        def before_retry(_seconds: float) -> None:
            nonlocal checks
            checks += 1
            self.assertLessEqual(checks, 3)
            self.assertEqual(len(self.inputs), 1)
            saved = worker_lifecycle.read_json_object(path)
            self.assertIs(saved.get("completion_pending"), True)
            self.assertEqual(saved.get("push_retries", 0), int(checks > 1))
            self.assertEqual(len(self.notices), int(checks == 3))
            if checks == 3:
                (source, receipt), = self.pending_transcripts
                write_text_atomic(source, source.read_text() + receipt)

        with (patch.object(waiter_fixture, "run_command", return_value=0),
              patch.object(detached_runs, "deliver_in_fresh_process", new=finish_delivery_process),
              patch.dict(os.environ, {"BUILDLOG_SCOPE": "0"}),
              patch.object(self.fixture.world, "run", new=fail_after_input),
              patch.object(time, "sleep", side_effect=before_retry)):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        self.assertEqual(checks, 3)
        self.assertEqual(len(self.inputs), 1)
        (recipient, alert), = self.notices
        self.assertEqual(recipient, self.fixture.parent.id)
        self.assertIn("Result delivery is unconfirmed.", alert)
        self.assertIn("no answer after 10 s" if through_herdr else str(error), alert)
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], f"already delivered: {record['run_id']}")

    def test_supervisor_counts_definite_submit_failures(self) -> None:
        for failure in (pane_reader.HerdrCommandNotStarted, pane_reader.HerdrLaunchRefused, pane_reader.AgentBlocked):
            with self.subTest(failure=failure.__name__):
                case = PaneRunDeliveryTests("runTest")
                case.setUp()
                try:
                    case.check_definite_submit_failure(failure)
                finally:
                    _ = case.doCleanups()

    def test_any_outcome_after_the_input_checkpoint_without_a_receipt_is_unconfirmed(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        record = self.record(row)
        record["pane_dispatch_id"] = ""
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        def unexpected_outcome(*_args: object, receipt: send.WorkerResultSubmission, **_options: object) -> send.Result:
            _ = receipt.before_input()
            return send.Result("retry", "fixture unexpected submit outcome")

        with patch.object(send, "deliver_worker_text", new=unexpected_outcome):
            self.assertEqual(detached_runs.deliver(record, detached_runs.CompletedCommand(0)),
                             detached_runs.UNCONFIRMED_WORKER_RESULT + "fixture unexpected submit outcome")

    def check_definite_submit_failure(self, failure: type[herdr_types.HerdrFailure]) -> None:
        _ = write_config_fixture(self.fixture.root / "conf/detached_runs.conf",
                                 "result_push_retries=1\nresult_push_retry_seconds=5\n")
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        record = self.record(row)
        record["pane_dispatch_id"] = ""
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        server = self.fixture.world.run
        prompts = 0

        def refuse_input(*arguments: str, deadline: float = math.inf) -> str:
            nonlocal prompts
            if arguments[:3] == ("agent", "prompt", pane):
                prompts += 1
                if prompts <= 2:
                    raise failure("fixture prompt did not send input")
                self.assertEqual(self.notices, [])
            return server(*arguments, deadline=deadline)

        def before_retry(_seconds: float) -> None:
            self.assertLessEqual(prompts, 2)
            self.assertEqual(self.inputs, [])
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual(saved.get("push_retries", 0), prompts - 1)

        with (patch.object(waiter_fixture, "run_command", return_value=0),
              patch.dict(os.environ, {"BUILDLOG_SCOPE": "0"}),
              patch.object(self.fixture.world, "run", new=refuse_input),
              patch.object(time, "sleep", side_effect=before_retry)):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        self.assertEqual(prompts, 3)
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(self.notices, [])
        self.assertNotIn("push_alert_delivery", worker_lifecycle.read_json_object(path))

    def test_start_leaves_an_older_result_pending_when_the_pane_is_not_ready(self) -> None:
        _ = write_config_fixture(self.fixture.root / "conf/send.conf", "delivery_timeout=40\n")
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        self.fixture.world.locations[pane]["agent_status"] = "done"
        older = self.record(row, "old-result")
        older.update(pid=DEAD_PID, status="finished", exit_code=0, completion_pending=True,
                     delivery="deferred: worker is not ready for input")
        path = Path(older["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(older))

        output = io.StringIO()
        published: list[bool] = []

        def readiness(target: str) -> herdr.WorkerReadiness:
            self.assertEqual(target, pane)
            published.append("started detached" in output.getvalue())
            return {"agent_status": herdr.AgentStatus.DONE, "interactive_ready": False}

        with (patch.dict(os.environ, {"CODEX_THREAD_ID": row.current_session}),
              patch.object(treekey, "tree_key", return_value="private-tree"),
              patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=0, wait=lambda: 0)),
              patch.object(detached_runs, "_launch_start_cleanup") as launch_cleanup,
              patch.object(self.fixture.world, "readiness", side_effect=readiness),
              patch.object(self.fixture.world, "wait_for_prompt_input", return_value=herdr.PromptInputTimedOut()) as wait,
              contextlib.redirect_stdout(output)):
            self.assertEqual(detached_runs.main(["start", "--", "new-check"]), 0)
            self.assertEqual(published, [])
            launch_cleanup.assert_called_once()
            cleanup_args = cast(tuple[Path, detached_runs.OrphanReapResult, Path | None, Path],
                                launch_cleanup.call_args.args)
            finish_fixture_start_cleanup(*cleanup_args)
        wait.assert_not_called()
        self.assertEqual(published, [])
        self.assertEqual(self.inputs, [])
        self.assertIs(worker_lifecycle.read_json_object(path).get("completion_pending"), True)

    def test_interrupted_result_record_waits_for_a_receipt_without_retyping(self) -> None:
        row = self.fixture.worker(family="claude")
        self.fixture.world.add(row, "w1:p1")
        record = self.record(row)
        record["pid"] = DEAD_PID
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        self.defer_transcript = True

        def interrupt_finish(target: Path, text: str) -> None:
            if target == path:
                saved = cast(detached_runs.RunRecord, json.loads(text))
                if saved["status"] == "finished" and self.inputs:
                    raise KeyboardInterrupt("interrupted before the result receipt")
            write_text_atomic(target, text)

        with patch("scripts.agents.detached_runs.write_text_atomic", interrupt_finish):
            with self.assertRaisesRegex(KeyboardInterrupt, "interrupted before the result receipt"):
                _ = waiter_fixture.run_and_finish(path)

        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertEqual(len(self.inputs), 1)
        finished = worker_lifecycle.read_json_object(path)
        self.assertEqual(finished.get("status"), "finished")
        self.assertIs(finished.get("completion_pending"), True)
        (source, receipt), = self.pending_transcripts
        write_text_atomic(source, source.read_text() + receipt)
        self.assertIs(detached_runs.submit_finished_worker_result(self.run_dir, row,
            worker_input=detached_runs.WorkerResultInput.TYPE), detached_runs.WorkerResultReplay.NONE)
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertEqual(len(self.inputs), 1)
        self.assertIs(worker_lifecycle.read_json_object(path).get("completion_pending"), False)
        (target, alert), = self.notices
        self.assertEqual(target, self.fixture.parent.id)
        self.assertIn("The result may have arrived.", alert)

    def test_pane_result_arrives_after_the_launcher_exits(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        supervisors: list[object] = []

        def start_supervisor(*arguments: object, **options: object) -> SimpleNamespace:
            del options
            supervisors.extend(arguments)
            return SimpleNamespace(pid=998901)

        with patch.dict(os.environ, {"CODEX_THREAD_ID": row.current_session, "BUILDLOG_SCOPE": "0"}), \
                patch.object(detached_runs, "subprocess", SimpleNamespace(
                    Popen=start_supervisor, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT)):
            _ = os.environ.pop("UNIT_RUN_DIR", None)
            _ = os.environ.pop("PLAN_DELEGATE_BOARD_DIR", None)
            self.assertEqual(detached_runs.main(["start", "--label", "private result", "--",
                                             "echo", "result after launcher exit"]), 0)
        paths = list((self.run_dir / detached_runs.DETACHED_RUNS_DIR).glob("*.json"))
        self.assertEqual(len(paths), 1)
        record = cast(detached_runs.RunRecord, json.loads(paths[0].read_text()))
        self.assertEqual(record["staff_id"], row.id)
        self.assertEqual(record["session_dir"], str(self.run_dir))
        self.assertIn("detached_wait.sh", str(supervisors))

        self.assertEqual(waiter_fixture.run_and_finish(paths[0]), 0)

        self.assertEqual([pane for pane, _ in self.inputs], ["w1:p1"])
        self.assertIn("result after launcher exit", self.inputs[0][1])
        self.assertNotIn("End your final reply with this line alone:", self.inputs[0][1])
        self.assertEqual(self.notices, [])

    def test_result_follows_the_current_session_after_rename_and_transfer_during_work(self) -> None:
        row = self.fixture.worker(family="codex")
        record = self.record(row)
        row = staff.rename(row.id, "renamed-worker")
        self.fixture.world.add(row, "w2:p7", family="codex", label="old-label", workspace="w2", tab="w2:t2")
        self.fixture.world.locations["w2:p7"]["agent_status"] = "working"
        sibling = self.fixture.worker("sibling", family="codex")
        self.fixture.world.add(sibling, "w1:p2", family="codex")

        result = detached_runs.deliver(record, detached_runs.CompletedCommand(0))
        self.assertEqual(result, "deferred: worker is working")
        self.assertEqual(self.inputs, [])
        self.fixture.world.locations["w2:p7"]["agent_status"] = "idle"
        result = detached_runs.deliver(record, detached_runs.CompletedCommand(0))

        self.assertIn("w2:p7", result)
        self.assertEqual([pane for pane, _ in self.inputs], ["w2:p7"])
        self.assertIn(record["run_id"], self.inputs[0][1])
        self.assertIn("private verification output", self.inputs[0][1])
        self.assertEqual(self.notices, [])

    def test_delivery_rerun_after_type_types_nothing(self) -> None:
        row = self.fixture.worker(family="claude")
        pane = "w1:p1"
        self.fixture.world.add(row, pane)

        for timing in ("after", "before"):
            with self.subTest(stop=timing):
                self.inputs.clear()
                self.fixture.world.locations[pane]["agent_status"] = "idle"
                record = self.record(row, timing)
                self.interrupt_after_input = timing == "after"
                with contextlib.ExitStack() as fault, self.assertRaisesRegex(SystemExit, f"interrupted {timing} pane input"):
                    if timing == "before":
                        _ = fault.enter_context(patch.object(
                            herdr, "check_target", side_effect=SystemExit("interrupted before pane input")))
                    _ = detached_runs.deliver(record, detached_runs.CompletedCommand(0))
                self.interrupt_after_input = False
                self.assertEqual(len(self.inputs), int(timing == "after"))

                result = detached_runs.deliver(record, detached_runs.CompletedCommand(0))

                if timing == "after":
                    self.assertIn("already delivered", result)
                else:
                    self.assertEqual(result, f"sent: worker {row.name} at {pane}")
                    self.assertIn(f"Detached run: {record['run_id']}", self.inputs[0][1])
                self.assertEqual(len(self.inputs), 1)
                self.assertEqual(self.notices, [])

        for family in ("claude", "codex"):
            with self.subTest(stop="checkpoint_interruption_then_done", family=family):
                self.check_checkpoint_interruption_then_done(family)

    def check_checkpoint_interruption_then_done(self, family: Literal["claude", "codex"]) -> None:
        agent = test_worker.DispatchAgent(self.fixture)
        row = self.fixture.worker(f"checkpoint-{family}", family=family)
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family=family)
        dispatch, reply = self.begin_pane_pass(row)
        delivery = progress_history.dispatch_delivery(worker_panes.worker_pass(row, self.run_dir))
        agent.append(pane, "user", delivery.line)
        record = self.record(row, dispatch)
        record.update(status="finished", pid=DEAD_PID, exit_code=0, pane_dispatch_id=dispatch,
                      finished_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                      completion_pending=True)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        inputs = list(self.inputs)
        notices = len(self.notices)

        def interrupt_after_checkpoint(*arguments: object, **keywords: object) -> None:
            self.assertEqual(arguments[0], pane)
            self.assertIn("proof", keywords)
            self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], detached_runs.WORKER_INPUT_CHECKPOINT)
            raise SystemExit("interrupted checkpoint pane input")

        with (patch.object(self.fixture.world, "_prompt", new=interrupt_after_checkpoint),
              self.assertRaisesRegex(SystemExit, "interrupted checkpoint pane input")):
            _ = detached_runs.deliver(record, detached_runs.CompletedCommand(0))
        result = detached_runs.deliver(record, detached_runs.CompletedCommand(0))
        self.assertEqual(result, detached_runs.WORKER_INPUT_CHECKPOINT + ": interrupted checkpoint pane input")
        self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], result)
        self.assertEqual(self.inputs, inputs)
        self.assertEqual(len(self.notices), notices)

        done = f"DONE {dispatch}"
        agent.append(pane, "assistant", done)
        self.fixture.world.locations[pane]["agent_status"] = "done"
        self.assertEqual(self.native_stop(row, done), 0)
        self.assertEqual(reply.read_text().rstrip(), done)
        self.assertEqual(worker_panes.worker_pass(row, self.run_dir)["status"], "completed")
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], result)
        self.assertIs(saved["completion_pending"], False)
        self.assertNotIn("delivered_at", saved)
        self.assertNotIn("push_alert_attempted", saved)
        self.assertEqual(self.inputs, inputs)
        self.assertEqual(len(self.notices[notices:]), 1)
        self.assertIn("phase 40: done", self.notices[-1][1])

    def test_concurrent_deliveries_type_one_result(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        record = self.record(row)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(detached_runs.deliver, record, detached_runs.CompletedCommand(code)) for code in (0, 0)]
            results = [future.result() for future in futures]
        self.assertEqual(len(self.inputs), 1)
        self.assertTrue(any(result.startswith("sent: worker ") for result in results))
        self.assertIn("already delivered", detached_runs.deliver(record, detached_runs.CompletedCommand(0)))
        self.assertEqual(self.notices, [])

    def test_distinct_run_ids_deliver_the_same_done_message_separately(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        done = self.fixture.root / "done.txt"
        write_text_atomic(done, "Read the verification report.")
        for run_id in ("first", "second"):
            record = self.record(row, run_id)
            record["done_message_file"] = str(done)
            _ = detached_runs.deliver(record, detached_runs.CompletedCommand(0))
            _ = detached_runs.deliver(record, detached_runs.CompletedCommand(0))
        self.assertEqual(len(self.inputs), 2)
        self.assertIn("Detached run: first", self.inputs[0][1])
        self.assertIn("Detached run: second", self.inputs[1][1])
        self.assertTrue(all("Read the verification report." in text for _, text in self.inputs))

    def test_stopped_worker_result_reaches_its_holder(self) -> None:
        row = self.fixture.worker()
        self.fixture.world.add(row, "w1:p1", live=False)
        self.assert_holder_result(self.record(row), "worker is stopped")

    def test_closed_worker_result_reaches_its_holder(self) -> None:
        row = self.fixture.worker()
        self.assert_holder_result(self.record(row), "worker pane is closed")

    def test_unknown_process_keeps_the_result_pending_with_one_anomaly(self) -> None:
        row = self.fixture.worker()
        self.fixture.world.add(row, "w1:p1")
        self.fixture.world.unknown["w1:p1"] = "private process read failed"
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(detached_runs.deliver(self.record(row), detached_runs.CompletedCommand(1)),
                             detached_runs.WORKER_READINESS_PENDING)
        self.assertEqual(self.inputs, [])
        self.assertEqual(self.notices, [])
        self.assertEqual(len(errors.getvalue().splitlines()), 1)

    def test_duplicate_native_identity_keeps_the_result_pending(self) -> None:
        row = self.fixture.worker()
        self.fixture.world.add(row, "w1:p1")
        self.fixture.world.add(row, "w2:p2", tab="w2:t2", workspace="w2")
        self.assertEqual(detached_runs.deliver(self.record(row), detached_runs.CompletedCommand(1)),
                         detached_runs.WORKER_READINESS_PENDING)
        self.assertEqual(self.inputs, [])
        self.assertEqual(self.notices, [])

    def test_blocked_worker_result_reaches_its_holder(self) -> None:
        row = self.fixture.worker()
        pane = "w1:p1"
        self.fixture.world.add(row, pane)
        self.fixture.world.locations[pane]["agent_status"] = "blocked"
        record = self.record(row)
        path = Path(record["log"]).with_suffix(".json")

        def notify(options: send.Options, *, membership: staff.StaffSnapshot) -> send.Result:
            with (worker_panes.worker_id_lock(row.id),
                  path.with_name(f".{path.stem}.delivery.lock").open("a") as lock):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self.holder_notice(options, membership=membership)

        with (patch.object(send, "_send", new=notify),
              patch.object(waiter_fixture, "run_command", return_value=0),
              patch.object(time, "sleep", side_effect=SystemExit("fixture stopped the supervisor"))):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved.get("status"), "finished")
        self.assertEqual(saved.get("delivery"), "deferred: worker is blocked")
        self.assertIs(saved.get("completion_pending"), True)
        self.assertNotIn("delivered_at", saved)
        self.assertEqual(self.inputs, [])
        (target, notice), = self.notices
        self.assertEqual(target, f"session:{self.fixture.parent.current_session}")
        self.assertIn(f"Worker {row.name}:", notice)
        self.assertIn("needs input", notice)
        self.assertIn(record["label"], notice)
        self.assertIn(str(path), notice)
        self.assertNotIn("private verification output", notice)

        for status, manual in (("blocked", True), ("working", False), ("blocked", False)):
            with self.subTest(status=status, manual=manual):
                self.fixture.world.locations[pane]["agent_status"] = status
                if manual:
                    self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
                else:
                    self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
                saved = worker_lifecycle.read_json_object(path)
                self.assertEqual(saved.get("delivery"), f"deferred: worker is {status}")
                self.assertIs(saved.get("completion_pending"), True)
                self.assertNotIn("delivered_at", saved)
                self.assertEqual(self.inputs, [])
                self.assertEqual(self.notices, [(target, notice)])

        self.fixture.world.locations[pane]["agent_status"] = "idle"
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        (destination, text), = self.inputs
        self.assertEqual(destination, pane)
        self.assertIn(f"Detached run: {record['run_id']}", text)
        self.assertIn("private verification output", text)
        self.assertEqual(self.notices, [(target, notice)])
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved.get("delivery"), f"sent: worker {row.name} at {pane}")
        self.assertIn("delivered_at", saved)
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertIs(worker_lifecycle.read_json_object(path).get("completion_pending"), False)
        self.assertEqual(self.inputs, [(destination, text)])

        for index, accepted in enumerate((True, False), start=8):
            with self.subTest(blocked_notice_accepted=accepted):
                self.check_blocked_notice_after_refused_push(f"w1:p{index}", accepted=accepted)

    def test_a_result_that_waits_for_the_codex_input_box_reaches_the_director_at_the_retry_limit(self) -> None:
        row = self.fixture.worker("input-box", family="codex")
        pane = "w1:p7"
        self.fixture.world.add(row, pane, family="codex")
        self.fixture.world.screens[pane] = "Update available\n\n  Press enter to continue\n"
        record = self.record(row, "input-box")
        record.update(status="finished", exit_code=0, pid=DEAD_PID, completion_pending=True)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        limit = conf.read("detached_runs").whole("result_push_retries")
        reason = "the Codex input box is not shown"
        with patch.object(send, "send", return_value=send.Result("sent", "notice accepted")) as notify:
            for attempt in range(1, limit + 2):
                with self.subTest(attempt=attempt):
                    self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
                    saved = worker_lifecycle.read_json_object(path)
                    self.assertEqual(saved["delivery"], detached_runs.DEFERRED_WORKER_RESULT + reason)
                    self.assertEqual(saved.get("input_box_notice_accepted", False), attempt >= limit)
                    self.assertEqual(notify.call_count, int(attempt >= limit))
                    # The wait count stops at the limit, so a long wait does not write the record each time.
                    self.assertEqual(saved["input_box_waits"], min(attempt, limit))
        notice = send.body_text(cast(send.Options, notify.call_args.args[0]))
        self.assertIn(f"Detached run {record['run_id']}. The worker takes no input, so the result waits.", notice)
        self.assertIn(f"Reason: {reason}", notice)
        self.assertEqual(self.inputs, [])

        self.fixture.world.screens[pane] = "› \n"
        self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
        (destination, text), = self.inputs
        self.assertEqual(destination, pane)
        self.assertIn(f"Detached run: {record['run_id']}", text)

    def test_draft_holds_the_result_and_sends_one_notice_until_manual_delivery(self) -> None:
        row = self.fixture.worker("draft-worker", family="codex")
        pane = "w1:p7"
        self.fixture.world.add(row, pane, family="codex")
        self.fixture.world.screens[pane] = "› private draft\n"
        record = self.record(row, "draft-run")
        path = Path(record["log"]).with_suffix(".json")
        log = Path(record["log"])

        def notify(options: send.Options) -> send.Result:
            with worker_panes.worker_id_lock(row.id):
                self.assertEqual(worker_lifecycle.read_json_object(path)["delivery"], detached_runs.DRAFT_WORKER_RESULT)
            self.assertEqual(options.to, str(self.fixture.parent.id))
            text = send.body_text(options)
            self.assertIn(row.name, text)
            self.assertIn(record["run_id"], text)
            self.assertIn("a draft is in the input box", text)
            self.assertNotIn("private draft", text)
            return send.Result("sent", "notice accepted")

        with (patch.object(send, "send", side_effect=notify) as notice,
              patch.object(waiter_fixture, "run_command", return_value=0),
              patch.dict(os.environ, {"BUILDLOG_SCOPE": "0"}),
              patch.object(time, "sleep", side_effect=AssertionError("the draft result must wait"))):
            self.assertEqual(waiter_fixture.run_and_finish(path), 0)
            notice.assert_called_once()
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
            notice.assert_called_once()
            held = worker_lifecycle.read_json_object(path)
            self.assertEqual(held["status"], "finished")
            self.assertEqual(held["exit_code"], 0)
            self.assertEqual(held["delivery"], detached_runs.DRAFT_WORKER_RESULT)
            self.assertNotIn("delivered_at", held)
            self.assertEqual(detached_runs.prune_finished(path.parent), [])
            self.assertEqual(log.read_text(), "private verification output\n")

            self.fixture.world.screens[pane] = "› \n"
            with patch.object(send, "deliver_worker_text", wraps=send.deliver_worker_text) as submit:
                self.assertEqual(detached_runs.main(["finish", str(path)]), 0)
                self.assertEqual(detached_runs.main(["deliver-deferred", str(path), "--complete"]), 0)
                self.assertEqual(detached_runs.main(["deliver", "--automatic", str(path)]), 0)
                self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
                submit.assert_not_called()
                self.assertEqual(worker_lifecycle.read_json_object(path), held)
                self.assertEqual(self.inputs, [])

            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
            notice.assert_called_once()
        (destination, text), = self.inputs
        self.assertEqual(destination, pane)
        self.assertIn(f"Detached run: {record['run_id']}", text)
        self.assertIn("private verification output", text)
        self.assertIn("worker_result_receipt", worker_lifecycle.read_json_object(path))

    def test_a_result_whose_turn_ended_with_an_error_reaches_the_director_once(self) -> None:
        row = self.fixture.worker("turn-error", family="codex")
        pane = "w1:p7"
        self.fixture.world.add(row, pane, family="codex")
        backend = staff.backend(row)
        assert isinstance(backend, staff.CodexBackend)
        source = worker_admission.transcript_source(row, backend)
        submitted_at = time.time() - 2
        record = self.record(row, "turn-error")
        record.update(status="finished", exit_code=0, pid=DEAD_PID, completion_pending=True,
                      delivery=f"already delivered: {record['run_id']}", delivered_at=submitted_at + 1,
                      worker_result_attempt={"session": str(row.current_session), "submitted_at": submitted_at,
                                             "transcript_path": str(source),
                                             "transcript_identity": file_lock.device_key(source)})
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        # The error comes before delivered_at; the first submit bounds the read.
        error_at = datetime.fromtimestamp(submitted_at + 0.5, timezone.utc).isoformat()
        with source.open("a", encoding="utf-8") as stream:
            _ = stream.write(json.dumps({"timestamp": error_at, "type": "event_msg", "payload": {
                "type": "task_complete", "last_agent_message": None,
                "error": {"message": "This content was flagged for possible cybersecurity risk."}}}) + "\n")
        with patch.object(send, "send", return_value=send.Result("sent", "notice accepted")) as notify:
            for _ in range(2):
                _ = waiter_fixture.finish(path, 0)
        notify.assert_called_once()
        notice = send.body_text(cast(send.Options, notify.call_args.args[0]))
        self.assertIn(f"Detached run {record['run_id']}. The worker took the result, and its turn ended with an error.", notice)
        self.assertIn("Error: This content was flagged for possible cybersecurity risk.", notice)
        self.assertIs(worker_lifecycle.read_json_object(path).get("turn_failed_notice_accepted"), True)

    def test_a_result_the_worker_did_not_take_gives_no_failed_turn_notice(self) -> None:
        row = self.fixture.worker("turn-error-undelivered", family="codex")
        pane = "w1:p8"
        self.fixture.world.add(row, pane, family="codex")
        backend = staff.backend(row)
        assert isinstance(backend, staff.CodexBackend)
        source = worker_admission.transcript_source(row, backend)
        submitted_at = time.time() - 2
        error_at = datetime.fromtimestamp(submitted_at + 0.5, timezone.utc).isoformat()
        with source.open("a", encoding="utf-8") as stream:
            _ = stream.write(json.dumps({"timestamp": error_at, "type": "event_msg", "payload": {
                "type": "task_complete", "last_agent_message": None,
                "error": {"message": "This content was flagged for possible cybersecurity risk."}}}) + "\n")
        # The last case is the control: the same record with an "already delivered" text sends the notice.
        cases = (("sent", f"sent: worker {row.name} at {pane}", 0),
                 ("unconfirmed", "unconfirmed: herdr agent prompt: agent_prompt_stalled", 0),
                 ("none", "", 0), ("delivered", "already delivered: ", 1))
        for run_id, delivery, notices in cases:
            with self.subTest(delivery=delivery):
                record = self.record(row, f"undelivered-{run_id}")
                record.update(status="finished", exit_code=0, pid=DEAD_PID, pane_dispatch_id=run_id,
                              delivery=delivery + (record["run_id"] if delivery.startswith("already") else ""),
                              worker_result_attempt={"session": str(row.current_session), "submitted_at": submitted_at,
                                                     "transcript_path": str(source),
                                                     "transcript_identity": file_lock.device_key(source)})
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))
                with patch.object(send, "send", return_value=send.Result("sent", "notice accepted")) as notify:
                    detached_runs.report_failed_turns(self.run_dir, row, run_id)
                self.assertEqual(notify.call_count, notices)
                self.assertIs(worker_lifecycle.read_json_object(path).get("turn_failed_notice_accepted"), bool(notices) or None)

    def check_blocked_notice_after_refused_push(self, pane: str, *, accepted: bool) -> None:
        name = f"blocked-notice-{pane.rsplit('p', 1)[-1]}"
        row = self.fixture.worker(name)
        record = self.record(row, name)
        record.update(status="finished", exit_code=9, pid=DEAD_PID, completion_pending=True)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))
        refused = send.RefusedRelayRequest("failed", "the result relay refused the request")
        failure = detached_runs.FAILED_RESULT_PUSH + f"failed: {refused.detail}"
        with patch.object(send, "_send", return_value=refused) as push:
            self.assertEqual(detached_runs.deliver(record, detached_runs.CompletedCommand(9)), failure)
        push.assert_called_once()

        self.fixture.world.add(row, pane)
        self.fixture.world.locations[pane]["agent_status"] = "blocked"
        notice = send.Result("sent", "notice accepted") if accepted else send.Result("failed", "notice failed")
        inputs = list(self.inputs)
        with patch.object(send, "_send", return_value=notice) as notify:
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
        notify.assert_called_once()
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], "deferred: worker is blocked")
        self.assertIs(saved["completion_pending"], True)
        self.assertEqual(saved.get("blocked_notice_accepted", False), accepted)
        self.assertNotIn("delivered_at", saved)
        self.assertEqual(self.inputs, inputs)

        with patch.object(send, "send", return_value=send.Result("sent", "alert accepted")) as alert:
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        alert.assert_not_called()
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], "deferred: worker is blocked")
        self.assertNotIn("push_alert_attempted", saved)
        self.assertNotIn("delivered_at", saved)

        self.fixture.world.locations[pane]["agent_status"] = "idle"
        if accepted:
            with patch.object(detached_runs, "_resume_orphan_result") as resume:
                detached_runs.resume_pending_worker_results(self.run_dir, row.id)
            resume.assert_any_call(path)
        self.assertIsInstance(detached_runs.submit_finished_worker_result(self.run_dir, row,
            worker_input=detached_runs.WorkerResultInput.TYPE), detached_runs.ConfirmedPaneResult)
        self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
        self.assertEqual(len(self.inputs), len(inputs) + 1)
        self.assertEqual(self.inputs[-1][0], pane)
        self.assertIn(f"Detached run: {record['run_id']}", self.inputs[-1][1])
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved["delivery"], f"sent: worker {row.name} at {pane}")
        self.assertIs(saved["completion_pending"], False)

    def test_unreadable_transcript_keeps_the_result_pending_without_input(self) -> None:
        row = self.fixture.worker(family="codex")
        self.fixture.world.add(row, "w1:p1", family="codex")
        source = worker_admission.transcript_source(row, staff.CodexBackend(Path(os.environ["CODEX_HOME"])))
        transcript = source.read_text()
        source.unlink()
        record = self.record(row)
        self.assertEqual(detached_runs.deliver(record, detached_runs.CompletedCommand(1)),
                         detached_runs.WORKER_READINESS_PENDING)
        self.assertEqual(self.inputs, [])
        self.assertEqual(self.notices, [])

        write_text_atomic(source, transcript)
        self.fixture.world.remove_pane("w1:p1")
        self.assert_holder_result(record, "worker pane is closed")

    def test_self_stop_result_waits_for_the_worker_transcript(self) -> None:
        row = self.fixture.worker(family="codex")
        pane = "w1:p1"
        self.fixture.world.add(row, pane, family="codex")
        source = worker_admission.transcript_source(row, staff.CodexBackend(Path(os.environ["CODEX_HOME"])))
        transcript = source.read_text()
        source.unlink()
        record = self.record(row)
        record.update(status="finished", stop_reason="The check is obsolete.", self_stop=True, stop_pass_requested=True, exit_code=143)
        path = Path(record["log"]).with_suffix(".json")
        write_text_atomic(path, json.dumps(record))

        self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
        saved = worker_lifecycle.read_json_object(path)
        self.assertIn("deferred: worker transcript is unavailable", str(saved.get("delivery")))
        self.assertNotIn("delivered_at", saved)
        self.assertEqual(self.notices, [])
        self.assertEqual(self.inputs, [])

        write_text_atomic(source, transcript)
        self.fixture.world.remove_pane(pane)
        self.assertIs(detached_runs.submit_finished_worker_result(self.run_dir, row,
            worker_input=detached_runs.WorkerResultInput.TYPE), detached_runs.WorkerResultReplay.RETRY)
        saved = worker_lifecycle.read_json_object(path)
        self.assertEqual(saved.get("delivery"), "deferred: worker pane is closed")
        self.assertNotIn("delivered_at", saved)
        self.assertEqual(self.notices, [])
        self.assertEqual(self.inputs, [])

        self.fixture.world.add(row, pane, family="codex")
        self.assertIsInstance(detached_runs.submit_finished_worker_result(self.run_dir, row,
            worker_input=detached_runs.WorkerResultInput.TYPE), detached_runs.ConfirmedPaneResult)
        self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
        (target, text), = self.inputs
        self.assertEqual(target, pane)
        self.assertIn("Result: STOPPED (exit 143)", text)
        self.assertIn("Stop reason: The check is obsolete.", text)
        self.assertEqual(self.notices, [])

    def test_retired_worker_self_stop_reaches_the_director_and_can_be_pruned(self) -> None:
        for case in ("direct", "deferred", "unreadable", "offline"):
            with self.subTest(case=case):
                row = self.fixture.worker(f"retired-{case}")
                record = self.record(row, f"retired-result-{case}")
                record.update(status="finished", exit_code=143, stop_reason="The check is obsolete.",
                              self_stop=True, stop_pass_requested=True)
                if case == "deferred":
                    record.update(delivery="deferred: worker pane is closed", completion_pending=False)
                if case == "offline":
                    record.update(status="running", pid=DEAD_PID, tree_key="private-tree")
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))
                self.assertIsNotNone(staff.retire(row.id))
                if case == "offline":
                    self.assert_offline_director_result(record, path)
                    continue
                if case == "unreadable":
                    state_path = self.run_dir / unit_runs.STATE_FILE
                    state = state_path.read_text()
                    write_text_atomic(state_path, "{")
                    try:
                        self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
                        self.assertEqual(self.notices, [])
                        saved = worker_lifecycle.read_json_object(path)
                        self.assertTrue(str(saved.get("delivery")).startswith("deferred: director unavailable"))
                        self.assertNotIn("delivered_at", saved)
                        self.assertEqual(detached_runs.prune_finished(path.parent), [])
                    finally:
                        write_text_atomic(state_path, state)
                if case in ("deferred", "unreadable"):
                    self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [])
                self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
                self.assertEqual(self.inputs, [])
                target, message = self.notices.pop()
                self.assertEqual(self.notices, [])
                self.assertEqual(target, self.fixture.parent.id)
                self.assertIn("Result: STOPPED (exit 143)", message)
                self.assertIn("Stop reason: The check is obsolete.", message)
                self.assertIn("delivered_at", worker_lifecycle.read_json_object(path))
                self.assertEqual(detached_runs.prune_finished(path.parent), [path.stem])

    def test_retired_worker_self_stop_checks_receipts_without_resending(self) -> None:
        self.defer_transcript = True
        for earlier_refusal in (False, True):
            with self.subTest(earlier_refusal=earlier_refusal):
                row = self.fixture.worker(f"retired-unconfirmed-{earlier_refusal}", family="codex")
                pane = "w1:p1"
                self.fixture.world.add(row, pane, family="codex")
                record = self.record(row, f"retired-unconfirmed-{earlier_refusal}")
                record.update(status="finished", exit_code=143, stop_reason="The check is obsolete.",
                              self_stop=True, stop_pass_requested=True)
                if earlier_refusal:
                    record["delivery"] = detached_runs.FAILED_RESULT_PUSH + "refused: fixture refusal"
                path = Path(record["log"]).with_suffix(".json")
                write_text_atomic(path, json.dumps(record))
                result = detached_runs.CompletedCommand(143)
                pending = detached_runs.deliver(record, result)
                self.assertEqual(pending, detached_runs.UNCONFIRMED_WORKER_RESULT
                                 + "the worker transcript has no result receipt")
                self.fixture.world.remove_pane(pane)
                self.assertIsNotNone(staff.retire(row.id))

                with (patch.object(send, "send") as push,
                      patch.object(detached_runs, "_result_received", side_effect=[False, True]) as receipt):
                    self.assertEqual(detached_runs.deliver(record, result), pending)
                    self.assertNotIn("delivered_at", worker_lifecycle.read_json_object(path))
                    self.assertEqual(detached_runs.deliver(record, result), f"already delivered: {path.stem}")
                push.assert_not_called()
                self.assertEqual(receipt.call_count, 2)
                for checked in receipt.call_args_list:
                    director = cast(staff.StaffRow, checked.args[0])
                    self.assertEqual(director.id, self.fixture.parent.id)
        self.assertEqual(len(self.inputs), 2)
        self.assertEqual(self.notices, [])

    def assert_offline_director_result(self, record: detached_runs.RunRecord, path: Path) -> None:
        self.holder_sender.close()
        self.fixture.world.remove_pane("w1:p0")
        tree_key = "private-tree"
        command = record["command"]
        name = record["worker"]
        destination = f"staff:{self.fixture.parent.id}"
        identity = staff.StaffId(record["staff_id"])
        with patch.object(detached_run_process, "supervises", return_value=False):
            for ended in (False, True):
                with (self.subTest(command_ended=ended),
                      patch.object(detached_runs, "_command_has_ended", return_value=ended)):
                    twin = detached_runs.live_twin(path.parent, identity, command, tree_key)
                    if ended:
                        self.assertIsNone(twin)
                    else:
                        self.assertIsNotNone(twin)
        with (patch.object(send, "STATE", self.fixture.root / "messages"),
              patch.object(roster, "roster", return_value=roster.Roster([], [])),
              patch.object(roster, "peer_roster", return_value=roster.Roster([], [])),
              patch.object(unit_lookup, "checked_conversation", return_value=unit_lookup.ProvedAbsentUnit()),
              patch.object(sessions, "read_registry", return_value=sessions.RegistryRead((), ()))):
            self.assertEqual(detached_runs.reap_orphans(str(self.run_dir)), [record["run_id"]])
            saved = worker_lifecycle.read_json_object(path)
            self.assertEqual(saved.get("status"), "finished")
            self.assertTrue(str(saved.get("delivery")).startswith("queued: "))
            self.assertEqual(detached_runs.main(["deliver", str(path)]), 0)
            queued, = send.read_queue(send.queue_path(destination))
            self.assertIn(f"Detached run: {record['run_id']}", queued["text"])
            self.assertIn("Result: STOPPED (exit 143)", queued["text"])

        _ = self.fixture.worker(name, family="codex")
        with (patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": ""}),
              patch.object(treekey, "tree_key", return_value=tree_key),
              patch.object(subprocess, "Popen", return_value=SimpleNamespace(pid=0)) as spawn):
            self.assertEqual(detached_runs.main(["start", "--session-dir", str(self.run_dir), "--to", name,
                                                "--", *command]), 0)
        spawn.assert_called_once()



class SignaledWaiterFinishTests(unittest.TestCase):
    """A finisher completes a signaled run whose command already ended."""

    def test_a_stale_signal_note_with_a_gone_leader_finishes_the_saved_exit(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = root / "config"
        config.mkdir()
        for name in ("detached_runs", "shutdown"):
            _ = copy_config_file_fixture(Path(__file__).resolve().parents[2] / f"config/{name}.conf",
                                         config / f"{name}.conf")
        self.enterContext(patch.dict(os.environ, {**waiter_fixture.private_run_roots(root), "CONF_DIR": str(config)}))
        queue = root / "state" / detached_runs.FINISH_QUEUE_NAME
        queue.mkdir(parents=True)
        path = root / "run.json"
        write_text_atomic(path, "{}")
        write_text_atomic(path.with_suffix(".exit"), "143\n")
        (queue / path.name).symlink_to(path)
        # The waiter saved the signal note. The first finisher sent TERM and exited before the exit file.
        (queue / f"{path.stem}.signaled").touch()
        leader = subprocess.Popen(["true"])
        self.assertEqual(leader.wait(timeout=TEST_HANG_GUARD_SECS), 0)
        record: detached_runs.RunRecord = {
            "run_id": path.stem, "status": "running", "session_dir": str(root), "worker": "", "staff_id": "",
            "label": "fixture", "command": ["true"], "log": str(root / "run.log"), "started_at": 0.0,
            "pid": DEAD_PID, "director_dir": str(root), "done_message_file": str(root / "done.txt"),
            "command_group": leader.pid, "command_pid": leader.pid, "command_started": "fixture start"}
        signal_command = detached_runs._signal_waiter_command  # pyright: ignore[reportPrivateUsage]
        calls: list[Path] = []

        def signal_once(path: Path, record: detached_runs.RunRecord, deadline: float | None, now: float) -> float:
            calls.append(path)
            if len(calls) > 1:
                raise AssertionError("the finisher signaled the ended command again")
            return signal_command(path, record, deadline, now)

        lock = os.open(path.parent / detached_runs.FOLDER_FINISH_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        with (patch.object(detached_runs, "_read_record_if_present", return_value=record),
              patch.object(detached_runs, "_signal_waiter_command", signal_once),
              patch.object(detached_runs, "_finish_queued", return_value=0) as finish):
            self.assertEqual(detached_runs.main(["finish-folder", str(path.parent), str(lock)]), 0)
        self.assertEqual(calls, [path])
        finish.assert_called_once_with(path)


if __name__ == "__main__":
    _ = unittest.main()
