"""The type check hook says "passed" only when basedpyright checked the file."""

from __future__ import annotations

import io
import json
import os
import runpy
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import FunctionType
from typing import cast, override
from unittest.mock import patch

from scripts.build_hold.shared_state_defaults import target_directory
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import process_group
from scripts.lib.sigint_test_support import with_default_sigint
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_process_group import process_ended


HOOK = Path(__file__).with_name("post-tool-use-basedpyright.py")
SILENT = {"continue": True}
LEADER_WAIT = process_group.wait_for_group_leader_exit


def diagnostic(severity: str, message: str) -> dict[str, object]:
    return {"file": "/project/edited.py", "severity": severity, "message": message,
            "range": {"start": {"line": 3, "character": 0}, "end": {"line": 3, "character": 1}}}


def report(*diagnostics: dict[str, object], files: int = 1) -> str:
    severities = [item["severity"] for item in diagnostics]
    return json.dumps({
        "generalDiagnostics": diagnostics,
        "summary": {"filesAnalyzed": files, "errorCount": severities.count("error"),
                    "warningCount": severities.count("warning")},
    })


class HookFixture(unittest.TestCase):
    root: Path = Path()
    edited: Path = Path()
    program: Path = Path()
    started: Path = Path()
    environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.edited = self.root / "project/edited.py"
        self.program = self.root / "bin/basedpyright"
        self.started = self.root / "started"
        self.environment = {"PATH": str(self.program.parent), "HOME": str(self.root / "home"),
                            "BUILD_HOLD_DIR": str(self.root / "build-hold")}
        for folder in (self.edited.parent, self.program.parent):
            folder.mkdir()
        _ = (self.edited.parent / "pyrightconfig.json").write_text("{}")

    def install(self, body: str, interpreter: str = sys.executable) -> None:
        """Write a basedpyright program that records its start and runs the Python text."""
        _ = self.program.write_text(f"#!{interpreter}\nopen({str(self.started)!r}, 'w').close()\n{body}\n")
        self.program.chmod(0o755)

    def install_output(self, stdout: str, exit_code: int = 0, *, stderr: str = "") -> None:
        self.install(f"import sys\nprint({stdout!r}, end='')\nprint({stderr!r}, end='', file=sys.stderr)\n"
                     + f"raise SystemExit({exit_code})")

    def edit_payload(self) -> str:
        return json.dumps({"tool_name": "Edit", "tool_input": {"file_path": str(self.edited)}})

    def run_hook(self, payload: str | None = None, *, time_limit: float = 600) -> dict[str, object]:
        """Run the hook file. The test folder is below a temp root, so the hook gets no temp roots."""
        if payload is None:
            payload = self.edit_payload()
        main = cast(FunctionType, runpy.run_path(str(HOOK))["main"])
        output = io.StringIO()
        with (patch.dict(os.environ, self.environment, clear=True),
              patch.dict(main.__globals__, TEMP_ROOTS=(), CHECK_TIME_LIMIT_SECONDS=time_limit),
              patch.object(sys, "stdin", io.StringIO(payload)), redirect_stdout(output)):
            _ = cast(object, main())
        return cast(dict[str, object], json.loads(output.getvalue()))


