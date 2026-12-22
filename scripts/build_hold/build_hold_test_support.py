"""Private seeded hold fixtures and real CLI calls without interpreter startup."""

from __future__ import annotations


from collections.abc import Callable
from contextvars import ContextVar
from contextlib import AbstractContextManager, redirect_stdout, redirect_stderr
from datetime import UTC, datetime
import io
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import tempfile
import threading
import time
from typing import ClassVar, TypedDict, cast, override
import unittest
from unittest import mock

from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.build_hold import build_hold
from scripts.buildlog import record, store
from scripts.build_queue.admission_test_support import AdmissionFixture, caller_admission
from scripts.lib import test_hang_guard
from scripts.build_hold.override_guard import require_checkout

require_checkout(Path(__file__))

from scripts.lib.socket_test_support import short_socket_directory
from scripts.lint.memory_test_support import fake_memory_readings
from scripts.production.cli_fixture import process_boundary_for_case
from scripts.production import hold_words

# A dated release ETA far ahead. A clock time such as 23:59 passes for one minute each day.
FUTURE_RELEASE_ETA = ("--release-eta", "2099-12-31T23:59", "--zone", "UTC")

_finish_writers: ContextVar[Callable[[], None] | None] = ContextVar("finish_hold_writers", default=None)


FIXTURE_QUOTE = "Hold builds for the fixture."
FIXTURE_SAID_AT = datetime(2026, 10, 1, 15, 30, tzinfo=UTC)


def fixture_hold_words() -> hold_words.HoldWords:
    return hold_words.HoldWords(FIXTURE_QUOTE, Path("/fixture/session.jsonl"), FIXTURE_SAID_AT)


def hold_cli_arguments(arguments: list[str]) -> list[str]:
    if arguments[0] not in {"clear", "drain", "block"} or "--quote" in arguments or "--source" in arguments:
        return arguments
    words = fixture_hold_words()
    return [*arguments, "--quote", words.quote, "--source", str(words.source)]


def fixture_words_patch() -> AbstractContextManager[object]:
    def verify(source: Path, quote: str, now: datetime) -> hold_words.HoldWords:
        return hold_words.HoldWords(quote, source, min(now, FIXTURE_SAID_AT))

    return mock.patch.object(hold_words, "typed_hold_words", side_effect=verify)


FIXTURE_HOLD_CLI = """import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]).resolve().parents[2]))
from scripts.build_hold.build_hold_test_support import fixture_words_patch

sys.argv = sys.argv[1:]
with fixture_words_patch():
    runpy.run_path(sys.argv[0], run_name="__main__")
"""


def fixture_hold_main(arguments: list[str]) -> int:
    with fixture_words_patch():
        return build_hold.main(hold_cli_arguments(arguments))


def invoke_hold(arguments: list[str], environment: dict[str, str], *,
                verified: bool = True) -> subprocess.CompletedProcess[str]:
    output, errors = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, environment, clear=True), redirect_stdout(output), redirect_stderr(errors):
        try:
            status = fixture_hold_main(arguments) if verified else build_hold.main(arguments)
        except SystemExit as error:
            status = error.code if isinstance(error.code, int) else 0 if error.code is None else 1
    return subprocess.CompletedProcess(["python3", str(SCRIPT), *arguments], status, output.getvalue(), errors.getvalue())


class HoldEventRecord(TypedDict):
    target: str
    event: str
    hold_key: str
    holder: str
    reason: str
    at: str
    until: str


