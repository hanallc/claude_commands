"""Compare the timed runner with unittest on isolated test modules."""

from __future__ import annotations

from scripts.lib.process_supervisor import ManagedProcess, launch as launch_process
from scripts.lib.checkout_test_support import (STANDALONE_TEST_STARTUP, copy_startup, copy_test_runner,
                                              direct_test_fixture_environment, without_user_test_manager)

from collections.abc import Callable
from contextlib import ExitStack, redirect_stderr
import ctypes
from importlib.util import cache_from_source, source_hash
from io import StringIO
from dataclasses import dataclass
import errno
import json
import math
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import tempfile
import textwrap
from typing import ClassVar, cast, override
import unittest
from unittest.mock import patch


from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import build_folders, conf, conf_fixture, conf_reads
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib.python_startup import message_guard_test_support as message_guard
from scripts.lib.process_group import send_process_group
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.message.process_test_support import OwnedTestProcesses
from scripts.production import gate
from scripts.test_times import module_run
from scripts.test_times.gate_record import ModuleTimes
from scripts.test_times.module_run import FixtureMeasure, TestMeasure

RUNNER = Path(__file__).with_name("module_run.py").resolve()


class ModuleToolProfileTests(unittest.TestCase):
    def test_local_host_kind_accepts_the_configured_machine_alias(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = (root / "machines.conf").write_text("aliases=fixture-workstation\nfixture-workstation.platform=linux\n")
        with patch.dict(os.environ, {"CONF_DIR": str(root)}):
            self.assertIs(cast(object, getattr(module_run.ModuleHostKind, "FIXTURE-WORKSTATION")),
                          module_run.ModuleHostKind.LOCAL)

    def test_profile_refuses_interpreter_overrides(self) -> None:
        repo = RUNNER.parents[2]
        for variable in ("CLAUDE_PYTHON", "GATE_PYTHON", "PYTHONHOME", "__PYVENV_LAUNCHER__"):
            with (self.subTest(variable=variable), patch.dict(os.environ, {variable: sys.executable}),
                  patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "version", ""))
                  as probe):
                self.assertIs(module_run.read_module_tool_profile(repo, module_run.ModuleHostKind.LOCAL),
                              module_run.UnknownModuleInput.UNKNOWN)
                probe.assert_not_called()

    def test_profile_detects_interpreter_edits_with_the_same_python_version(self) -> None:
        repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        launcher = repo / "scripts/lib/py"
        launcher.parent.mkdir(parents=True)
        _ = launcher.write_text("shim implementation\n")
        launcher.chmod(0o700)
        interpreter = repo / "python3"
        _ = interpreter.write_text("first implementation\n")
        interpreter.chmod(0o700)

        def version(args: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            output = f"{interpreter}\nPython 3.13.1\n" if args[0] == str(launcher) else "same version"
            return subprocess.CompletedProcess(args, 0, output, "")

        with (patch.dict(os.environ, {"PATH": os.defpath}, clear=True),
              patch.object(subprocess, "run", side_effect=version)):
            host = module_run.ModuleHostKind.LOCAL
            before = module_run.read_module_tool_profile(repo, host)
            assert isinstance(before, module_run.ModuleToolProfile)
            self.assertEqual(before.versions.python, "Python 3.13.1")
            assert before.python_interpreter is not None
            self.assertEqual(before.python_interpreter.path, str(interpreter.resolve()))
            _ = interpreter.write_text("second implementation\n")
            after = module_run.read_module_tool_profile(repo, host)
            self.assertIsInstance(after, module_run.ModuleToolProfile)
            self.assertNotEqual(before, after)
            interpreter.unlink()
            self.assertIs(module_run.read_module_tool_profile(repo, host), module_run.UnknownModuleInput.UNKNOWN)

    def test_profile_uses_the_gate_launchers_and_refuses_a_failed_version(self) -> None:
        repo = RUNNER.parents[2]
        tools = {
            "git": "git version 2.51.0",
            "/fixture/checker": "basedpyright 1.31.0",
            "node": "v22.0.0",
            "google-chrome": "Chromium 141.0.0",
        }
        bootstrap = str(repo / "scripts/lib/py")
        interpreter_version = "Python 3.13.2"

        def version(args: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            if args[0] == bootstrap:
                self.assertEqual(args[1:3], ["-I", "-c"])
                return subprocess.CompletedProcess(args, 0, f"{sys.executable}\n{interpreter_version}\n", "")
            self.assertEqual(args[1:], ["--version"])
            output = tools[args[0]]
            if not output:
                return subprocess.CompletedProcess(args, 1, "version output", "probe failure")
            return subprocess.CompletedProcess(args, 0, output, "")

        with (patch.dict(os.environ, {"GATE_BASEDPYRIGHT": "/fixture/checker"}, clear=True),
              patch.object(subprocess, "run", side_effect=version) as probe):
            host = module_run.ModuleHostKind.LOCAL
            profile = module_run.read_module_tool_profile(repo, host)
            assert isinstance(profile, module_run.ModuleToolProfile)
            self.assertEqual(profile.versions, module_run.ModuleToolVersions(interpreter_version, *tools.values()))
            self.assertTrue(profile.complete())
            self.assertEqual(probe.call_count, len(tools) + 1)
            tools["node"] = ""
            with redirect_stderr(StringIO()) as errors:
                self.assertIs(module_run.read_module_tool_profile(repo, host), module_run.UnknownModuleInput.UNKNOWN)
            self.assertIn("stderr: probe failure\nstdout: version output", errors.getvalue())

FORK_AUDIT_CASES = """\
from collections.abc import Callable
from contextlib import ExitStack
import gc
import json
import os
from pathlib import Path
import sys

gc.disable()
# Preload removal_guard for cleanup of each runner's private folders.
from scripts.lib import conf_reads, descendants, removal_guard, testing_folders
from scripts.test_times import module_run

start_dir = sys.argv[1]
cases = json.load(sys.stdin)
for pattern, output in cases:
    child = os.fork()
    if child == 0:
        # Keep each case's output separate from the exit statuses.
        with Path(output).with_suffix(".stderr").open("w", encoding="utf-8") as log:
            os.dup2(log.fileno(), sys.stderr.fileno())
            os.dup2(log.fileno(), sys.stdout.fileno())
        sys.argv = [module_run.__file__, start_dir, pattern]
        os.environ["TEST_TIMES_OUT"] = output
        owner = module_run.runner_folder_owner(Path(start_dir).resolve())
        with ExitStack() as cleanup:
            module_run.run_with_descendant_cleanup(owner, cleanup)
        sys.exit("The audit runner returned without an exit status.")
    _, status = os.waitpid(child, 0)
    print(os.waitstatus_to_exitcode(status), flush=True)
"""

OUTCOMES = '''\
import os
import unittest
import warnings
from fixture_root import VALUE

class Outcomes(unittest.TestCase):
    def test_pass(self) -> None:
        self.assertEqual(VALUE, 42)
        if os.environ.get("CHECK_REMOVED"):
            self.assertNotIn("TEST_TIMES_OUT", os.environ)

    def test_fail(self) -> None:
        self.fail("fixture failure")

    def test_error(self) -> None:
        raise RuntimeError("fixture error")

    @unittest.skip("fixture skip")
    def test_skip(self) -> None:
        self.fail("A skipped test must not run")

    @unittest.expectedFailure
    def test_expected_failure(self) -> None:
        self.fail("expected fixture failure")

    @unittest.expectedFailure
    def test_unexpected_success(self) -> None:
        pass

    def test_subtest_fail(self) -> None:
        with self.subTest(part="fail"):
            self.fail("subtest failure")
        with self.subTest(part="pass"):
            pass

    def test_subtest_error(self) -> None:
        with self.subTest(part="error"):
            raise ValueError("subtest error")
        with self.subTest(part="fail"):
            self.fail("second subtest failure")
        with self.subTest(part="skip"):
            self.skipTest("subtest skip")
        with self.subTest(part="pass"):
            pass

    def test_warning(self) -> None:
        warnings.warn("fixture warning", DeprecationWarning)

class BrokenClass(unittest.TestCase):
    @classmethod
    def setUpClass(cls: type["BrokenClass"]) -> None:
        raise RuntimeError("fixture class error")

    def test_unreached(self) -> None:
        pass
'''

SUCCESS = '''\
import unittest
from fixture_root import VALUE

class RootImport(unittest.TestCase):
    def test_value(self) -> None:
        self.assertEqual(VALUE, 42)
'''

DISCOVERY_BOUNDARIES = '''\
import os
import unittest

IMPORTED_OUTPUT = os.environ.pop("TEST_TIMES_OUT", None)

class DiscoveryBoundaries(unittest.TestCase):
    test_case: None = None

    def test_failure_with_test_case_attribute(self) -> None:
        self.fail("fixture attribute failure")

    def test_import_environment(self) -> None:
        self.assertIsNone(IMPORTED_OUTPUT, "Discovery must not receive the output path")
'''


ORPHAN_PROCESS = '''\
import os
import select
import signal
import sys
import unittest

class OrphanProcess(unittest.TestCase):
    def test_orphan(self):
        reader, writer = os.pipe()
        intermediate = os.fork()
        if intermediate == 0:
            os.close(reader)
            if os.fork() != 0:
                os._exit(0)
            os.setsid()
            os.write(writer, str(os.getpid()).encode())
            os.close(writer)
            for descriptor in (0, 1, 2):
                os.close(descriptor)
            while True:
                signal.pause()
        os.close(writer)
        pid = int(os.read(reader, 32))
        os.close(reader)
        os.waitpid(intermediate, 0)
        descriptor = os.pidfd_open(pid)
        try:
            print(pid, flush=True)
            sys.stdin.buffer.read(1)
            if __REAP__:
                signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                reaped = select.poll()
                reaped.register(descriptor, select.POLLHUP)
                self.assertTrue(reaped.poll(__HANG_GUARD_MS__), "The orphan remains unreaped")
            if __FAIL__:
                self.fail("fixture failure after orphan launch")
        finally:
            os.close(descriptor)
'''


SENDER_REQUEST = '''\
import os
from pathlib import Path
import shlex
import subprocess
import sys
import unittest
from unittest import mock

from scripts.message import session_send
from scripts.message import session_send_test_support

def setUpModule():
    previous_guard = os.environ.get("TEST_SENDER_GUARD")
    temporary = Path(os.environ["TMPDIR"])
    def check_cleanup():
        assert isinstance(session_send_test_support.refusal_marker, session_send_test_support.SenderGuardNotInstalled)
        assert os.environ.get("TEST_SENDER_GUARD") == previous_guard
        assert not list(temporary.glob("sender-guard-*"))
    unittest.addModuleCleanup(check_cleanup)
    session_send_test_support.forbid_real_sender()
    sys.addaudithook(last_guard)
    if MODE == "setup_exit":
        subprocess.run([python, str(real_sender), "--help"], check=False)
        raise SystemExit(0)

real_sender = Path(session_send.__file__).resolve().with_name("send.py")
python = str(real_sender.parents[1] / "lib/py")

# This safety hook permits only harmless probes and blocks network delivery.
def last_guard(event, arguments):
    if event in ("socket.connect", "socket.sendto", "socket.bind"):
        raise RuntimeError("the sender probe attempted network access")
    if event in ("subprocess.Popen", "os.posix_spawn", "os.exec"):
        command = arguments[1]
    elif event == "os.spawn":
        command = arguments[2]
    elif event == "os.system":
        command = arguments[0]
    else:
        return
    if str(Path(__file__).with_name("fake_sender.py")) not in str(command) and "--help" not in str(command):
        raise RuntimeError("the sender probe attempted a live command")


MODE = __MODE__

class SenderRequest(unittest.TestCase):
    def test_sender(self):
        if MODE == "fake":
            fake = Path(__file__).with_name("fake_sender.py")
            fake.write_text("print('fake sender ran')\\n")
            with mock.patch.object(session_send, "SEND_SCRIPT", fake):
                result = subprocess.run(session_send.session_send_argv("fixture", urgent=False),
                                        capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout, "fake sender ran\\n")
        elif MODE == "cleared_environment":
            child_environment = os.environ.copy()
            marker = session_send_test_support.refusal_marker
            # This isolated process keeps its environment empty through runner completion.
            mock.patch.dict(os.environ, {}, clear=True).start()
            session_send_test_support.forbid_real_sender()
            self.assertIs(session_send_test_support.refusal_marker, marker)
            result = subprocess.run([python, str(real_sender), "--help"],
                                    env=child_environment, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0, result.stderr)
            self.assertEqual(os.environ, {})
            self.assertIsInstance(marker, session_send_test_support.SenderRefusalMarker)
            self.assertEqual(marker.path.read_text(), "real sender refused\\n")
        elif MODE == "caught":
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run([python, str(real_sender), "--help"], check=True)
        else:
            if MODE == "cd":
                command = f"cd {shlex.quote(str(real_sender.parent))} && {shlex.quote(python)} send.py --help"
                directory = None
            elif MODE == "module":
                command = [python, "-m", "scripts.message.send", "--help"]
                directory = real_sender.parents[2]
            else:
                command = [python, str(real_sender), "--help"]
                directory = None
            result = subprocess.run(command, cwd=directory, shell=MODE == "cd", capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

if MODE == "expected_failure":
    SenderRequest.test_sender = unittest.expectedFailure(SenderRequest.test_sender)
'''


@dataclass(frozen=True)
class UnwrittenFixtureTimes:
    """The fixture exited before the runner wrote its times."""


@dataclass(frozen=True)
class FixtureRun:
    timed: subprocess.CompletedProcess[str]
    standard: subprocess.CompletedProcess[str]
    recorded_times: ModuleTimes | UnwrittenFixtureTimes
    standard_sender_folders: list[str]
    timed_sender_folders: list[str]

    @property
    def times(self) -> ModuleTimes:
        if isinstance(self.recorded_times, UnwrittenFixtureTimes):
            raise AssertionError("The fixture exited without a timing report")
        return self.recorded_times


def read_times(path: Path) -> ModuleTimes:
    """Read output without using the product's reader."""
    value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    if not isinstance(value, dict):
        raise AssertionError("The runner must write a JSON object")
    return cast(ModuleTimes, cast(object, value))


def normalized_output(text: str) -> str:
    return re.sub(r"Ran (\d+) tests? in [0-9.]+s", r"Ran \1 tests in <time>s", text)


def run_fixture(root: Path, name: str, source: str) -> FixtureRun:
    folder = root / name
    folder.mkdir()
    _ = (folder / "test_fixture.py").write_text(textwrap.dedent(source), encoding="utf-8")
    output = root / f"{name}.json"
    _ = output.write_text("stale output\n", encoding="utf-8")
    env = direct_test_fixture_environment(root)
    for key in ("TEST_TIMES_OUT", "PYTHONPATH", "PYTHONWARNINGS", "TEST_SENDER_GUARD"):
        _ = env.pop(key, None)
    temporary = root / f"{name}_temporary"
    temporary.mkdir()
    env.update({**interpreter_cache_environment(root / "cache"), "HOME": str(root / "home"), "BUILDLOG_DIR": str(root / "buildlog"),
                "CONF_DIR": str(root / "config"), "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": os.pathsep.join((str(root), str(folder))), "TMPDIR": str(temporary)})
    args = [f"{name}.test_fixture"]
    standard = subprocess.run(
        [str(RUNNER.parents[1] / "lib/py"), "-m", "unittest", *args], cwd=root, env=env,
        capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
    )
    standard_sender_folders = [path.name for path in temporary.glob("sender-guard-*")]
    timed = subprocess.run(
        [str(RUNNER.parents[1] / "lib/py"), str(RUNNER), str(folder), "test_fixture.py"], cwd=root,
        env={**env, "TEST_TIMES_OUT": str(output), "CHECK_REMOVED": "1"},
        capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
    )
    timed_sender_folders = [path.name for path in temporary.glob("sender-guard-*")]
    times = UnwrittenFixtureTimes() if output.read_text() == "stale output\n" else read_times(output)
    return FixtureRun(timed, standard, times, standard_sender_folders, timed_sender_folders)


class LiveConfigGuardTests(unittest.TestCase):
    def test_isolated_child_records_git_config_recovery(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = root / "demo.conf"
        _ = config.write_text("value=7\n")
        for args in (("init", "-q"), ("add", "demo.conf"),
                     ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                      "commit", "-qm", "Valid configuration")):
            _ = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
        _ = config.write_text("value=invalid\n")
        log = root / "config-reads"
        code = (f"import sys; sys.path.insert(0, {str(RUNNER.parents[2])!r}); from scripts.lib import conf; "
                "print(conf.read('demo').origin('value', int).value)")
        environment = {**direct_test_fixture_environment(root), "CONF_DIR": str(root), "CONF_READ_LOG": str(log),
                       "CONF_INPUT_SCOPE": json.dumps([str(RUNNER.parents[2]), str(root)])}
        result = subprocess.run([sys.executable, "-I", "-c", code], cwd=root, env=environment,
                                check=True, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.stdout.strip(), "7")
        self.assertIn("@recovery", log.read_text().splitlines())

    def test_used_reads_refuse_config_recovery_from_git(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = root / "config"
        config.mkdir()
        live = config / "demo.conf"
        _ = live.write_text("value=7\n")
        for args in (("init", "-q"), ("add", "config/demo.conf"),
                     ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                      "commit", "-qm", "Valid configuration")):
            _ = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
        startup = root / "startup"
        startup.mkdir()
        log = root / "config-reads"
        read = "from scripts.lib import conf; print(conf.read('demo').origin('value', int).value)"
        pinned = root / "demo.conf"
        _ = pinned.write_text("value=7\n")
        read_pinned = ("from pathlib import Path; from scripts.lib import conf; "
                       f"print(conf.read(Path({str(pinned)!r})).origin('value', int).value)")
        import_checkout = f"import sys; sys.path.insert(0, {str(RUNNER.parents[2])!r}); "
        runner = f"""import subprocess, sys
from pathlib import Path
from scripts.test_times import module_run
with module_run.guard_live_config(Path({str(root / 'live-config')!r}), Path({str(startup)!r}), Path({str(root / 'violations')!r})):
    subprocess.run([sys.executable, '-c', sys.argv[1]], check=True)
"""
        environment = {**direct_test_fixture_environment(root), "CONF_DIR": str(config),
                       "CONF_READ_LOG": str(log), "CONF_INPUT_SCOPE": json.dumps([str(RUNNER.parents[2]), str(config)])}
        for case, value, command, marker in (("live", "7", read, "@input "), ("recovered", "invalid", read, "@recovery"),
                                             ("pinned", "7", read_pinned, "@unknown")):
            with self.subTest(case=case):
                _ = live.write_text(f"value={value}\n")
                if case == "recovered":
                    _ = subprocess.run(["git", "-C", str(root), "-c", "user.name=Fixture",
                                        "-c", "user.email=fixture@example.invalid", "commit", "-qam",
                                        "Invalid configuration"], check=True, capture_output=True)
                _ = log.write_text("")
                result = subprocess.run([str(RUNNER.parents[1] / "lib/py"), "-c", runner, import_checkout + command], cwd=root,
                                        env=environment, capture_output=True, text=True, check=False,
                                        timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "7")
                self.assertTrue(any(row.startswith(marker) for row in log.read_text().splitlines()))

    def test_shift_log_covers_the_module_and_keeps_setup_and_test_logs(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = """
import os
import unittest
from pathlib import Path
from scripts.lib import conf_reads

def record(phase):
    name = Path(os.environ.get("CONF_SHIFT_READ_LOG", "")).name
    print(phase, conf_reads.shift_reads_enabled(), name)

record("import")
unittest.addModuleCleanup(record, "module cleanup")

def setUpModule():
    record("module setup")

def tearDownModule():
    record("module teardown")

class Reads(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        record("class setup")
        cls.addClassCleanup(record, "class cleanup")

    def test_reads(self):
        record("test")

    @classmethod
    def tearDownClass(cls):
        record("class teardown")
"""
        fixture = run_fixture(root, "shift_lifecycle", source)
        self.assertEqual(fixture.timed.returncode, 0, fixture.timed.stderr)
        self.assertEqual(fixture.timed.stdout.splitlines(), [
            "import True shift-module",
            "module setup True shift-fixture-0",
            "class setup True shift-fixture-1",
            "test True shift-1",
            "class teardown True shift-module",
            "class cleanup True shift-module",
            "module teardown True shift-module",
            "module cleanup True shift-module",
        ])

    def test_child_guard_allows_private_cleanup_and_relative_open(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        protected, private, alias = (root / name for name in ("config", "private", "alias"))
        protected.mkdir()
        private.mkdir()
        alias.symlink_to(protected, target_is_directory=True)
        log = root / "violations"
        child = """
import os
import shutil

assert os.open in os.supports_dir_fd
assert shutil.rmtree.avoids_symlink_attacks
fd = os.open("../private", os.O_RDONLY)
os.close(os.open("fixture", os.O_WRONLY | os.O_CREAT, dir_fd=fd))
os.close(fd)
shutil.rmtree("../private")
try:
    shutil.rmtree("../alias")
except OSError:
    pass
else:
    raise AssertionError("rmtree accepted a symlink")
"""
        with module_run.guard_live_config(protected, root, log):
            result = subprocess.run([sys.executable, "-c", child], cwd=protected, capture_output=True, text=True,
                                    timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(private.exists())
        self.assertTrue(alias.is_symlink())
        self.assertFalse(log.exists())

    def test_child_guard_preserves_checkout_startup_and_next_hook(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        library = RUNNER.parents[1] / "lib"
        startup = root / "guard"
        startup.mkdir()
        following = root / "following"
        following.mkdir()
        _ = (following / "sitecustomize.py").write_text(
            "import os\nos.environ['CONFIG_TEST_NEXT_HOOK'] = 'loaded'\n", encoding="utf-8")
        child = """
import os
import runpy
import sys

runpy.run_path(sys.argv[1])
print(os.environ['CONFIG_TEST_NEXT_HOOK'])
"""
        environment = {"PYTHONPATH": os.pathsep.join((str(library / "python_startup"), str(following))),
                       "CLAUDE_PYTHON": sys.executable}
        with patch.dict(os.environ, environment), module_run.guard_live_config(
                root / "config", startup, root / "violations"):
            for program in (sys.executable, str(library / "py")):
                with self.subTest(program=program):
                    result = subprocess.run([program, "-c", child, str(library / "package_root.py")], cwd=root,
                                            capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, "loaded\n")
                    self.assertEqual(result.stderr, "")

    def test_runner_rejects_a_caught_write_in_a_python_child(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = root / "fixture-home"
        protected = home / ".claude" / "config"
        protected.mkdir(parents=True)
        config = protected / "console.conf"
        _ = config.write_text("original\n")
        child = """
from pathlib import Path
import sys
try:
    Path(sys.argv[1]).write_text("changed")
except AssertionError:
    print("refused")
"""
        children: list[subprocess.CompletedProcess[str]] = []

        def fixture_test() -> None:
            shim = Path(module_run.__file__).resolve().parents[1] / "lib" / "py"
            for program in (sys.executable, str(shim)):
                children.append(subprocess.run([program, "-c", child, str(config)], cwd=root,
                                               capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS))

        suite = unittest.TestSuite([unittest.FunctionTestCase(fixture_test)])
        with (patch.object(Path, "home", return_value=home),
              patch.dict(os.environ, {"CLAUDE_PYTHON": sys.executable}),
              patch.object(sys, "argv", ["module_run.py", str(root), "test_*.py"]),
              patch.object(unittest.defaultTestLoader, "loadTestsFromNames", return_value=suite),
              redirect_stderr(StringIO())):
            with self.assertRaisesRegex(AssertionError, "Test attempted to write live configuration"):
                module_run.run_module(module_run.NoConfigReadLog(), root, root / "violations")
        self.assertEqual([(child.returncode, child.stdout, child.stderr) for child in children],
                         [(0, "refused\n", ""), (0, "refused\n", "")])
        self.assertEqual(config.read_text(), "original\n")

    def test_child_guard_rejects_stale_bytecode_after_a_same_size_edit(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        hook = root / "sitecustomize.py"
        original, changed = root / "first", root / "other"
        child = """
import sys
try:
    open(sys.argv[1], "w").close()
except AssertionError as error:
    print(error)
"""
        source = bytecode_hash = b""
        children: list[subprocess.CompletedProcess[str]] = []
        with self.assertRaisesRegex(AssertionError, "write live configuration"):
            with module_run.guard_live_config(original, root, root / "violations"):
                source = hook.read_bytes()
                bytecode_hash = Path(cache_from_source(str(hook))).read_bytes()[8:16]
                for target in (original, changed):
                    if target == changed:
                        stamp = hook.stat().st_mtime_ns
                        _ = hook.write_bytes(source.replace(os.fsencode(original), os.fsencode(changed)))
                        os.utime(hook, ns=(stamp, stamp))
                    result = subprocess.run([sys.executable, "-B", "-c", child, str(target)], cwd=root,
                                            capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                    children.append(result)
        self.assertEqual(bytecode_hash, source_hash(source))
        for target, result in zip((original, changed), children, strict=True):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"write live configuration at {target}", result.stdout)

    def test_child_guard_expires_when_the_runner_removes_the_hook(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        protected = root / "config"
        protected.mkdir()
        config = protected / "console.conf"
        _ = config.write_text("original\n")
        child = """
from pathlib import Path
import sys

hook, config = map(Path, sys.argv[1:])
try:
    config.write_text("blocked")
except AssertionError:
    print("refused")
hook.unlink()
config.write_text("expired")
"""
        log = root / "violations"
        with self.assertRaisesRegex(AssertionError, "Test attempted to write live configuration"):
            with module_run.guard_live_config(protected, root, log):
                result = subprocess.run([sys.executable, "-c", child, str(root / "sitecustomize.py"), str(config)],
                                        cwd=root, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "refused\n")
        self.assertEqual(config.read_text(), "expired")
        self.assertFalse((root / "sitecustomize.py").exists())

    def capture_guard(self, root: Path) -> Callable[[str, tuple[object, ...]], None]:
        # Keep the two guards separate. Python cannot remove an audit hook.
        hooks: list[Callable[[str, tuple[object, ...]], None]] = []
        with patch.object(sys, "addaudithook", hooks.append):
            module_run.install_live_config_guard(str(root / "protected"), str(root / "violations"), str(RUNNER))
        return hooks[0]

    def guard_pairs(self, root: Path) -> tuple[tuple[Callable[[str, tuple[object, ...]], None], ...], ...]:
        """Give both guards of a test process in each order. Both protect root/protected."""
        live = self.capture_guard(root)
        message = cast(Callable[[str, tuple[object, ...]], None], getattr(message_guard, "_audit"))
        _ = self.enterContext(patch.object(message_guard, "_live", (f"{root / 'protected'}/",)))
        _ = self.enterContext(patch.object(message_guard, "_record"))
        return (live, message), (message, live)

    def test_guard_refuses_a_read_through_the_live_path_only(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        checkout = root / "checkout-config"
        checkout.mkdir()
        # A test machine links the live folder to the checkout.
        (root / "protected").symlink_to(checkout, target_is_directory=True)
        guard = self.capture_guard(root)
        live = root / "protected/console.conf"
        guard("open", (str(checkout / "console.conf"), "r", os.O_RDONLY))
        guard("open", (str(root / "protected-other"), "r", os.O_RDONLY))
        self.assertFalse((root / "violations").exists())
        for path in (str(live), os.fsencode(live), str(root / "other/../protected/console.conf"), f"/{live}"):
            with self.subTest(path=path), self.assertRaisesRegex(AssertionError, f"read live configuration at {live}"):
                guard("open", (path, "r", os.O_RDONLY))
        self.assertRegex((root / "violations").read_text(), f"^read live configuration at {live}; set CONF_DIR to [^\n]+\n$")

    def test_a_run_by_hand_reads_the_settings_of_the_checkout(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        folder = root / "fixture"
        folder.mkdir()
        _ = (folder / "test_fixture.py").write_text(textwrap.dedent("""
            import atexit
            import os
            import unittest
            from scripts.lib import conf

            class Fixture(unittest.TestCase):
                def test_settings(self):
                    atexit.register(lambda: print("after the run:", os.environ.get("CONF_DIR")))
                    self.assertGreater(conf.read("test_times").whole("direct_test.time_limit_seconds"), 0)
                    print("settings:", conf.directory())
            """), encoding="utf-8")
        environment = direct_test_fixture_environment(root)
        environment["PYTHONPATH"] = str(folder)
        # Without the marks of this test process, the hook of the launcher names the live session root from its own settings.
        for name in ("CONF_DIR", "DEVTOOLS_TEST_MESSAGE_GUARD", "DEVTOOLS_TEST_LIVE_SESSIONS"):
            _ = environment.pop(name, None)
        installed = root / "home/.claude"
        copy_startup(installed)
        _ = (root / "config").rename(installed / "config")
        checkout = RUNNER.parents[2]
        config = str(checkout / "config")
        for launcher, selected in (
            (checkout, {}), (checkout, {"CONF_DIR": ""}), (installed, {}), (installed, {"CONF_DIR": config}),
        ):
            with self.subTest(launcher=launcher, selected=selected):
                result = subprocess.run(
                    [str(launcher / "scripts/lib/py"), str(RUNNER), str(folder), "test_fixture.py"], cwd=root,
                    env={**environment, "HOME": str(root / "home"), **selected}, capture_output=True, text=True,
                    check=False, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"settings: {config}\n", result.stdout)
                # The removal of the runner's folders fails on the live build root while CONF_DIR is set.
                self.assertIn(f"after the run: {selected.get('CONF_DIR') or None}\n", result.stdout)

    def test_runner_rejects_a_caught_read_in_a_python_child(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = root / "fixture-home"
        config = home / ".claude/config/console.conf"
        config.parent.mkdir(parents=True)
        _ = config.write_text("original\n")
        child = """
from pathlib import Path
import sys
try:
    print(Path(sys.argv[1]).read_text())
except AssertionError:
    print("refused")
"""
        children: list[subprocess.CompletedProcess[str]] = []

        def fixture_test() -> None:
            children.append(subprocess.run([sys.executable, "-c", child, str(config)], cwd=root,
                                           capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS))

        suite = unittest.TestSuite([unittest.FunctionTestCase(fixture_test)])
        with (patch.object(Path, "home", return_value=home),
              patch.object(sys, "argv", ["module_run.py", str(root), "test_*.py"]),
              patch.object(unittest.defaultTestLoader, "loadTestsFromNames", return_value=suite),
              redirect_stderr(StringIO())):
            with self.assertRaisesRegex(AssertionError, "Test attempted to read live configuration"):
                module_run.run_module(module_run.NoConfigReadLog(), root, root / "violations")
        self.assertEqual([(result.returncode, result.stdout, result.stderr) for result in children], [(0, "refused\n", "")])

    def test_two_guards_ask_the_kernel_once_for_one_write(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / "private").mkdir()
        target = root / "private" / "file"
        target.touch()
        handle = os.open(target.parent, os.O_RDONLY)
        self.addCleanup(os.close, handle)
        asked: list[str] = []
        kernel_open = cast(Callable[[str, int, int], int], getattr(message_guard, "_open"))

        def counted_open(path: str, flags: int, mode: int = 0o777) -> int:
            asked.append(path)
            return kernel_open(path, flags, mode)

        with patch.object(os, "open", counted_open), patch.object(message_guard, "_open", counted_open):
            pairs = self.guard_pairs(root)
            for pair in pairs:
                for event, arguments, paths in (
                    ("open", (str(target), "w", os.O_WRONLY), [str(target)]),
                    ("os.truncate", (handle, 0), []),
                    ("os.mkdir", ("new", 0o700, handle), []),
                    ("os.remove", (str(target), -1), [str(target.parent)]),
                    ("os.rename", (str(target), str(root / "new"), -1, -1), [str(target.parent), str(root)]),
                ):
                    with self.subTest(event=event, first=pair[0]):
                        asked.clear()
                        for guard in pair:
                            guard(event, arguments)
                        self.assertEqual(asked, paths)

    def test_guard_answers_end_with_their_write(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in ("private", "protected"):
            (root / name).mkdir()
            (root / name / "file").touch()
        link = root / "link"
        rename = cast(Callable[[bytes, bytes], int], ctypes.CDLL(None).rename)

        def point_to(name: str) -> None:
            # Another process can move a link, and this process then gets no audit event for that write.
            self.assertEqual(rename(os.fsencode(root / f"next-{name}"), os.fsencode(link)), 0)

        def writes() -> tuple[tuple[str, tuple[object, ...]], ...]:
            return (("open", (str(link / "file"), "w", os.O_WRONLY)), ("os.remove", (str(link / "file"), -1)))

        for first, second in self.guard_pairs(root):
            for index in range(2):
                with self.subTest(first=first, write=index):
                    for name in ("private", "protected"):
                        (root / f"next-{name}").symlink_to(root / name)
                    point_to("private")
                    # No second guard takes the answers of the first write.
                    event, arguments = writes()[index]
                    first(event, arguments)
                    point_to("protected")
                    event, changed = writes()[index]
                    for guard in (second, first):
                        with self.assertRaisesRegex(AssertionError, "write"):
                            guard(event, changed)
                    with self.assertRaisesRegex(AssertionError, "write"):
                        first(event, arguments)
                    # A refused write ends its answers, so the other guard resolves the path again.
                    (root / "next-private").symlink_to(root / "private")
                    event, refused = writes()[index]
                    with self.assertRaisesRegex(AssertionError, "write"):
                        first(event, refused)
                    point_to("private")
                    second(event, refused)

    def test_second_guard_resolves_a_path_that_depends_on_the_folder(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        private, protected = root / "private", root / "protected"
        private.mkdir()
        protected.mkdir()
        resolved = cast(Callable[[str, dict[str, str]], str], getattr(message_guard, "_resolved"))
        answers: dict[str, str] = {}
        self.assertEqual(resolved(".", answers), os.getcwd())
        self.assertEqual(answers, {})
        self.addCleanup(os.chdir, Path.cwd())
        handle = os.open(private, os.O_RDONLY)
        self.addCleanup(os.close, handle)

        def select(folder: Path) -> None:
            os.chdir(folder)
            descriptor = os.open(folder, os.O_RDONLY)
            try:
                _ = os.dup2(descriptor, handle)
            finally:
                os.close(descriptor)

        for first, second in self.guard_pairs(root):
            for event, arguments in (
                ("os.mkdir", ("new", 0o700, -1)),
                ("os.mkdir", (b"new", 0o700, -1)),
                ("os.mkdir", ("new", 0o700, handle)),
                ("os.rename", ("old", "new", handle, handle)),
                ("os.truncate", ("new", 0)),
            ):
                with self.subTest(first=first, event=event, arguments=arguments):
                    select(private)
                    first(event, arguments)
                    select(protected)
                    with self.assertRaisesRegex(AssertionError, "write"):
                        second(event, arguments)

    def test_guard_checks_each_route_to_the_protected_folder(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        protected = root / "protected"
        protected.mkdir()
        target = protected / "file"
        target.touch()
        parent = root / "parent"
        parent.symlink_to(protected)
        link = root / "link"
        link.symlink_to(target)
        dangling = root / "dangling"
        dangling.symlink_to(protected / "missing")
        fd = os.open(protected, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        guard = self.capture_guard(root)
        for path in (target, parent / "new", link, dangling):
            with self.subTest(path=path), self.assertRaisesRegex(AssertionError, "write live configuration"):
                guard("open", (str(path), "w", os.O_WRONLY | os.O_CREAT))
        with self.assertRaisesRegex(AssertionError, "write live configuration"):
            guard("os.rename", (str(root / "source"), str(target), -1, -1))
        with self.assertRaisesRegex(AssertionError, "write live configuration"):
            guard("os.mkdir", ("relative", 0o700, fd))
        with self.assertRaisesRegex(AssertionError, "write live configuration"):
            guard("os.truncate", (fd, 0))
        self.assertNotEqual(protected.stat().st_dev, os.stat(os.devnull).st_dev)
        guard("open", (os.devnull, "w", os.O_WRONLY))
        self.assertEqual((root / "violations").read_text(), f"write live configuration at {target}\n")

    @unittest.skipUnless(sys.platform == "linux", "Linux has O_PATH")
    def test_kernel_and_realpath_guards_agree(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / "protected").mkdir()
        (root / "private").mkdir()
        kernel = self.capture_guard(root)
        with patch.object(os, "O_PATH", 0):
            fallback = self.capture_guard(root)
        for folder in (root / "protected", root / "private"):
            target = folder / "file"
            target.touch()
            parent_link = root / (folder.name + "-folder")
            parent_link.symlink_to(folder)
            final_link = root / (folder.name + "-file")
            final_link.symlink_to(target)
            fd = os.open(folder, os.O_RDONLY)
            self.addCleanup(os.close, fd)
            for guard in (kernel, fallback):
                for event, args in (
                    ("os.remove", (str(parent_link / "file"), -1)),
                    ("open", (str(final_link), "w", os.O_WRONLY)),
                    ("open", (str(folder / "missing"), "w", os.O_WRONLY | os.O_CREAT)),
                    ("os.mkdir", (str(folder / "missing" / "child"), 0o700, -1)),
                    ("os.remove", ("file", fd)),
                ):
                    with self.subTest(folder=folder, kernel=guard is kernel, event=event, args=args):
                        if folder.name == "protected":
                            with self.assertRaisesRegex(AssertionError, "write live configuration"):
                                guard(event, args)
                        else:
                            guard(event, args)

    @unittest.skipUnless(sys.platform == "linux", "Linux has /proc/self/fd")
    def test_message_guard_tracks_the_current_descriptor_target(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        folder = root / "folder"
        folder.mkdir()
        target = folder / "file"
        target.touch()
        link = root / "link"
        link.symlink_to(target)
        kernel_path = cast(Callable[[str], str], getattr(message_guard, "_kernel_path"))

        def compare(path: str) -> None:
            self.assertEqual(kernel_path(path), os.path.realpath(path))

        compare(os.path.relpath(target))
        compare(str(link))
        with link.open() as stream:
            handle = stream.fileno()
            path = f"/proc/self/fd/{handle}"
            compare(path)
            moved = folder.rename(root / "moved")
            compare(path)
            (moved / "file").unlink()
            compare(path)
            with (root / "replacement").open("w") as replacement:
                _ = os.dup2(replacement.fileno(), handle)
                compare(path)
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        compare(f"/proc/self/fd/{reader}")

    @unittest.skipUnless(sys.platform == "linux", "Linux has O_PATH")
    def test_guard_refuses_write_when_open_fails_with_emfile(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        protected = root / "protected"
        protected.mkdir()
        target = protected / "file"
        target.touch()
        with patch.object(os, "open", side_effect=OSError(errno.EMFILE, "Too many open files")) as failed:
            guard = self.capture_guard(root)
        with self.assertRaisesRegex(AssertionError, "write live configuration"):
            guard("open", (str(target), "w", os.O_WRONLY))
        failed.assert_called_with(str(target), os.O_PATH | os.O_CLOEXEC)

    def test_guarded_write_adds_no_repository_or_used_read(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        target = root / "output"
        target.touch()
        source = root / "input"
        source.touch()
        log = root / "reads"
        code = f"""import sys
from pathlib import Path
sys.path.insert(0, {str(RUNNER.parents[2])!r})
from scripts.test_times import module_run
root = Path.cwd()
contents = set()
module_run.install_live_config_guard(str(root / "protected"), str(root / "violations"), module_run.__file__)
sys.addaudithook(module_run.RepositoryReadAudit(root, set(), contents))
module_run.install_used_read_log((str(root),), str(root / "reads"))
(root / "output").write_text("allowed")
(root / "input").read_bytes()
print(sorted(contents))
"""
        result = subprocess.run([sys.executable, "-I", "-c", code], cwd=root, capture_output=True, text=True,
                                timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "['input']")
        self.assertEqual(log.read_text().splitlines(), [f"f\t{source}"])
        self.assertEqual(target.read_text(), "allowed")

    def test_guard_allows_mkdir_on_a_private_symlink(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        protected = root / "config"
        protected.mkdir()
        alias = root / "alias"
        alias.symlink_to(protected, target_is_directory=True)
        log = root / "violations"
        with module_run.guard_live_config(protected, root, log):
            alias.mkdir(exist_ok=True)
        self.assertTrue(alias.is_symlink())
        self.assertFalse(log.exists())

    def test_guard_preserves_file_exists_for_a_private_link_target(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        protected = root / "config"
        protected.mkdir()
        alias = root / "alias"
        alias.symlink_to(protected, target_is_directory=True)
        source = root / "source"
        source.touch()
        log = root / "violations"
        with module_run.guard_live_config(protected, root, log):
            with self.assertRaises(FileExistsError):
                os.symlink(source, alias)
            with self.assertRaises(FileExistsError):
                os.link(source, alias)
        self.assertEqual(alias.readlink(), protected)
        self.assertFalse(log.exists())

    def test_guard_resolves_symlinks_before_parent_traversal(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        protected = root / "config"
        protected.mkdir()
        private = root / "private"
        nested = private / "nested"
        nested.mkdir(parents=True)
        (private / protected.name).mkdir()
        alias = root / "alias"
        alias.symlink_to(nested, target_is_directory=True)
        through_alias = alias / ".." / protected.name
        log = root / "violations"
        with module_run.guard_live_config(protected, root, log):
            _ = (through_alias / "file").write_text("private")
            (through_alias / "directory").mkdir()
        self.assertEqual((private / protected.name / "file").read_text(), "private")
        self.assertTrue((private / protected.name / "directory").is_dir())
        self.assertFalse(log.exists())

    def test_guard_preserves_nofollow_error_for_a_private_symlink(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        protected = root / "config"
        protected.mkdir()
        config = protected / "console.conf"
        config.touch()
        alias = root / "alias"
        alias.symlink_to(config)
        log = root / "violations"
        with module_run.guard_live_config(protected, root, log):
            with self.assertRaises(OSError) as error:
                os.close(os.open(alias, os.O_WRONLY | os.O_NOFOLLOW))
            self.assertEqual(error.exception.errno, errno.ELOOP)
        self.assertFalse(log.exists())

    def test_guard_preserves_exclusive_create_error_for_a_private_symlink(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        protected = root / "config"
        protected.mkdir()
        config = protected / "console.conf"
        config.touch()
        alias = root / "alias"
        alias.symlink_to(config)
        log = root / "violations"
        with module_run.guard_live_config(protected, root, log):
            with self.assertRaises(FileExistsError):
                os.close(os.open(alias, os.O_WRONLY | os.O_CREAT | os.O_EXCL))
        self.assertFalse(log.exists())

    def test_guard_allows_rename_and_removal_of_a_private_link_to_live_config(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        protected = root / "config"
        protected.mkdir()
        config = protected / "console.conf"
        _ = config.write_text("original\n")
        private = root / "private"
        private.mkdir()
        alias = private / "console.conf"
        alias.symlink_to(config)
        log = root / "violations"
        with module_run.guard_live_config(protected, root, log):
            renamed = private / "renamed"
            _ = alias.rename(renamed)
            self.assertTrue(renamed.is_symlink())
            renamed.unlink()
            renamed.symlink_to(config)
            _ = alias.write_text("private")
            _ = alias.replace(renamed)
            self.assertEqual(renamed.read_text(), "private")
            renamed.unlink()
            private.rmdir()
        self.assertFalse(os.path.lexists(alias))
        self.assertFalse((root / "sitecustomize.py").exists())
        self.assertFalse(log.exists())
        directory_alias = root / "alias"
        directory_alias.symlink_to(protected, target_is_directory=True)
        empty = protected / "empty"
        empty.mkdir()
        with self.assertRaisesRegex(AssertionError, "Test attempted to write live configuration"):
            with module_run.guard_live_config(protected, root, log):
                with self.assertRaises(AssertionError):
                    _ = (directory_alias / config.name).rename(root / "moved")
                with self.assertRaises(AssertionError):
                    _ = directory_alias.rename(protected / "moved")
                with self.assertRaises(AssertionError):
                    (directory_alias / config.name).unlink()
                with self.assertRaises(AssertionError):
                    (directory_alias / empty.name).rmdir()
                with self.assertRaises(AssertionError):
                    (directory_alias / "new-directory").mkdir()
                with self.assertRaises(AssertionError):
                    (directory_alias / "new-link").symlink_to(config)
        self.assertEqual(config.read_text(), "original\n")
        self.assertTrue(empty.is_dir())

    def test_runner_refuses_live_config_writes_even_if_the_test_catches_them(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = root / "fixture-home"
        protected = home / ".claude" / "config"
        protected.mkdir(parents=True)
        console = protected / "console.conf"
        _ = console.write_text("page.list.owner=original\n")
        private = root / "private.conf"
        alias = root / "alias"
        alias.symlink_to(protected, target_is_directory=True)

        def fixture_test() -> None:
            _ = private.write_text("page.list.owner=fixture\n")
            with self.assertRaises(AssertionError):
                _ = private.replace(console)

        def discover(_names: list[str]) -> unittest.TestSuite:
            with self.assertRaises(AssertionError):
                _ = (alias / "console.conf").write_text("page.list.owner=fixture\n")
            return unittest.TestSuite([unittest.FunctionTestCase(fixture_test)])

        with (patch.object(Path, "home", return_value=home),
              patch.object(sys, "argv", ["module_run.py", str(root), "test_*.py"]),
              patch.object(unittest.defaultTestLoader, "loadTestsFromNames", side_effect=discover),
              redirect_stderr(StringIO())):
            with self.assertRaisesRegex(AssertionError, "Test attempted to write live configuration"):
                module_run.run_module(module_run.NoConfigReadLog(), root, root / "violations")

        self.assertEqual(console.read_text(), "page.list.owner=original\n")
        self.assertEqual(private.read_text(), "page.list.owner=fixture\n")


FOLDER_PATHS = """import os, unittest
from pathlib import Path

class Folders(unittest.TestCase):
    def test_paths(self):
        for setting in ("CONF_READ_LOG", "SCRATCH_ROOT", "ASTRA_REVIEW_DIR"):
            print(setting + "=" + str(Path(os.environ[setting]).parent.parent))
        print("TMPDIR=" + str(Path(os.environ["TMPDIR"]).parent))
"""
# The timed runner starts as a direct run, also inside a gate module or a direct test scope.
STANDALONE_RUNNER = STANDALONE_TEST_STARTUP + """import runpy
runpy.run_path(sys.argv.pop(1), run_name="__main__")
"""


class ModuleRunnerFolderTests(unittest.TestCase):
    def test_gate_root_hold_excludes_module_creation_and_cleanup(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        gate = root / "gate"
        parent = gate / "suite"
        parent.mkdir(parents=True)
        folder = parent / "case"
        stage = parent / ".removing-1-0123456789abcdef"
        environment = direct_test_fixture_environment(root)
        home = root / "home"
        home.mkdir()
        environment["HOME"] = str(home)
        owner = module_run.GateModuleLease(parent)
        hold = build_folders.hold_publication_names

        with (patch.dict(os.environ, environment, clear=True),
              conf_fixture.host_account_home(home),
              patch.object(build_folders, "gate_module_mount", return_value=gate),
              patch.object(build_folders, "removal_stage_path", return_value=stage),
              build_folders.independent_publications()):
            with build_folders.host_publications(), hold((build_folders.PublicationName(gate, folder),)):
                with (build_folders.independent_publications(),
                      self.assertRaises(build_folders.PublicationNameHeld), module_run.runner_folder(owner, folder.name)):
                    self.fail("the module created its folder under a competing hold")
            self.assertFalse(folder.exists())
            with module_run.runner_folder(owner, folder.name):
                for name in (folder, stage):
                    with (build_folders.host_publications(), self.assertRaises(build_folders.PublicationNameHeld),
                          hold((build_folders.PublicationName(gate, name),))):
                        self.fail(f"{name} was free during module use")
            self.assertFalse(folder.exists())

    def test_gate_runner_holds_the_folder_and_stage_during_setup_and_cleanup(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        parent = root / "build" / "module"
        parent.mkdir(parents=True)
        folder = parent / "case"
        stage = parent / ".removing-1-0123456789abcdef"
        environment = direct_test_fixture_environment(root)
        home = root / "home"
        home.mkdir()
        environment.update(HOME=str(home), GATE_MODULE_TEMP_DIR=str(root), CONF_READ_LOG=str(folder / "reads"))
        remove = build_folders.remove_build_folder
        mkdir = os.mkdir
        observed: list[str] = []

        def require_holds(event: str) -> None:
            names = build_folders.path_change_names((folder, stage))
            self.assertEqual(len(names), 2)
            for name in names:
                with self.assertRaises(build_folders.PublicationNameHeld), build_folders.hold_publication_names(
                        (name,), borrow=False):
                    self.fail(f"{name.path} was available")
            observed.append(event)

        def checked_mkdir(path: str | Path, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
            if path == folder.name and dir_fd is not None:
                require_holds("mkdir")
            mkdir(path, mode, dir_fd=dir_fd)

        def checked_remove(path: Path, **kwargs: object) -> bool:
            self.assertEqual(kwargs["reserved_stage"], stage)
            require_holds("cleanup")
            parent_proof = cast(build_folders.AuthorizedRemovalParent, kwargs["parent"])
            expected = cast(os.stat_result, kwargs["expected"])
            return remove(path, parent=parent_proof, expected=expected, repair_access=True, reserved_stage=stage)

        # The gate fixture uses the host record. A private account home keeps the live gate roots out (List 2628).
        with (patch.dict(os.environ, environment, clear=True), conf_fixture.host_account_home(home),
              patch.object(os, "mkdir", checked_mkdir),
              patch.object(build_folders, "removal_stage_path", return_value=stage),
              patch.object(build_folders, "remove_build_folder", side_effect=checked_remove) as cleanup):
            with module_run.runner_folder(module_run.GateModuleLease(parent), folder.name) as allocated:
                self.assertEqual(allocated, folder)
                self.assertTrue(allocated.is_dir())
                unrelated = build_folders.path_change_names((parent / "other-case",))
                with build_folders.hold_publication_names(unrelated):
                    self.assertTrue(unrelated)
            cleanup.assert_called_once()
        self.assertEqual(observed, ["mkdir", "cleanup"])
        self.assertFalse(folder.exists())

    def test_runner_recovers_an_ended_owners_folder_and_keeps_a_held_folder(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        checkout = root / "worktrees/claude/verify/work"
        output = root / "build/claude/verify/work"
        copy_test_runner(checkout)
        parent = output / "test-runs"
        parent.mkdir(parents=True)
        (checkout / "target").symlink_to(output, target_is_directory=True)
        source = checkout / "test_folders.py"
        _ = source.write_text(FOLDER_PATHS)
        shim = str(checkout / "scripts/lib/py")
        processes = OwnedTestProcesses()
        self.addCleanup(processes.finish)
        environment = processes.environment(direct_test_fixture_environment(root))
        owner_source = """import sys
from pathlib import Path
from scripts.lib import build_folders

parent = build_folders.ExplicitBuildParent(Path(sys.argv[1]))
folder = build_folders.create_build_folder(build_folders.UniqueBuildFolder(sys.argv[2], parent))
print(folder, flush=True)
sys.stdin.read(1)
"""
        owner = [shim, "-B", "-c", owner_source, str(parent)]
        ended = subprocess.run([*owner, "config-reads-"], cwd=checkout, env=environment,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=30)
        leftover = Path(ended.stdout.strip())
        self.assertEqual(leftover.parent, parent)
        self.assertTrue(leftover.is_dir())
        live = subprocess.Popen([*owner, "test-run-roots-"], cwd=checkout, env=environment,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        processes.track(live)
        assert live.stdout is not None
        self.assertTrue(select.select([live.stdout], [], [], 30)[0], "The live owner did not report its folder")
        held = Path(cast(str, live.stdout.readline()).strip())
        self.assertEqual(held.parent, parent)
        self.assertTrue(held.is_dir())

        result = subprocess.run(
            [shim, "-B", str(checkout / "scripts/test_times/module_run.py"), str(checkout), source.name],
            cwd=checkout, env=environment, capture_output=True, text=True, check=False, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(leftover.exists(), f"The ended owner left {leftover}")
        self.assertFalse(leftover.with_name(leftover.name + ".lease.json").exists())
        self.assertFalse(leftover.with_name(leftover.name + ".lock").exists())
        self.assertTrue(held.is_dir())
        self.assertIsNone(live.poll())
        stdout, stderr = live.communicate(timeout=30)
        self.assertEqual(live.returncode, 0, stdout + stderr)

    def test_concurrent_runners_do_not_wait_for_held_folder_names(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        checkout = root / "worktrees/claude/verify/work"
        output = root / "build/claude/verify/work"
        copy_test_runner(checkout)
        output.mkdir(parents=True)
        (checkout / "target").symlink_to(output, target_is_directory=True)
        ready = root / "ready"
        source = checkout / "test_folders.py"
        _ = source.write_text("""import os, sys, unittest
from pathlib import Path

class Folders(unittest.TestCase):
    def test_paths(self):
        paths = [str(Path(os.environ[key]).parent)
                 for key in ("CONF_READ_LOG", "SCRATCH_ROOT")]
        if "FIXTURE_READY" in os.environ:
            ready = Path(os.environ["FIXTURE_READY"])
            ready.with_suffix(".tmp").write_text("\\n".join(paths))
            ready.with_suffix(".tmp").rename(ready)
            sys.stdin.read(1)
        else:
            print("\\n".join(paths))
""")
        entry = checkout / "run_fixture.py"
        _ = entry.write_text("""import runpy, sys, time
from types import SimpleNamespace
from unittest.mock import patch
from scripts.lib import build_folder_lock, build_folders

create_folder = build_folders.create_build_folder
new_suffix = build_folders._new_suffix
first_suffixes = iter(("a", "b"))

def fixture_suffix(length, settings):
    initial = next(first_suffixes, "")
    return initial * length if initial else new_suffix(length, settings)

def refuse_wait(seconds):
    raise AssertionError("A runner waited for a held folder name")

def create_without_wait(*args, **kwargs):
    clock = SimpleNamespace(monotonic=time.monotonic, sleep=refuse_wait)
    with patch.object(build_folder_lock, "time", clock):
        return create_folder(*args, **kwargs)

build_folders._new_suffix = fixture_suffix
build_folders.create_build_folder = create_without_wait
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
""")
        processes = OwnedTestProcesses()
        self.addCleanup(processes.finish)
        environment = processes.environment(direct_test_fixture_environment(root))
        command = [str(checkout / "scripts/lib/py"), "-B", str(entry),
                   str(checkout / "scripts/test_times/module_run.py"), str(checkout), source.name]
        first = subprocess.Popen(command, cwd=checkout, env={**environment, "FIXTURE_READY": str(ready)},
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        processes.track(first)
        wait_until(lambda: ready.exists() or first.poll() is not None, root, timeout=30, processes=(first,))
        if not ready.exists():
            stdout, stderr = first.communicate(timeout=30)
            self.fail(stdout + stderr)
        held = tuple(Path(path) for path in ready.read_text().splitlines())
        second = subprocess.run(command, cwd=checkout, env=environment, capture_output=True, text=True,
                                check=False, timeout=30)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        allocated = tuple(Path(path) for path in second.stdout.splitlines())
        self.assertEqual(len(allocated), 2)
        self.assertTrue(all(path.parent == output / "test-runs" for path in (*held, *allocated)))
        self.assertTrue(set(held).isdisjoint(allocated))
        self.assertTrue(all(path.is_dir() for path in held))
        stdout, stderr = first.communicate(timeout=30)
        self.assertEqual(first.returncode, 0, stdout + stderr)
        self.assertEqual(list((output / "test-runs").iterdir()), [])

    def test_gate_runner_uses_one_directory_after_a_symlink_and_parent_step(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            actual = root / "actual"
            (actual / "nested").mkdir(parents=True)
            alias = root / "alias"
            alias.symlink_to(actual / "nested", target_is_directory=True)
            owner = module_run.GateModuleLease(alias / "..")

            with module_run.runner_folder(owner, "module") as folder:
                self.assertEqual(folder, actual / "module")
                self.assertTrue(folder.is_dir())
                self.assertFalse((root / "module").exists())

            self.assertFalse(folder.exists())

    def test_runner_folders_use_the_checkout_output(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        checkout = root / "worktrees/claude/verify/work"
        output = root / "build/claude/verify/work"
        copy_test_runner(checkout)
        output.mkdir(parents=True)
        (checkout / "target").symlink_to(output, target_is_directory=True)
        source = checkout / "test_folders.py"
        _ = source.write_text(FOLDER_PATHS)
        environment = without_user_test_manager(root, direct_test_fixture_environment(root))
        result = subprocess.run(
            [str(checkout / "scripts/lib/py"), "-B", "-c", STANDALONE_RUNNER,
             str(checkout / "scripts/test_times/module_run.py"), str(checkout), source.name],
            cwd=checkout, env=environment, capture_output=True, text=True, check=False,
            timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for setting in ("CONF_READ_LOG", "SCRATCH_ROOT", "ASTRA_REVIEW_DIR", "TMPDIR"):
            self.assertIn(f"{setting}={output / 'test-runs'}", result.stdout.splitlines())
        self.assertEqual(list((output / "test-runs").iterdir()), [])

    def test_runner_folders_follow_start_dir_into_another_checkout(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        runner_checkout = root / "runner"
        copy_test_runner(runner_checkout)
        checkout = root / "worktrees/claude/verify/tested"
        start_dir = checkout / "tests"
        start_dir.mkdir(parents=True)
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, timeout=30)
        output = root / "build/claude/verify/tested"
        output.mkdir(parents=True)
        (checkout / "target").symlink_to(output, target_is_directory=True)
        source = start_dir / "test_folders.py"
        _ = source.write_text(FOLDER_PATHS)
        environment = without_user_test_manager(root, {**direct_test_fixture_environment(root),
                                                       "PYTHONPATH": str(start_dir)})
        result = subprocess.run(
            [str(runner_checkout / "scripts/lib/py"), "-B", "-c", STANDALONE_RUNNER,
             str(runner_checkout / "scripts/test_times/module_run.py"), str(start_dir), source.name],
            cwd=root, env=environment, capture_output=True, text=True, check=False, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for setting in ("CONF_READ_LOG", "SCRATCH_ROOT", "ASTRA_REVIEW_DIR", "TMPDIR"):
            self.assertIn(f"{setting}={output / 'test-runs'}", result.stdout.splitlines())
        self.assertEqual(list((output / "test-runs").iterdir()), [])


class ModuleRunnerTests(unittest.TestCase):
    def test_child_private_config_log_marks_module_inputs_unknown(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = root / "module-reads"
        private = root / "child-reads"
        scope = conf_reads.ConfigInputScope(root, root)
        command = ("import os; from pathlib import Path; "
                   "Path(os.environ['CONF_READ_LOG']).write_text(os.environ.get('CONF_INPUT_SCOPE', 'private'))")
        with conf_reads.record_reads(log, scope), module_run.preserve_child_shift_log(conf_reads.shift_child_environment):
            for environment in ({"CONF_READ_LOG": str(private)}, {b"CONF_READ_LOG": os.fsencode(private)}):
                _ = log.write_text("")
                _ = subprocess.run([sys.executable, "-I", "-c", command], env=cast(dict[str, str], environment), check=True,
                                   timeout=TEST_HANG_GUARD_SECS)
                self.assertTrue(private.is_file())
                self.assertEqual(private.read_text(), "private")
                private.unlink()
                self.assertEqual(set(log.read_text().splitlines()), {"@unknown"})

    def test_daily_read_recording_keeps_the_repository_fixture_cache(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "config-reads").mkdir()
        repository = root / "config" / "accounts.conf"
        repository.parent.mkdir()
        _ = repository.write_text("# whole: 0..\ncount=42\n")
        owner = module_run.GateModuleLease(root)

        def use_config(log: Path, _run_root: Path, _violation_log: Path) -> None:
            for _ in range(2):
                self.assertEqual(conf.read_or_repository("accounts").whole("count"), 43)
            self.assertEqual(set(log.read_text().splitlines()), {"accounts"})

        with (patch.dict(os.environ, {"CONF_DIR": str(root / "live"), "USED_READS_LOG": str(root / "used-reads")}),
              patch.object(conf, "repository_root", return_value=root),
              patch.object(conf, "read_bytes", wraps=conf.read_bytes) as raw_read,
              patch.object(conf_fixture, "config_lines", wraps=conf_fixture.config_lines) as parse,
              patch.object(module_run, "run_module", side_effect=use_config)):
            module_run.main(owner, root)
            raw_read.assert_not_called()
            parse.assert_called_once()

    outcomes: ClassVar[FixtureRun]
    empty: ClassVar[FixtureRun]
    success: ClassVar[FixtureRun]
    discovery_result: ClassVar[subprocess.CompletedProcess[str]]
    discovery_output: ClassVar[Path]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        _ = (root / "fixture_root.py").write_text("VALUE = 42\n", encoding="utf-8")
        cls.outcomes = run_fixture(root, "outcomes", OUTCOMES)
        cls.empty = run_fixture(root, "empty", "# This module has no tests.\n")
        cls.success = run_fixture(root, "success", SUCCESS)
        folder = root / "discovery_boundaries"
        folder.mkdir()
        _ = (folder / "test_boundaries.py").write_text(DISCOVERY_BOUNDARIES, encoding="utf-8")
        cls.discovery_output = root / "discovery.json"
        env = {**direct_test_fixture_environment(root), "TEST_TIMES_OUT": str(cls.discovery_output),
               "HOME": str(root / "home"), "CONF_DIR": str(root / "config"),
               "BUILDLOG_DIR": str(root / "buildlog"), "PYTHONDONTWRITEBYTECODE": "1"}
        env["PYTHONPATH"] = os.pathsep.join((str(root), str(folder)))
        cls.discovery_result = subprocess.run(
            [str(RUNNER.parents[1] / "lib/py"), str(RUNNER), str(folder), "test_boundaries.py"], cwd=root, env=env,
            capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
        )

    def test_config_reads_include_python_and_shell_children(self) -> None:
        from scripts.lib import build_folders

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            _ = (root / "fixture_root.py").write_text("VALUE = 42\n")
            config = root / "config"
            config.mkdir()
            for stem in ("alpha", "beta", "gamma"):
                _ = (config / (stem + ".conf")).write_text("value=one\n")
            repository = RUNNER.parents[2]
            source = f"""import os, subprocess, sys, unittest
from scripts.lib import conf
conf.read('alpha').text('value')
class Reads(unittest.TestCase):
    def test_reads(self):
        conf.read('alpha').text('value')
        subprocess.run([sys.executable, '-c', "from scripts.lib import conf; conf.read('gamma').text('value')"],
                       env={{**os.environ, 'PYTHONPATH': {str(repository / 'scripts/lib/python_startup')!r}}}, check=True)
        subprocess.run(['/bin/bash', '-c', 'source "$1"; conf_value beta value', 'fixture',
                       {str(repository / 'scripts/lib/conf.sh')!r}], check=True, capture_output=True)
"""
            with self.subTest(runner="standalone"):
                fixture = run_fixture(root, "config_reads", source)
                self.assertEqual(fixture.timed.returncode, 0, fixture.timed.stderr)
                self.assertEqual(fixture.times.get("config_reads"), ["alpha", "beta", "gamma"])

            for gate_case in ("absolute", "relative with read-only scratch"):
                with self.subTest(runner=gate_case), ExitStack() as cleanup:
                    parent = root / "jobs"
                    parent.mkdir(exist_ok=True)
                    module = cleanup.enter_context(build_folders.tool_folder("test-module", parent))
                    relative = gate_case != "absolute"
                    gate_root = Path(os.path.relpath(module)) if relative else module
                    fixture_path = root / "test_gate_reads.py"
                    _ = fixture_path.write_text(source + f"""
        import json
        from pathlib import Path
        module = Path(os.environ['TMPDIR']).resolve()
        self.assertNotIn('GATE_PARENT_PID', os.environ)
        self.assertNotIn('MERGE_GATE_MODULE_DIR', os.environ)
        paths = [Path(os.environ[name]) for name in ('SCRATCH_ROOT', 'ASTRA_REVIEW_DIR', 'CONF_READ_LOG')]
        scratch, review, config_log = paths
        for folder in (scratch, review):
            folder.mkdir()
            (folder / 'output').write_text('module output')
            self.assertEqual((folder / 'output').read_text(), 'module output')
        self.assertEqual(set(config_log.read_text().splitlines()), {{'alpha', 'beta', 'gamma'}})
        self.assertEqual(list(module.glob('*.lease.json')), [])
        print('runner files ' + json.dumps([str(path.relative_to(module)) for path in paths]))
        if {relative!r}:
            retained = module / 'scratch' / 'nested'
            retained.mkdir(parents=True)
            (retained / 'output').write_text('read-only scratch output')
            retained.chmod(0o500)
""", encoding="utf-8")
                    extra = {**os.environ, **interpreter_cache_environment(root / "cache"),
                             "CONF_DIR": str(config), "PYTHONPATH": str(root)}
                    env = gate.test_module_environment(gate_root, extra)
                    shim = gate.python_shim(repository)
                    job = gate.start_gate_job(
                        "test_times", fixture_path, [str(shim), str(RUNNER), str(root), fixture_path.name],
                        repository, env, gate_root / "output.log")
                    try:
                        status = job.process.wait(timeout=TEST_HANG_GUARD_SECS)
                    except subprocess.TimeoutExpired:
                        gate.kill_job_group(job)
                        raise
                    runner_entries = sorted(path.name for path in module.glob("test-run-roots*"))
                    runner_entries.extend(path.name for path in module.glob("config-reads*"))
                    retained = module / "scratch" / "nested" / "output"
                    scratch_output = retained.read_text() if relative and status == 0 else ""
                    job.folder_cleanup = cleanup.pop_all()
                    result = gate.finish_gate_job(job, status)
                    self.assertEqual(status, 0, result.output)
                    self.assertEqual(result.returncode, 0, result.output)
                    self.assertIn("runner files ", result.output)
                    self.assertEqual(runner_entries, [])
                    if relative:
                        self.assertEqual(scratch_output, "read-only scratch output")
                    self.assertIsInstance(result.times, dict)
                    self.assertEqual(cast(ModuleTimes, result.times).get("config_reads"), ["alpha", "beta", "gamma"])
                    self.assertEqual(list(parent.iterdir()), [])

    def test_folder_scans_record_repository_listings_and_skip_imports_and_children(self) -> None:
        cases: tuple[tuple[str, str, list[str]], ...] = (
            ("scandir", "with os.scandir(ROOT / 'listed') as entries: list(entries)", ["listed"]),
            ("listdir", "os.listdir(ROOT / 'listed')", ["listed"]),
            ("bytes", "os.listdir(os.fsencode(ROOT / 'listed'))", ["listed"]),
            ("relative", "os.listdir('listed')", ["listed"]),
            ("root", "os.listdir(ROOT)", ["."]),
            ("read file", """(ROOT / 'listed/item.txt').read_text()
with open(ROOT / 'listed/item.txt', 'rb') as source: source.read()
descriptor = os.open(ROOT / 'listed/item.txt', os.O_RDONLY)
try:
    os.read(descriptor, 16)
finally:
    os.close(descriptor)""", []),
            ("read outside", "(OUTSIDE / 'outside.txt').read_text()", []),
            ("read config", "(ROOT / 'config/limits.conf').read_text()", []),
            ("read cache", "(ROOT / '__pycache__/saved.bin').read_bytes()", []),
            ("write modes", """for mode in ('a', 'w', 'r+'):
    with open(ROOT / 'listed/item.txt', mode) as target: target.write('fixture')""", []),
            ("child read", "subprocess.run([sys.executable, '-c', \"from pathlib import Path; Path('listed/item.txt').read_text()\"], cwd=ROOT, check=True)", []),
            ("patch isolation", """listed = str(ROOT / 'listed')
outside = str(OUTSIDE)
with mock.patch.object(os.path, 'realpath', wraps=os.path.realpath) as realpath, \\
     mock.patch.object(os.path, 'join', wraps=os.path.join) as join, \\
     mock.patch.object(os.path, 'dirname', wraps=os.path.dirname) as dirname:
    os.listdir(listed)
    os.listdir(outside)
    self.assertEqual(realpath.call_count, 0)
    self.assertEqual(join.call_count, 0)
    self.assertEqual(dirname.call_count, 0)""", ["listed"]),
            ("listdir descriptor", """descriptor = os.open(ROOT / 'listed', os.O_RDONLY)
try:
    os.listdir(descriptor)
finally:
    os.close(descriptor)""", ["listed"]),
            ("scandir descriptor", """descriptor = os.open(ROOT / 'listed', os.O_RDONLY)
try:
    with os.scandir(descriptor) as entries: list(entries)
finally:
    os.close(descriptor)""", ["listed"]),
            ("outside removal", """path = OUTSIDE / 'removal-probe'
path.mkdir()
shutil.rmtree(path)""", []),
            ("git prefixes", "subprocess.check_output(['git', 'ls-files', '-z', '--', 'scripts/', 'commands/', 'docs/'], cwd=ROOT)",
             ["commands/", "docs/", "scripts/"]),
            ("git C", "subprocess.check_output(['git', '-C', str(ROOT), 'ls-files', '--', 'docs/'], cwd=OUTSIDE)", ["docs/"]),
            ("git subdirectory", "subprocess.check_output(['git', '-C', str(ROOT / 'listed'), 'ls-files', '--', '../docs/'])", ["docs/"]),
            ("git all", "subprocess.check_output(['git', 'ls-files'], cwd=ROOT)", ["/"]),
            ("git root magic", "subprocess.check_output(['git', 'ls-files', '--', ':/docs'], cwd=ROOT)", ["/"]),
            ("git empty magic", "subprocess.check_output(['git', 'ls-files', '--', ':'], cwd=ROOT)", ["/"]),
            ("git exclude magic", "subprocess.check_output(['git', 'ls-files', '--', ':!docs'], cwd=ROOT)", ["/"]),
            ("import system", "import import_only", []),
            ("outside", "os.listdir(OUTSIDE)", []),
            ("child", "subprocess.run([sys.executable, '-c', \"import os; os.listdir('listed')\"], cwd=ROOT, check=True)", []),
            ("clean process", "pass", []),
        )
        with tempfile.TemporaryDirectory() as directory:
            outside = Path(directory)
            root = outside / "checkout"
            library = root / "scripts/lib"
            runner = root / "scripts/test_times/module_run.py"
            copy_test_runner(root)
            for package in (root / "scripts", library, root / "tests", root / "import_only"):
                package.mkdir(exist_ok=True)
                _ = (package / "__init__.py").write_text("")
            for folder in ("listed", "commands", "docs"):
                target = root / folder
                target.mkdir()
                _ = (target / "item.txt").write_text("fixture\n")
            _ = (root / "config/limits.conf").write_text("value=fixture\n")
            (root / "__pycache__").mkdir()
            _ = (root / "__pycache__/saved.bin").write_bytes(b"fixture")
            _ = (outside / "outside.txt").write_text("fixture\n")
            environment = {**direct_test_fixture_environment(outside), "HOME": str(outside / "home"),
                           "PYTHONPATH": str(library / "python_startup"),
                           "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
            for arguments in (("init", "--quiet"), ("add", "listed", "commands", "docs")):
                _ = subprocess.run(["git", *arguments], cwd=root, env=environment, check=True,
                                   capture_output=True, timeout=TEST_HANG_GUARD_SECS)
            clean_process = {"scandir", "child", "clean process"}
            start_dir = root / "tests"
            prepared: list[tuple[str, str, Path, list[str]]] = []
            for index, (name, action, expected) in enumerate(cases):
                pattern = f"test_listing_{index}.py"
                output = outside / f"times-{index}.json"
                source = ("import os, shutil, subprocess, sys, unittest\nfrom pathlib import Path\nfrom unittest import mock\n"
                          + f"ROOT = Path({str(root)!r})\nOUTSIDE = Path({str(outside)!r})\n"
                          + "class Listing(unittest.TestCase):\n    def test_listing(self):\n"
                          + textwrap.indent(action, "        ") + "\n")
                _ = (start_dir / pattern).write_text(source)
                prepared.append((name, pattern, output, expected))

            fork_cases = {pattern: str(output) for name, pattern, output, _ in prepared if name not in clean_process}
            request = outside / "fork-cases.json"
            helper_stdout = outside / "helper.stdout"
            helper_stderr = outside / "helper.stderr"
            _ = request.write_text(json.dumps(list(fork_cases.items())), encoding="utf-8")
            with (request.open("rb") as cases_file, helper_stdout.open("wb") as statuses_file,
                  helper_stderr.open("wb") as log,
                  launch_process([sys.executable, "-c", FORK_AUDIT_CASES, str(start_dir)], cwd=root, env=environment,
                                 stdin=cases_file, stdout=statuses_file, stderr=log) as helper):
                helper_status = helper.wait(TEST_HANG_GUARD_SECS)
            statuses = helper_stdout.read_text(encoding="utf-8").splitlines()
            helper_diagnostic = helper_stderr.read_text(encoding="utf-8", errors="replace")
            self.assertEqual(helper_status, 0, helper_diagnostic)
            self.assertEqual(len(statuses), len(fork_cases), helper_diagnostic)
            fork_status = dict(zip(fork_cases, map(int, statuses), strict=True))

            for name, pattern, output, expected in prepared:
                with self.subTest(case=name):
                    if name in clean_process:
                        result = subprocess.run([sys.executable, str(runner), str(start_dir), pattern],
                                                cwd=root, env={**environment, "TEST_TIMES_OUT": str(output)},
                                                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                        stderr = result.stderr
                        self.assertEqual(result.returncode, 0, result.stdout + stderr)
                    else:
                        case_stderr = output.with_suffix(".stderr")
                        stderr = (case_stderr.read_text(encoding="utf-8", errors="replace")
                                  if case_stderr.exists() else helper_diagnostic)
                        self.assertEqual(fork_status[pattern], 0, stderr)
                    diagnostic = f"{name} stderr:\n{stderr}"
                    try:
                        times = read_times(output)
                    except (OSError, ValueError, AssertionError) as error:
                        self.fail(f"{name}: cannot read the timing report: {error}\n{diagnostic}")
                    self.assertEqual(times.get("folder_scans"), expected, diagnostic)
                    self.assertEqual(times.get("content_reads"), ["listed/item.txt"] if name == "read file" else [], diagnostic)

    def sender_fixture(self, mode: str) -> FixtureRun:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config"
            config.mkdir()
            _ = (config / "lint.conf").write_text("# range: 1..\nsweep_sender_timeout_seconds=17\n")
            source = SENDER_REQUEST
            fixture = run_fixture(root, "sender", source.replace("__MODE__", repr(mode)))
            if mode != "setup_exit" and isinstance(fixture.recorded_times, UnwrittenFixtureTimes):
                raise AssertionError("The sender fixture exited without a timing report")
            self.assertEqual(fixture.standard_sender_folders, [], fixture.standard.stderr)
            self.assertEqual(fixture.timed_sender_folders, [], fixture.timed.stderr)
            return fixture

    def test_real_sender_request_fails_the_module_with_one_diagnostic(self) -> None:
        fixture = self.sender_fixture("uncaught")

        self.assertNotEqual(fixture.standard.returncode, 0, fixture.standard.stderr)
        self.assertNotEqual(fixture.timed.returncode, 0, fixture.timed.stderr)
        diagnostic = "test_fixture.py: started the real scripts/message/send.py"
        self.assertEqual(fixture.timed.stderr.splitlines().count(diagnostic), 1, fixture.timed.stderr)
        self.assertNotIn("the tested guard allowed the real sender", fixture.timed.stderr)
        self.assertEqual(fixture.times["tests_run"], 1)
        self.assertEqual(fixture.times["failures"], 1)

    def test_sender_from_its_folder_or_as_a_module_fails_with_one_diagnostic(self) -> None:
        for mode in ("cd", "module", "setup_exit"):
            with self.subTest(mode=mode):
                fixture = self.sender_fixture(mode)
                self.assertNotEqual(fixture.timed.returncode, 0, fixture.timed.stderr)
                self.assertEqual(fixture.timed.returncode, 1, fixture.timed.stderr)
                diagnostic = "test_fixture.py: started the real scripts/message/send.py"
                self.assertEqual(fixture.timed.stderr.splitlines().count(diagnostic), 1, fixture.timed.stderr)
                self.assertIn("REFUSED: real scripts/message/send.py is forbidden in tests", fixture.timed.stderr)
                self.assertNotIn("the sender probe attempted", fixture.timed.stderr)
                if mode == "setup_exit":
                    self.assertEqual(fixture.standard.returncode, 0, fixture.standard.stderr)

    def test_caught_sender_refusal_still_fails_the_module(self) -> None:
        for mode in ("caught", "expected_failure"):
            with self.subTest(mode=mode):
                fixture = self.sender_fixture(mode)

                self.assertEqual(fixture.standard.returncode, 0, fixture.standard.stderr)
                self.assertNotEqual(fixture.timed.returncode, 0, fixture.timed.stderr)
                diagnostic = "test_fixture.py: started the real scripts/message/send.py"
                self.assertEqual(fixture.timed.stderr.splitlines().count(diagnostic), 1, fixture.timed.stderr)
                self.assertNotIn("the tested guard allowed the real sender", fixture.timed.stderr)
                self.assertEqual(fixture.times["tests_run"], 1)
                self.assertEqual(fixture.times["failures"], 0)
                self.assertEqual(fixture.times["errors"], 0)
                expected_status = "expected_failure" if mode == "expected_failure" else "pass"
                self.assertEqual(fixture.times["tests"][0]["status"], expected_status)

    def test_cleared_environment_keeps_the_refusal_marker_and_fails_the_module(self) -> None:
        fixture = self.sender_fixture("cleared_environment")

        self.assertEqual(fixture.standard.returncode, 0, fixture.standard.stderr)
        self.assertEqual(fixture.times["tests_run"], 1)
        self.assertEqual(fixture.times["tests"][0]["status"], "pass")
        self.assertNotEqual(fixture.timed.returncode, 0, fixture.timed.stderr)
        diagnostic = "test_fixture.py: started the real scripts/message/send.py"
        self.assertEqual(fixture.timed.stderr.splitlines().count(diagnostic), 1, fixture.timed.stderr)
        self.assertNotIn("the sender probe attempted", fixture.timed.stderr)

    def test_fake_sender_module_passes_without_a_refusal_diagnostic(self) -> None:
        fixture = self.sender_fixture("fake")

        self.assertEqual(fixture.standard.returncode, 0, fixture.standard.stderr)
        self.assertEqual(fixture.timed.returncode, 0, fixture.timed.stderr)
        self.assertNotIn("started the real scripts/message/send.py", fixture.timed.stderr)
        self.assertEqual(fixture.times["tests_run"], 1)
        self.assertEqual(fixture.times["tests"][0]["status"], "pass")

    def test_normal_test_case_attribute_keeps_the_failure_entry(self) -> None:
        self.assertEqual(self.discovery_result.returncode, 1, self.discovery_result.stderr)
        self.assertTrue(self.discovery_output.is_file(), self.discovery_result.stderr)
        rows = read_times(self.discovery_output)["tests"]
        failures = [row for row in rows if row["test"] == "DiscoveryBoundaries.test_failure_with_test_case_attribute"]
        self.assertEqual(len(failures), 1, rows)
        self.assertEqual(failures[0]["status"], "fail")

    def test_discovery_import_does_not_receive_the_output_path(self) -> None:
        self.assertTrue(self.discovery_output.is_file(), self.discovery_result.stderr)
        times = read_times(self.discovery_output)
        imported = [row for row in times["tests"] if row["test"] == "DiscoveryBoundaries.test_import_environment"]
        self.assertEqual(len(imported), 1, times)
        self.assertEqual(imported[0]["status"], "pass")
        self.assertEqual(times["tests_run"], 2)
        self.assertEqual(times["failures"], 1)

    def test_none_fixtures_keep_the_standard_runner_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fixture = run_fixture(Path(directory), "none_fixtures", """import unittest
setUpModule = None
tearDownModule = None
class Fixtures(unittest.TestCase):
    setUpClass = None
    tearDownClass = None
    def test_runs(self):
        pass
""")
        self.assertEqual(fixture.standard.returncode, 0, fixture.standard.stderr)
        self.assertEqual(fixture.timed.returncode, 0, fixture.timed.stderr)
        self.assertEqual(normalized_output(fixture.timed.stderr), normalized_output(fixture.standard.stderr))
        self.assertEqual(fixture.times["tests_run"], 1)

    def test_tests_run_with_garbage_collection_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fixture = run_fixture(Path(directory), "collection", """import gc
import unittest
class Collection(unittest.TestCase):
    def test_collector_is_enabled(self):
        self.assertTrue(gc.isenabled())
""")
        self.assertEqual(fixture.standard.returncode, 0, fixture.standard.stderr)
        self.assertEqual(fixture.timed.returncode, 0, fixture.timed.stderr)
        self.assertEqual(fixture.times["tests_run"], 1)
        self.assertEqual(fixture.times["tests"][0]["status"], "pass")

    def test_a_class_without_an_imported_module_keeps_the_standard_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fixture = run_fixture(Path(directory), "absent_module", """import unittest
class Fixtures(unittest.TestCase):
    __module__ = "absent_module"
    def test_runs(self):
        pass
""")
        self.assertEqual(fixture.standard.returncode, 0, fixture.standard.stderr)
        self.assertEqual(fixture.timed.returncode, 0, fixture.timed.stderr)
        self.assertEqual(normalized_output(fixture.timed.stderr), normalized_output(fixture.standard.stderr))
        self.assertEqual(fixture.times["tests_run"], 1)

    def test_failed_setup_reports_shifted_reads_from_a_child_with_a_private_environment(self) -> None:
        checkout = str(RUNNER.parents[2])
        for operation in ("setUpModule", "setUpClass"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as directory:
                source = f"""
import subprocess
import sys
import unittest
from pathlib import Path

def fail_setup():
    config = Path(__file__).with_name("fixture.conf")
    config.write_text("# test config shift: 2 3\\n# whole: 1..\\nused=3\\n"
                      "# test config shift: 4 5\\n# whole: 1..\\nunused=5\\n")
    program = "from scripts.lib import conf; from pathlib import Path; import sys; conf.read(Path(sys.argv[1])).whole('used')"
    subprocess.run([sys.executable, "-B", "-c", program, str(config)], check=True,
                   env={{"PYTHONPATH": {checkout!r}}})
    raise RuntimeError("setup failed")

class FailingSetup(unittest.TestCase):
    def test_never_runs(self):
        raise AssertionError("unexpected test")

if {operation!r} == "setUpModule":
    setUpModule = fail_setup
else:
    FailingSetup.setUpClass = staticmethod(fail_setup)
"""
                fixture = run_fixture(Path(directory), "setup_shift", source)
                self.assertEqual(fixture.timed.returncode, 1, fixture.timed.stderr)
                self.assertIn(f"Shifted configuration reads for {operation}", fixture.timed.stderr)
                self.assertIn("fixture.conf:used: 2 -> 3", fixture.timed.stderr)
                self.assertNotIn("fixture.conf:unused", fixture.timed.stderr)

    def test_successful_class_fixture_has_its_own_cpu_measure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = """import time
import unittest

module_value = 0

def setUpModule():
    global module_value
    module_value = 7

class FixtureCPU(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        deadline = time.process_time() + 0.15
        while time.process_time() < deadline:
            pass
        cls.value = module_value

    def test_value(self):
        self.assertEqual(self.value, 7)
"""
            fixture = run_fixture(root, "fixture_cpu", source)
            self.assertEqual(fixture.timed.returncode, 0, fixture.timed.stderr)
            self.assertEqual(fixture.standard.returncode, 0, fixture.standard.stderr)
            report = cast(dict[str, object], cast(object, fixture.times))
            fixtures = cast(list[FixtureMeasure], report["fixtures"])
            setup = next(row for row in fixtures if row["test"] == "setUpClass (test_fixture.FixtureCPU)")
            test = cast(TestMeasure, fixture.times["tests"][0])
            self.assertEqual(setup["kind"], "fixture")
            self.assertEqual(test["kind"], "test")
            self.assertGreater(setup["cpu_s"], 0.1)
            self.assertGreater(setup["cpu_s"], test["cpu_s"])
            self.assertGreater(setup["s"], 0)
            self.assertEqual(fixture.times["tests_run"], 1)
            self.assertEqual(fixture.times["tests_s"], test["s"])
            self.assertTrue(any(row["test"] == "setUpModule (test_fixture)" for row in fixtures))

    def test_missing_arguments_print_one_usage_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {**os.environ, "HOME": str(root / "home"), "CONF_DIR": str(root / "config"),
                   "BUILDLOG_DIR": str(root / "buildlog")}
            _ = env.pop("TEST_TIMES_OUT", None)
            result = subprocess.run(
                [sys.executable, str(RUNNER)], cwd=root, env=env,
                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
            )
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(result.stderr, "usage: module_run.py <start_dir> <pattern> [<class>.<test> ...]\n")

    def test_output_and_exit_status_match_unittest(self) -> None:
        for fixture, status in ((self.outcomes, 1), (self.empty, 5), (self.success, 0)):
            with self.subTest(status=status):
                self.assertEqual(fixture.standard.returncode, status, fixture.standard.stderr)
                self.assertEqual(fixture.timed.returncode, fixture.standard.returncode, fixture.timed.stderr)
                self.assertEqual(fixture.timed.stdout, fixture.standard.stdout)
                self.assertEqual(normalized_output(fixture.timed.stderr), normalized_output(fixture.standard.stderr))
        self.assertIn("DeprecationWarning: fixture warning", self.outcomes.timed.stderr)
        with (tempfile.TemporaryDirectory() as directory,
              tempfile.TemporaryDirectory() as outside_directory):
            root = Path(directory)
            runner = root / "scripts/test_times/module_run.py"
            copy_test_runner(root)
            folder = root / "scripts" / "fixture"
            folder.mkdir(parents=True)
            _ = (folder / "sibling.py").write_text("VALUE = 42\n", encoding="utf-8")
            _ = (folder / "test_package_name.py").write_text(
                "import sys, unittest\n"
                + "from scripts.fixture import sibling\n"
                + "class PackageImport(unittest.TestCase):\n"
                + "    def test_package_name(self):\n"
                + "        self.assertEqual(__name__, 'scripts.fixture.test_package_name')\n"
                + "        self.assertNotIn('test_package_name', sys.modules)\n"
                + "        self.assertEqual(sibling.VALUE, 42)\n", encoding="utf-8")
            output = root / "times.json"
            environment = {**direct_test_fixture_environment(root), "PYTHONPATH": os.pathsep.join((str(folder), str(root))),
                           "TEST_TIMES_OUT": str(output)}
            for working_directory in (root, folder, Path(outside_directory)):
                with self.subTest(case="package name", cwd=working_directory):
                    result = subprocess.run(
                        [str(root / "scripts/lib/py"), str(runner), str(folder), "test_package_name.py"],
                        cwd=working_directory, env=environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual([row["test"] for row in read_times(output)["tests"]],
                                     ["PackageImport.test_package_name"])

    def test_a_test_process_that_ends_inside_a_test_fails_the_module(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            copy_test_runner(root)
            folder = root / "scripts" / "fixture"
            folder.mkdir(parents=True)
            _ = (folder / "test_early_end.py").write_text(
                "import os, unittest\n"
                + "class EarlyEnd(unittest.TestCase):\n"
                + "    def test_a_passes(self):\n"
                + "        pass\n"
                + "    def test_b_ends_the_process(self):\n"
                + "        os._exit(0)\n"
                + "    def test_c_fails(self):\n"
                + "        self.fail('never runs')\n", encoding="utf-8")
            result = subprocess.run(
                [str(root / "scripts/lib/py"), str(root / "scripts/test_times/module_run.py"), str(folder),
                 "test_early_end.py"],
                cwd=root, env=direct_test_fixture_environment(root), capture_output=True, text=True,
                timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("module_run.py: the test process ended before its tests finished", result.stderr)

    def test_each_parent_has_one_outcome_with_error_precedence(self) -> None:
        rows = self.outcomes.times["tests"]
        by_name = {row["test"]: row for row in rows}
        expected = {
            "Outcomes.test_pass": "pass", "Outcomes.test_fail": "fail",
            "Outcomes.test_error": "error", "Outcomes.test_skip": "skip",
            "Outcomes.test_expected_failure": "expected_failure",
            "Outcomes.test_unexpected_success": "unexpected_success",
            "Outcomes.test_subtest_fail": "fail", "Outcomes.test_subtest_error": "error",
            "Outcomes.test_warning": "pass", "setUpClass (test_fixture.BrokenClass)": "error",
        }
        self.assertEqual({name: row["status"] for name, row in by_name.items()}, expected)
        self.assertEqual(len(rows), len(expected), "Subtests must share their parent entry")
        self.assertEqual(by_name["Outcomes.test_skip"]["s"], 0.0)
        self.assertEqual(by_name["setUpClass (test_fixture.BrokenClass)"]["s"], 0.0)
        self.assertEqual(self.outcomes.times["tests_run"], 9)
        self.assertEqual(self.outcomes.times["failures"], 3)
        self.assertEqual(self.outcomes.times["errors"], 3)
        self.assertEqual(self.outcomes.times["skipped"], 2)

    def test_totals_include_all_test_times_and_empty_discovery(self) -> None:
        for fixture in (self.outcomes, self.empty, self.success):
            with self.subTest(status=fixture.timed.returncode):
                times = fixture.times
                for value in (times["wall_s"], times["cpu_s"], times["tests_s"]):
                    self.assertIsInstance(value, (int, float))
                    self.assertTrue(math.isfinite(value))
                    self.assertGreaterEqual(value, 0.0)
                for row in times["tests"]:
                    self.assertTrue(math.isfinite(row["s"]))
                    self.assertGreaterEqual(row["s"], 0.0)
                    if row["status"] != "skip" and " (" not in row["test"]:
                        self.assertGreater(row["s"], 0.0, row["test"])
                self.assertAlmostEqual(times["tests_s"], sum(row["s"] for row in times["tests"]))
        self.assertGreater(self.outcomes.times["tests_s"], 0.0)
        self.assertGreater(self.success.times["tests_s"], 0.0)
        self.assertEqual(self.empty.times["tests"], [])
        self.assertEqual(self.empty.times["tests_run"], 0)
        self.assertEqual(self.success.times["tests_run"], 1)
        self.assertEqual([row["test"] for row in self.success.times["tests"]], ["RootImport.test_value"])

    def test_output_write_failure_keeps_the_test_status(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _ = (root / "test_fixture.py").write_text(textwrap.dedent(SUCCESS), encoding="utf-8")
            _ = (root / "fixture_root.py").write_text("VALUE = 42\n", encoding="utf-8")
            output = root / "output"
            output.mkdir()
            env = direct_test_fixture_environment(root)
            env.update(TEST_TIMES_OUT=str(output), HOME=str(root / "home"),
                       BUILDLOG_DIR=str(root / "buildlog"), PYTHONPATH=str(root))
            result = subprocess.run(
                [str(RUNNER.parents[1] / "lib/py"), str(RUNNER), str(root), "test_fixture.py"], cwd=root, env=env,
                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            warnings = [line for line in result.stderr.splitlines() if line.startswith("test times not written:")]
            self.assertEqual(len(warnings), 1, result.stderr)
            self.assertTrue(output.is_dir())
            self.assertEqual(list(root.glob(".output.*")), [])


class MacGateModuleTests(unittest.TestCase):
    def test_macos_gate_keeps_the_module_temporary_folder(self) -> None:
        from scripts.lib import build_folders

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        module = self.enterContext(build_folders.tool_folder("test-module", root))
        case = root / "test_gate_parent.py"
        _ = case.write_text(f"""import os
from pathlib import Path
import unittest

class GateParent(unittest.TestCase):
    def test_module_folder(self):
        module = Path({str(module)!r})
        self.assertEqual(Path(os.environ['TMPDIR']), module)
        self.assertEqual(Path(os.environ['SCRATCH_ROOT']), module / 'test-run-roots' / 'scratch')
        self.assertEqual(Path(os.environ['ASTRA_REVIEW_DIR']), module / 'test-run-roots' / 'astra')
        self.assertEqual(Path(os.environ['CONF_READ_LOG']), module / 'config-reads' / 'reads')
""", encoding="utf-8")
        environment = direct_test_fixture_environment(root)
        environment.update(GATE_PARENT_PID=str(os.getpid()), HOME=str(root / "home"), PYTHONPATH=str(root))
        entry = """
import runpy, sys
from types import SimpleNamespace
from scripts.lib import build_folders, removal_guard
build_folders.sys = removal_guard.sys = SimpleNamespace(**vars(sys))
sys.platform = 'darwin'
runpy.run_path(sys.argv.pop(1), run_name='__main__')
"""
        result = subprocess.run(
            [str(gate.python_shim(RUNNER.parents[2])), "-c", entry, str(RUNNER), str(root), case.name],
            cwd=RUNNER.parents[2], env=gate.test_module_environment(module, environment),
            capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(sys.platform == "linux", "Descendant adoption uses Linux prctl and pidfds")
class ModuleProcessCleanupTests(unittest.TestCase):
    def test_gate_parent_death_keeps_the_sigkill_status_without_a_traceback(self) -> None:
        from scripts.lib import build_folders

        cases = ("standalone", "unleased TMPDIR", "gate")
        for runner_case in cases:
            with self.subTest(runner=runner_case), ExitStack() as cleanup:
                root = Path(cleanup.enter_context(tempfile.TemporaryDirectory())).resolve()
                processes = OwnedTestProcesses()
                environment = processes.environment(direct_test_fixture_environment(root))
                environment.update({**interpreter_cache_environment(root / "cache"),
                                    "HOME": str(root / "home"), "BUILDLOG_DIR": str(root / "buildlog"),
                                    "PYTHONPATH": str(root)})
                _ = environment.pop("MERGE_GATE_MODULE_DIR", None)
                module = root / "module"
                if runner_case == "gate":
                    module = cleanup.enter_context(build_folders.tool_folder("module", root))
                    environment = gate.test_module_environment(module, environment)
                elif runner_case == "unleased TMPDIR":
                    module.mkdir()
                    environment.update(TMPDIR=str(module), TEST_TIMES_OUT=str(module / "test-times.json"))
                case = root / "test_parent.py"
                _ = case.write_text("""import os, select, unittest
from pathlib import Path
from scripts.lib import conf_reads

class ParentDeath(unittest.TestCase):
    def test_wait(self):
        for name in ('SCRATCH_ROOT', 'ASTRA_REVIEW_DIR'):
            folder = Path(os.environ[name])
            folder.mkdir()
            (folder / 'output').write_text(name)
        conf_reads.record('ready')
        print('ready', flush=True)
        select.select([], [], [])
""", encoding="utf-8")
                repository = RUNNER.parents[2]
                log = root / "runner.log"
                shim = repository / "scripts/lib/py"
                arguments = [str(shim), str(RUNNER), str(root), case.name]
                source = f"""import os, sys
from pathlib import Path
from scripts.production import gate
job = gate.start_gate_job("lib", Path({str(case)!r}), {arguments!r},
                         Path({str(repository)!r}), dict(os.environ), Path({str(log)!r}))
print(job.process.pid, flush=True)
sys.exit(job.process.wait())
"""
                _ = cleanup.callback(processes.finish)
                parent = subprocess.Popen([sys.executable, "-c", source], cwd=repository, env=environment,
                                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, text=True)
                processes.track(parent)
                output = parent.stdout
                assert output is not None
                self.assertTrue(select.select([output], [], [], TEST_HANG_GUARD_SECS)[0])
                runner_pid = int(cast(str, output.readline()))
                runner = os.pidfd_open(runner_pid)
                _ = cleanup.callback(os.close, runner)
                wait_until(lambda: "ready\n" in log.read_text() or parent.poll() is not None,
                           root, processes=(parent,), watch_writes=True)
                self.assertIn("ready\n", log.read_text())
                if runner_case == "gate":
                    for folder, name in (("scratch", "SCRATCH_ROOT"), ("astra", "ASTRA_REVIEW_DIR")):
                        self.assertEqual((module / "test-run-roots" / folder / "output").read_text(), name)
                    self.assertEqual((module / "config-reads" / "reads").read_text(), "ready\n")
                elif runner_case == "unleased TMPDIR":
                    lease = cast(dict[str, object], json.loads((module / "test-run-roots.lease.json").read_text()))
                    self.assertEqual(lease["pid"], runner_pid)
                parent.terminate()
                self.assertEqual(parent.wait(timeout=TEST_HANG_GUARD_SECS), -signal.SIGTERM)
                self.assertTrue(select.select([runner], [], [], TEST_HANG_GUARD_SECS)[0], log.read_text())
                _, status = os.waitpid(runner_pid, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), -signal.SIGKILL, log.read_text())
                self.assertNotIn("Traceback", log.read_text())
                if runner_case != "standalone":
                    self.assertEqual(list(module.glob("test-run-roots*")), [])
                if runner_case == "gate":
                    self.assertEqual(list(module.glob("config-reads*")), [])

    def test_gate_parent_death_before_bootstrap_stops_the_module(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        processes = OwnedTestProcesses()
        self.addCleanup(processes.finish)
        environment = processes.environment({**os.environ, "HOME": str(root / "home"),
            "CONF_DIR": str(root / "config"), "BUILDLOG_DIR": str(root / "buildlog")})
        source = fr"""import os, signal, subprocess, sys
reader, writer = os.pipe()
prefix = 'import os; os.write(' + str(writer) + ', b"R"); os.close(' + str(writer) + '); os.read(0, 1)\n'
child = subprocess.Popen([sys.executable, '-c', prefix + {gate.SUITE_BOOTSTRAP!r},
    sys.executable, '-c', 'import signal; signal.pause()'],
    env={{**os.environ, 'GATE_PARENT_PID': str(os.getpid())}},
    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    pass_fds=(writer,), start_new_session=True)
os.close(writer)
os.read(reader, 1)
os.close(reader)
print(child.pid, flush=True)
signal.pause()
"""
        parent = subprocess.Popen([sys.executable, "-c", source], env=environment,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        processes.track(parent)
        output = parent.stdout
        assert output is not None
        self.assertTrue(select.select([output], [], [], TEST_HANG_GUARD_SECS)[0])
        child = int(cast(str, output.readline()))
        descriptor = os.pidfd_open(child)
        self.addCleanup(os.close, descriptor)
        parent.send_signal(signal.SIGTERM)
        stdout, stderr = parent.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(parent.returncode, -signal.SIGTERM, stdout + stderr)
        self.assertTrue(select.select([descriptor], [], [], TEST_HANG_GUARD_SECS)[0],
                        "The module survived a gate that ended before bootstrap setup")

    def test_ignored_sigchld_keeps_the_test_process_status_and_inheritance(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = (root / "test_signal.py").write_text(
            """import signal, unittest
class InheritedSignal(unittest.TestCase):
    def test_sigchld(self):
        self.assertEqual(signal.getsignal(signal.SIGCHLD), signal.SIG_IGN)
""",
            encoding="utf-8")
        environment = {**direct_test_fixture_environment(root), "HOME": str(root / "home"),
                       "BUILDLOG_DIR": str(root / "buildlog")}
        environment["PYTHONPATH"] = str(root)
        launcher = ("import os, signal, sys; signal.signal(signal.SIGCHLD, signal.SIG_IGN); "
                    "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])")
        for arguments, status in (([], 2), ([str(root), "test_signal.py"], 0)):
            with self.subTest(arguments=arguments):
                result = subprocess.run([sys.executable, "-c", launcher, str(RUNNER), *arguments],
                    cwd=root, env=environment, capture_output=True, text=True, check=False,
                    timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)

    def run_orphan(self, *, fail: bool = False, terminate: bool = False, reap: bool = False) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        processes = OwnedTestProcesses()
        self.addCleanup(processes.finish)
        source = (ORPHAN_PROCESS.replace("__REAP__", repr(reap)).replace("__FAIL__", repr(fail))
                  .replace("__HANG_GUARD_MS__", str(TEST_HANG_GUARD_SECS * 1000)))
        _ = (root / "test_orphan.py").write_text(source, encoding="utf-8")
        environment = processes.environment(direct_test_fixture_environment(root))
        environment.update(HOME=str(root / "home"), BUILDLOG_DIR=str(root / "buildlog"),
                           PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(root))
        process: ManagedProcess[str] = self.enterContext(launch_process([str(RUNNER.parents[1] / "lib/py"), str(RUNNER), str(root), "test_orphan.py"],
            cwd=root, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True))
        output = process.stdout
        self.assertIsNotNone(output)
        if output is None:
            raise AssertionError("The runner has no output pipe")
        self.assertTrue(select.select([output], [], [], TEST_HANG_GUARD_SECS)[0], "The orphan did not start")
        line = cast(str, output.readline())
        self.assertTrue(line.strip().isdigit(), line)
        descriptor = os.pidfd_open(int(line))
        self.addCleanup(os.close, descriptor)
        if terminate:
            send_process_group(process.pid, signal.SIGTERM)
        else:
            assert process.stdin is not None
            _ = process.stdin.write("x")
        stdout, stderr = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        expected = -signal.SIGTERM if terminate else 1 if fail else 0
        self.assertEqual(process.returncode, expected, stdout + stderr)
        # POLLHUP means the process was reaped, rather than left as a zombie.
        observer = select.poll()
        observer.register(descriptor, select.POLLHUP)
        self.assertTrue(observer.poll(0), "The orphan remains alive or unreaped")

    def test_normal_end_kills_and_reaps_a_detached_orphan(self) -> None:
        self.run_orphan()

    def test_failed_test_kills_and_reaps_a_detached_orphan(self) -> None:
        self.run_orphan(fail=True)

    def test_sigterm_to_the_runner_group_kills_and_reaps_a_detached_orphan(self) -> None:
        self.run_orphan(terminate=True)

    def test_a_running_test_sees_its_killed_orphan_reaped(self) -> None:
        self.run_orphan(reap=True)