class NotCheckedTests(HookFixture):
    edited: Path

    def assert_not_checked(self, reason: str, *, time_limit: float = 600) -> None:
        response = self.run_hook(time_limit=time_limit)
        message = f"🐍 not checked: {reason}"
        self.assertEqual(response, {
            "systemMessage": message,
            "hookSpecificOutput": {"hookEventName": "PostToolUse",
                                   "additionalContext": f"{message}\nFile: {self.edited}"},
        })

    def test_signal_names_the_signal(self) -> None:
        self.install("import os, signal\nos.kill(os.getpid(), signal.SIGTERM)\nsignal.pause()")
        self.assert_not_checked("SIGTERM stopped basedpyright")

    def test_shell_wrapper_exit_code_names_the_signal(self) -> None:
        self.install_output("", 128 + 9, stderr="Killed\n")
        self.assert_not_checked("SIGKILL stopped basedpyright")

    def test_python_wrapper_exit_code_names_the_signal(self) -> None:
        """The installed wrapper calls sys.exit(-15) when a signal stops its node child."""
        self.install_output("", -15)
        self.assert_not_checked("SIGTERM stopped basedpyright")

    def test_time_limit(self) -> None:
        self.install("import time\ntime.sleep(60)")
        self.assert_not_checked("basedpyright did not end in 0.1 seconds", time_limit=0.1)

    def test_fatal_error_exit_code(self) -> None:
        self.install_output(report(), 2)
        self.assert_not_checked("basedpyright ended with exit code 2 (fatal error)")

    def test_config_error_exit_code(self) -> None:
        self.install_output(report(), 3)
        self.assert_not_checked("basedpyright ended with exit code 3 (config error)")

    def test_wrong_arguments_exit_code(self) -> None:
        self.install_output(report(), 4)
        self.assert_not_checked("basedpyright ended with exit code 4 (wrong arguments)")

    def test_exit_code_reason_has_the_first_stderr_line(self) -> None:
        self.install_output("", 4, stderr="\n  File or directory edited.py does not exist\nsecond line\n")
        self.assert_not_checked("basedpyright ended with exit code 4 (wrong arguments): "
                                + "File or directory edited.py does not exist")

    def test_unknown_exit_code(self) -> None:
        self.install_output(report(), 255)
        self.assert_not_checked("basedpyright ended with exit code 255")

    def test_crash_without_output(self) -> None:
        self.install("raise RuntimeError('crash')")
        self.assert_not_checked("basedpyright gave no output (exit code 1): Traceback (most recent call last):")

    def test_empty_output(self) -> None:
        self.install_output("\n")
        self.assert_not_checked("basedpyright gave no output (exit code 0)")

    def test_output_is_not_json(self) -> None:
        self.install_output("0 errors")
        self.assert_not_checked("the basedpyright output is not JSON")

    def test_json_without_summary(self) -> None:
        self.install_output("{}")
        self.assert_not_checked("the basedpyright output has no valid summary")

    def test_json_that_is_not_an_object(self) -> None:
        self.install_output("[]")
        self.assert_not_checked("the basedpyright output has no valid summary")

    def test_summary_without_file_count(self) -> None:
        self.install_output('{"generalDiagnostics": [], "summary": {"errorCount": 0, "warningCount": 0}}')
        self.assert_not_checked("the basedpyright output has no valid summary")

    def test_summary_with_null_file_count(self) -> None:
        self.install_output(
            '{"generalDiagnostics": [], "summary": {"filesAnalyzed": null, "errorCount": 0, "warningCount": 0}}')
        self.assert_not_checked("the basedpyright output has no valid summary")

    def test_summary_with_null_error_count(self) -> None:
        self.install_output(
            '{"generalDiagnostics": [], "summary": {"filesAnalyzed": 1, "errorCount": null, "warningCount": 0}}')
        self.assert_not_checked("the basedpyright output has no valid summary")

    def test_summary_with_null_warning_count(self) -> None:
        self.install_output(
            '{"generalDiagnostics": [], "summary": {"filesAnalyzed": 1, "errorCount": 0, "warningCount": null}}')
        self.assert_not_checked("the basedpyright output has no valid summary")

    def test_no_file_analyzed(self) -> None:
        self.install_output(report(files=0))
        self.assert_not_checked("basedpyright analyzed no file")

    def test_not_installed(self) -> None:
        self.assert_not_checked("basedpyright is not installed")

    def test_program_does_not_start(self) -> None:
        """A missing interpreter gives the same error as a program that disappears before the start."""
        self.install("", interpreter="/missing/interpreter")
        self.assert_not_checked(f"basedpyright did not start ([Errno 2] No such file or directory: '{self.program}')")

    def test_folder_is_gone(self) -> None:
        self.install_output(report())
        self.edited = self.root / "missing/edited.py"
        self.assert_not_checked(f"basedpyright did not start ([Errno 2] No such file or directory: '{self.edited.parent}')")

    def test_other_error(self) -> None:
        self.install_output(report({"file": "edited.py", "severity": "error"}), 1)
        self.assert_not_checked("the hook had an error (KeyError: 'message')")