SCRIPT = Path(__file__).with_name("build_hold.py")
MEMORY_GATE = Path(__file__).resolve().parent.parent / "lint" / "memory_gate.sh"
# Loaded by every Python process a test starts. It opens a writer on the test's
# FIFO and passes it to each child it starts, so a detached child (the CLI's
# hold-event recorder) holds a writer until it exits, and the test's cleanup
# reads EOF only once nothing it started can still write into its scratch
# directory.
CHILD_LIFETIME = r'''import os
import subprocess

try:
    writer = os.open(os.environ["BUILD_HOLD_TEST_LIFETIME_FIFO"], os.O_WRONLY | os.O_NONBLOCK)
except (KeyError, OSError):
    writer = -1
if writer >= 0:
    original_popen = subprocess.Popen

    class LifetimeChild(original_popen):
        def __init__(self, *args, **kwargs):
            kwargs["pass_fds"] = (*kwargs.get("pass_fds", ()), writer)
            super().__init__(*args, **kwargs)

    subprocess.Popen = LifetimeChild
'''


def write_holder(folder: Path, name: str, since: str, purpose: str, release: str = "unknown") -> Path:
    path = folder / name
    _ = path.write_text(json.dumps({"holder": name, "since": since, "for": purpose, "release_eta": release}) + "\n")
    return path


def recorded_hold_events(root: Path, expected: int) -> list[HoldEventRecord]:
    # Completion, not a polling interval, tells us all records are available.
    # The assertions at the call sites still check their expected contents/count.
    _ = expected
    finish = _finish_writers.get()
    if finish is not None:
        finish()
    rows = [cast(HoldEventRecord, json.loads(line))
            for path in root.rglob("[0-9][0-9][0-9][0-9]-*.jsonl") for line in path.read_text().splitlines()]
    return sorted(rows, key=lambda row: (row["at"], row["event"] != "began"))


