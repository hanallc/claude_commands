"""Test that a call of a tool's main in the test process gives the result of a child start."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import importlib.util
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
from typing import cast
import unittest
from unittest import mock

from scripts.lib import fsync_test_support
from scripts.lib.in_process_test_support import CallRefused, call_main
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

TOOL = """
import os, signal, subprocess, sys, threading

stop = threading.Event()
worker = threading.Thread(target=stop.wait, name="fixture-tool-thread")


def main():
    case = sys.argv[1]
    print("arguments", sys.argv[1:])
    print("folder", os.path.basename(os.getcwd()))
    print("fixture", os.environ.get("FIXTURE"), "home" in os.environ)
    print("input", sys.stdin.read() if case == "input" else "")
    print("to error output", file=sys.stderr)
    subprocess.run(["sh", "-c", "echo child output; echo child error >&2"], check=True)
    if case == "state":
        os.environ["FIXTURE"] = "changed"
        sys.path.insert(0, "/tool/path")
        os.umask(0o077)
        signal.signal(signal.SIGUSR1, signal.SIG_IGN)
        os.chdir("/")
    if case == "thread":
        worker.start()
    if case == "text exit":
        raise SystemExit("a text exit")
    if case == "error":
        raise ValueError("a fixture error")
    if case == "none":
        return None
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
"""


@dataclass(frozen=True)
class ToolFixture:
    """A stdlib tool in a temporary folder, loaded as a module of the test process."""
    path: Path
    main: Callable[[], object]
    stop: threading.Event
    worker: threading.Thread
    environment: dict[str, str]

    def stop_worker(self) -> None:
        self.stop.set()
        if self.worker.ident is None:
            return
        self.worker.join(TEST_HANG_GUARD_SECS)
        if self.worker.is_alive():
            raise AssertionError(f"Thread {self.worker.name} did not stop within {TEST_HANG_GUARD_SECS} seconds")

    def call(self, case: str, *, input: str | None = None) -> subprocess.CompletedProcess[str]:
        return call_main(self.main, [self.path, case, "second argument"], env=self.environment,
                         cwd=self.path.parent / "work", input=input)

    def child(self, case: str, *, input: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(self.path), case, "second argument"], env=self.environment,
                              cwd=self.path.parent / "work", input=input, capture_output=True, text=True,
                              timeout=TEST_HANG_GUARD_SECS, check=False)


def tool_fixture(root: Path) -> ToolFixture:
    path = root / "tool.py"
    _ = path.write_text(TOOL, encoding="utf-8")
    (root / "work").mkdir()
    spec = importlib.util.spec_from_file_location("in_process_fixture_tool", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return ToolFixture(path, cast(Callable[[], object], getattr(module, "main")),
                       cast(threading.Event, getattr(module, "stop")),
                       cast(threading.Thread, getattr(module, "worker")),
                       {"PATH": os.environ["PATH"], "FIXTURE": "fixture value"})


class CallMainTests(unittest.TestCase):
    def fixture(self) -> ToolFixture:
        return tool_fixture(Path(self.enterContext(tempfile.TemporaryDirectory())).resolve())

    def test_the_call_gives_the_exit_code_and_output_of_a_child_start(self) -> None:
        tool = self.fixture()
        cases = {"input": "fixture input", "text exit": None, "none": None, "exit": None}
        for case, input in cases.items():
            with self.subTest(case=case):
                child, called = tool.child(case, input=input), tool.call(case, input=input)
                self.assertEqual((called.returncode, called.stdout, called.stderr),
                                 (child.returncode, child.stdout, child.stderr))
                self.assertEqual(cast(list[str], called.args), [str(tool.path), case, "second argument"])

    def test_an_error_prints_its_traceback_and_exits_one(self) -> None:
        called = self.fixture().call("error")
        self.assertEqual(called.returncode, 1)
        self.assertTrue(called.stderr.startswith("to error output\nchild error\nTraceback (most recent call last):\n"),
                        called.stderr)
        self.assertTrue(called.stderr.endswith("ValueError: a fixture error\n"), called.stderr)

    def test_the_call_restores_the_test_process_after_it(self) -> None:
        argv, path, folder = list(sys.argv), list(sys.path), os.getcwd()
        environment = dict(os.environ)
        handler = signal.getsignal(signal.SIGUSR1)
        mask = os.umask(0o022)
        self.addCleanup(os.umask, mask)
        called = self.fixture().call("state")
        self.assertEqual(called.returncode, 3, called.stderr)
        self.assertEqual((sys.argv, sys.path, os.getcwd(), dict(os.environ)), (argv, path, folder, environment))
        self.assertIs(signal.getsignal(signal.SIGUSR1), handler)
        self.assertEqual(os.umask(0o022), 0o022)

    def test_a_mock_in_a_module_of_scripts_or_another_thread_refuses_the_call(self) -> None:
        tool = self.fixture()
        with mock.patch.object(fsync_test_support, "skip_fsync"):
            with self.assertRaisesRegex(CallRefused, r"scripts\.lib\.fsync_test_support\.skip_fsync is a mock"):
                _ = tool.call("none")
        with mock.patch.dict(sys.modules, {"scripts.fixture_module": mock.MagicMock()}):
            with self.assertRaisesRegex(CallRefused, r"scripts\.fixture_module is a mock"):
                _ = tool.call("none")
        release = threading.Event()
        thread = threading.Thread(target=release.wait)
        thread.start()
        try:
            with self.assertRaisesRegex(CallRefused, "another thread runs"):
                _ = tool.call("none")
        finally:
            release.set()
            thread.join(TEST_HANG_GUARD_SECS)

    def test_a_tool_that_leaves_a_thread_running_fails_the_call(self) -> None:
        tool = self.fixture()
        self.addCleanup(tool.stop_worker)
        with self.assertRaisesRegex(CallRefused, "left a thread running"):
            _ = tool.call("thread")


if __name__ == "__main__":
    _ = unittest.main()