class StopTests(HookFixture):
    """The hook leaves no program when it ends the check early."""
    programs: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.programs = self.root / "programs"
        lifeline = self.root / "lifeline"
        self.enterContext(process_group.fixture_process_lifeline(lifeline))
        written = self.root / "programs.new"
        # The program and its child read the lifeline until the test ends.
        self.install("import os\nchild = os.fork()\nif child:\n"
                     + f"    with open({str(written)!r}, 'w') as record:\n"
                     + "        print(os.getpid(), child, file=record)\n"
                     + f"    os.rename({str(written)!r}, {str(self.programs)!r})\n"
                     + f"open({str(lifeline)!r}, 'rb').read()")

    def assert_programs_ended(self) -> None:
        for pid in map(int, self.programs.read_text().split()):
            self.assertTrue(process_ended(pid), f"process {pid} did not end")

    def wait_for_leader(self, process: subprocess.Popen[str] | subprocess.Popen[bytes], timeout: float) -> None:
        """Start the time limit after the child of the program runs."""
        wait_until(self.programs.exists, self.root)
        LEADER_WAIT(process, timeout)

    def test_time_limit_stops_the_child_of_the_program(self) -> None:
        with patch.object(process_group, "wait_for_group_leader_exit", self.wait_for_leader):
            response = self.run_hook(time_limit=0.1)
        self.assertEqual(response["systemMessage"], "🐍 not checked: basedpyright did not end in 0.1 seconds")
        self.assert_programs_ended()

    def assert_signal_stops_the_programs(self, signum: signal.Signals) -> None:
        driver = ("import runpy, sys\nmain = runpy.run_path(sys.argv[1])['main']\n"
                  + f"main.__globals__.update(TEMP_ROOTS=(), CHECK_TIME_LIMIT_SECONDS={TEST_HANG_GUARD_SECS})\nmain()")
        with subprocess.Popen(with_default_sigint([sys.executable, "-c", driver, str(HOOK)]), env=self.environment,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as hook:
            try:
                assert hook.stdin is not None
                _ = hook.stdin.write(self.edit_payload())
                hook.stdin.close()
                wait_until(self.programs.exists, self.root, processes=(hook,))
                hook.send_signal(signum)
                exit_code = hook.wait(timeout=TEST_HANG_GUARD_SECS)
            finally:
                hook.kill()
        self.assert_programs_ended()
        self.assertEqual(exit_code, 128 + signum)

    def test_sigterm_stops_the_programs(self) -> None:
        self.assert_signal_stops_the_programs(signal.SIGTERM)

    def test_sigint_stops_the_programs(self) -> None:
        self.assert_signal_stops_the_programs(signal.SIGINT)

    def test_signals_during_the_stop_do_not_interrupt_it(self) -> None:
        stop = process_group.stop_process_group

        def stop_after_signals(process: subprocess.Popen[str] | subprocess.Popen[bytes]) -> None:
            for signum in (signal.SIGTERM, signal.SIGINT):
                os.kill(os.getpid(), signum)
            stop(process)

        with (patch.object(process_group, "wait_for_group_leader_exit", self.wait_for_leader),
              patch.object(process_group, "stop_process_group", stop_after_signals),
              self.assertRaises(SystemExit) as stopped):
            _ = self.run_hook(time_limit=0.1)
        self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)
        self.assert_programs_ended()