class IsolatedBuildHoldTest(unittest.TestCase):
    admission_fixture: AdmissionFixture = cast(AdmissionFixture, cast(object, None))
    scratch: Path = Path()
    socket_dir: Path = Path()
    lifetime_reader: int = -1
    lifetime_writer: int = -1

    seed: ClassVar[Path]
    case: ClassVar[Path]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.seed = Path(temporary.name) / "seed"
        cls.case = Path(temporary.name) / "case"
        (cls.seed / "proc").mkdir(parents=True)
        (cls.seed / "child-lifetime").mkdir()
        _ = (cls.seed / "child-lifetime/sitecustomize.py").write_text(CHILD_LIFETIME)
        _ = (cls.seed / "staff.json").write_text(json.dumps({"schema": 2, "rows": []}))
        (cls.seed / "tools").mkdir()
        systemctl = cls.seed / "tools/systemctl"
        _ = systemctl.write_text("#!/bin/sh\nexit 0\n")
        systemctl.chmod(0o755)

    @override
    def setUp(self) -> None:
        self.scratch = self.case
        _ = shutil.copytree(self.seed, self.scratch)
        self.addCleanup(shutil.rmtree, self.scratch)
        self.socket_dir = Path(self.enterContext(short_socket_directory()))
        proc = self.scratch / "proc"
        _ = self.enterContext(mock.patch.object(build_hold, "PROC_ROOT", proc))
        lifetime = self.scratch / "child-lifetime"
        tools = self.scratch / "tools"
        fifo = lifetime / "writers"
        os.mkfifo(fifo)
        self.lifetime_reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        # Held until cleanup, so the FIFO has had a writer and reports EOF
        # once the last one closes, even when a test starts no child.
        self.lifetime_writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.scratch),
            **interpreter_cache_environment(self.scratch / "cache"),
            "BUILDLOG_DIR": str(self.scratch / "buildlog"),
            "BUILD_HOLD_DIR": str(self.scratch / "holders"),
            "BUILD_HOLD_RELEASE_DIR": str(self.scratch / "release"),
            "BUILD_HOLD_ENFORCER_DIR": str(self.scratch / "enforcer"),
            "BUILD_HOLD_CGROUP_ROOT": str(self.scratch / "cgroup"),
            "PATH": str(tools) + os.pathsep + os.environ.get("PATH", ""),
            "BUILDLOG_HOLD_WAIT_FILE": "", "BUILDLOG_HOLD_WAITER_FILE": "",
            "BUILDLOG_CALL_ID": "", "BUILDLOG_CALLER": "",
            "MAC_TEST_STATE_DIR": str(self.scratch / "mac-state"),
            **fake_memory_readings(self.scratch),
            # No test reads the machine's own session records, or passes for the session that runs it.
            "NOTIFIER_SESSIONS_DIR": str(self.scratch / "sessions"),
            "CLAUDE_CODE_SESSION_ID": "",
            "STAFF_FILE": str(self.scratch / "staff.json"),
            "UNIT_RUN_DIR": "",
            "UNIT_SESSION_DIR": "",
            "BUILD_HOLD_TEST_LIFETIME_FIFO": str(fifo),
            "PYTHONPATH": os.pathsep.join(filter(None, (str(lifetime), os.environ.get("PYTHONPATH", "")))),
        }))
        self.admission_fixture = caller_admission(self, self.scratch, dict(os.environ))
        if not process_boundary_for_case(self):
            self.install_recorder_threads()
        token = _finish_writers.set(self.finish_writers)
        self.addCleanup(_finish_writers.reset, token)
        self.addCleanup(self.reap_recorders)
        self.addCleanup(self.wait_for_detached_writers)

    def install_recorder_threads(self) -> None:
        pending: ContextVar[tuple[Path, threading.Event]] = ContextVar("hold_record_append")
        original_root = store.root
        original_append = store.append_line

        def root() -> Path:
            try:
                return pending.get()[0]
            except LookupError:
                return original_root()

        def append(path: Path, row: object) -> None:
            try:
                pending.get()[1].set()
            except LookupError:
                pass
            original_append(path, row)

        def start_recorder(command: list[str]) -> None:
            log_root = original_root().absolute()
            ready = threading.Event()
            arguments = command[2:]

            def write() -> None:
                token = pending.set((log_root, ready))
                try:
                    _ = record.main(arguments)
                finally:
                    ready.set()
                    pending.reset(token)

            threading.Thread(target=write, name="hold-event-recorder", daemon=True).start()
            # Resolve the row and its path before the caller can change its environment or cwd.
            # Keep the module bindings unchanged while the file write continues.
            self.assertTrue(ready.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS),
                            "The hold event recorder did not report its path")

        _ = self.enterContext(mock.patch.object(record, "detach"))
        _ = self.enterContext(mock.patch.object(store, "root", root))
        _ = self.enterContext(mock.patch.object(store, "append_line", append))
        _ = self.enterContext(mock.patch.object(build_hold, "start_recorder", start_recorder))

    def finish_writers(self) -> None:
        self.reap_recorders()
        self.wait_for_detached_writers()
        fifo = self.scratch / "child-lifetime/writers"
        self.lifetime_reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.lifetime_writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)

    def wait_for_detached_writers(self) -> None:
        """Wait until no process a test started holds its FIFO writer.

        A child opens its writer only when its interpreter loads
        sitecustomize. Under load the FIFO can report EOF before a slow child
        gets there, and the read then finds that child's writer and no data,
        so wait again until a read returns EOF.
        """
        os.close(self.lifetime_writer)
        deadline = time.monotonic() + test_hang_guard.TEST_HANG_GUARD_SECS
        try:
            while True:
                remaining = max(deadline - time.monotonic(), 0)
                readable, _, _ = select.select([self.lifetime_reader], [], [], remaining)
                self.assertTrue(readable, "Detached children did not finish before scratch cleanup")
                try:
                    if os.read(self.lifetime_reader, 1) == b"":
                        return
                except BlockingIOError:
                    pass
        finally:
            os.close(self.lifetime_reader)

    def reap_recorders(self) -> None:
        for thread in threading.enumerate():
            if thread.name == "hold-event-recorder":
                # Wait for each recorder before a test reads its rows or removes its files.
                thread.join(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                self.assertFalse(thread.is_alive())