class CheckedTests(HookFixture):
    def test_pass(self) -> None:
        self.install_output(report())
        self.assertEqual(self.run_hook(), {"systemMessage": "✅ basedpyright passed"})

    def test_pass_with_warnings(self) -> None:
        self.install_output(report(diagnostic("warning", "unused")), 1)
        self.assertEqual(self.run_hook(), {
            "systemMessage": "⚠️ basedpyright passed with 1 warning(s)",
            "hookSpecificOutput": {"hookEventName": "PostToolUse",
                                   "additionalContext": "\n⚠️   edited.py:3: unused\n1 warnings\n"},
        })

    def test_error(self) -> None:
        self.install_output(report(diagnostic("error", "wrong type"), diagnostic("warning", "unused")), 1)
        self.assertEqual(self.run_hook(), {
            "systemMessage": "💥 basedpyright failed",
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": "\n❌   edited.py:3: wrong type\n⚠️   edited.py:3: unused\n1 errors, 1 warnings\n",
            },
        })

    def test_error_without_range_keeps_each_diagnostic(self) -> None:
        """basedpyright gives no range for a diagnostic about a whole file."""
        whole_file: dict[str, object] = {"file": "/project/edited.py", "severity": "error", "message": "import cycle"}
        self.install_output(report(whole_file, diagnostic("error", "wrong type"), diagnostic("warning", "unused")), 1)
        self.assertEqual(self.run_hook(), {
            "systemMessage": "💥 basedpyright failed",
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": "\n❌   edited.py: import cycle\n❌   edited.py:3: wrong type\n"
                                     + "⚠️   edited.py:3: unused\n2 errors, 1 warnings\n",
            },
        })

    def test_folder_without_config_hides_warnings(self) -> None:
        (self.edited.parent / "pyrightconfig.json").unlink()
        self.install_output(report(diagnostic("warning", "unused")), 1)
        self.assertEqual(self.run_hook(), {
            "systemMessage": "✅ basedpyright passed (1 unconfigured warning(s) hidden)"})


class BuildHoldTests(HookFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.install_output(report())

    def hold(self, holders: Path) -> None:
        holders.mkdir(parents=True)
        _ = (holders / "alice").write_text(
            '{"holder": "alice", "since": "2026-12-24T10:00:00+00:00", "for": "a test", "release_eta": "unknown"}\n')

    def test_hold_starts_no_check(self) -> None:
        self.hold(self.root / "build-hold")
        response = self.run_hook()
        message = "🐍 not checked: build hold"
        self.assertEqual(response, {
            "systemMessage": message,
            "hookSpecificOutput": {"hookEventName": "PostToolUse",
                                   "additionalContext": f"{message}\nFile: {self.edited}"},
        })
        self.assertFalse(self.started.exists())

    def test_mac_hold_starts_the_check(self) -> None:
        with patch.dict(os.environ, self.environment):
            mac = target_directory("mac")
        self.hold(mac / "holders")
        self.assertEqual(self.run_hook(), {"systemMessage": "✅ basedpyright passed"})
        self.assertTrue(self.started.exists())

    def test_unreadable_hold_folder_starts_the_check(self) -> None:
        _ = (self.root / "build-hold").write_text("a file, not a folder")
        self.assertEqual(self.run_hook(), {"systemMessage": "✅ basedpyright passed"})
        self.assertTrue(self.started.exists())


class SilentTests(HookFixture):
    def test_file_that_is_not_python(self) -> None:
        self.assertEqual(self.run_hook('{"tool_input": {"file_path": "/project/notes.md"}}'), SILENT)

    def test_scratchpad_file(self) -> None:
        self.assertEqual(self.run_hook('{"tool_input": {"file_path": "/scratchpad/probe.py"}}'), SILENT)

    def test_unreadable_input(self) -> None:
        for payload in ("{", "[]", "{}"):
            with self.subTest(payload=payload):
                self.assertEqual(self.run_hook(payload), SILENT)


if __name__ == "__main__":
    _ = unittest.main()
