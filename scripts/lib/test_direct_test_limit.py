"""Check the direct test boundary and its requests to user systemd."""
from __future__ import annotations

import contextlib
from datetime import UTC, datetime
import io
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import unittest
from typing import cast, override
from unittest import mock

from scripts.lib import limit_stops
from scripts.lib.checkout_test_support import (STANDALONE_TEST_STARTUP, WITHOUT_GATE_ANCESTRY, copy_test_runner,
                                              direct_test_fixture_environment, run_gate_test_fixture,
                                              without_user_test_manager, write_stdlib_tool)
from scripts.lib.python_startup import runtime_test_proof, sitecustomize as startup
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture


REPO = Path(__file__).resolve().parents[2]
MODULE_RUN = REPO / "scripts/test_times/module_run.py"
CASE_LIMIT = 2
HANG_WORK = "direct test direct_case.Example.test_hang"
LIMIT_LINE = (f"stopped at the {CASE_LIMIT}-second direct test limit. "
              "Run longer tests with copies.py run and gate.py --affected --module.")
LIMIT_REQUEST = f"scope requested: {CASE_LIMIT} 2147483648"
FIXTURE_SCOPE = "claude-direct-test-" + "0" * 32 + ".scope"
CALLER_REGISTRY_PIN = "/home/worker/.claude/config/models.conf"
DIRECT_TEST_STARTUP = STANDALONE_TEST_STARTUP + """
import os

startup = sys.modules["_devtools_python_startup"]
startup._is_agent = lambda pid: False
if sys.platform == "linux":
    inherited_cgroup = startup.runtime_test_proof.process_cgroup(os.getpid())
    direct_test_unit = startup.runtime_test_proof.direct_test_unit

    def fixture_unit(cgroup: str) -> str:
        return "" if cgroup == inherited_cgroup else direct_test_unit(cgroup)

    startup.runtime_test_proof.direct_test_unit = fixture_unit
"""
LIMIT_FIXTURE = DIRECT_TEST_STARTUP + """
startup._user_test_manager_available = lambda: True
startup._adopt_direct_test_scope = lambda seconds, memory: print(f"scope requested: {seconds} {memory}", flush=True)
"""
CASE = """
import os, sys, unittest

class Example(unittest.TestCase):
    def test_short(self):
        print('pid=' + str(os.getpid()), flush=True)
        print('fixture stdout', flush=True)
        print('fixture stderr', file=sys.stderr, flush=True)

    def test_failure(self):
        self.fail('fixture failure')

    def test_inherited_registry_pin_is_clear(self):
        self.assertNotIn('MODELS_CONFIG_FILE', os.environ)

    def test_registry_pin_set_in_a_test_stays(self):
        self.assertNotIn('MODELS_CONFIG_FILE', os.environ)
        pin = os.path.join(os.environ['HOME'], 'fixture-models.conf')
        os.environ['MODELS_CONFIG_FILE'] = pin
        unittest.defaultTestLoader.loadTestsFromTestCase(unittest.TestCase)
        self.assertEqual(os.environ.get('MODELS_CONFIG_FILE'), pin)

    def test_long(self):
        print('fixture started', flush=True)
        print('fixture finished', flush=True)

    def test_child_environment(self):
        import subprocess
        child = subprocess.run([sys.executable, '-c', 'import os; from scripts.lib import conf; '
                                'print("child PYTHONPATH=" + os.environ.get("PYTHONPATH", "")); '
                                'print("child conf=" + os.path.realpath(conf.__file__))'],
                               capture_output=True, text=True, check=True)
        print(child.stdout, end='', flush=True)

    def test_hang(self):
        import time
        print('fixture started', flush=True)
        time.sleep(60)
        print('fixture finished', flush=True)
"""
TWO_CASES = """
from pathlib import Path
import unittest

class Example(unittest.TestCase):
    def test_first(self) -> None:
        Path(__file__).with_name("first-ran").touch()

    def test_second(self) -> None:
        Path(__file__).with_name("second-ran").touch()
"""
GATE_CASE = """
from direct_case import Example

def load_tests(loader, tests, pattern):
    return loader.loadTestsFromNames(("test_long", "test_inherited_registry_pin_is_clear"), Example)
"""
GATE_FIXTURE = """
import os, sys
source = os.environ.get("DEVTOOLS_GATE_PARENT_SOURCE_FD", "")
print("gate source descriptor:", bool(source), flush=True)
os.environ["PYTHONPATH"] = sys.argv[3]
os.execv(sys.argv[1], sys.argv[1:])
"""
NESTED_TEST_PROBE = """
import os, sys, unittest

queries = []

def guard(event, arguments):
    if event == "subprocess.Popen" and sys.argv[2] == "direct":
        program, command, _, _ = arguments
        if program == "busctl" and command[-2:] == ["RuntimeMaxUSec", "KillSignal"]:
            queries.append(command)
            return
    # The write guard reads the session root and the notes folder here: this child has no inherited value.
    if event == "open" and str(arguments[0]).endswith(("/config/build_folders.conf", "/config/accounts.conf")):
        return
    if event == "subprocess.Popen" or event == "open" and str(arguments[0]).endswith(".conf"):
        raise AssertionError(f"Unexpected setup: {event} {arguments[0]}")

sys.addaudithook(guard)
unittest.defaultTestLoader.loadTestsFromTestCase(unittest.TestCase)
assert len(queries) == int(sys.argv[2] == "direct")
assert os.environ["DEVTOOLS_TEST_MESSAGE_GUARD"] == "1"
assert os.environ["PYTHONPATH"] == sys.modules["_devtools_python_startup"].startup_pythonpath("")
assert os.environ["TMPDIR"] == sys.argv[1]
"""
NESTED_FIXTURE = """
import os, subprocess
from pathlib import Path

def run_nested(root, shim, probe, timeout, limit="gate"):
    environment = {name: os.environ[name] for name in (
        "PATH", "HOME", "CONF_DIR", "PYTHONDONTWRITEBYTECODE", "CLAUDE_DISABLE_DATACLASS_CODE_CACHE",
        "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR")
        if name in os.environ}
    environment.update(TMPDIR=str(root), XDG_CACHE_HOME=str(root / "cache"))
    result = subprocess.run(
        [shim, "-c", probe, str(root), limit], env=environment, start_new_session=True,
        capture_output=True, text=True, check=False, timeout=timeout)
    assert result.returncode == 0, result.stdout + result.stderr
"""


class DirectTestLimitTests(unittest.TestCase):
    root: Path = Path()
    environment: dict[str, str]

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.environment = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = (self.root / "direct_case.py").write_text(CASE)
        _ = (self.root / "two_cases.py").write_text(TWO_CASES)
        self.environment = direct_test_fixture_environment(self.root, seconds=CASE_LIMIT)
        _ = write_config_fixture(self.root / "config/test_times.conf", "direct_test.memory_limit_mib=2048\n")
        self.environment["HOME"] = str(self.root / "home")
        self.environment["XDG_STATE_HOME"] = str(self.root / "state")
        # No caller has a folder in this session root, so each lock goes into TMPDIR.
        self.environment["DEVTOOLS_TEST_LIVE_SESSIONS"] = str(self.root / "sessions")
        hooks = self.root / "startup"
        hooks.mkdir()
        _ = (hooks / "sitecustomize.py").write_text(LIMIT_FIXTURE)
        self.environment["PYTHONPATH"] = startup.startup_pythonpath(str(hooks))

    def stops(self) -> list[tuple[str, float, str]]:
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.environment["XDG_STATE_HOME"]}):
            return [(line["limit"], line["value"], line["work"])
                    for line in limit_stops.read_local(datetime.min.replace(tzinfo=UTC))]

    def invoke(self, *arguments: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(arguments, cwd=cwd or self.root, env=self.environment, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=TEST_HANG_GUARD_SECS, text=True, check=False)

    def run_case(self, name: str) -> subprocess.CompletedProcess[str]:
        return self.invoke(sys.executable, "-m", "unittest", f"direct_case.Example.{name}")

    def assert_limit_before_fixture(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        expected = [LIMIT_REQUEST] if sys.platform == "linux" else []
        expected.extend(("fixture started", "fixture finished"))
        relevant = [line for line in result.stdout.splitlines()
                    if line.startswith(("scope requested:", "fixture "))]
        self.assertEqual(relevant, expected)

    def test_plain_python_requests_the_direct_limit_before_the_test(self) -> None:
        self.assert_limit_before_fixture(self.run_case("test_long"))

    @unittest.skipUnless(sys.platform == "linux", "Direct test scopes use Linux cgroups")
    def test_scope_uses_the_configured_memory_in_bytes(self) -> None:
        _ = write_config_fixture(self.root / "config/test_times.conf", "direct_test.memory_limit_mib=512\n")
        result = self.run_case("test_short")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"scope requested: {CASE_LIMIT} 536870912", result.stdout.splitlines())

    def test_unittest_clears_the_inherited_registry_pin(self) -> None:
        self.environment["MODELS_CONFIG_FILE"] = CALLER_REGISTRY_PIN
        result = self.invoke(sys.executable, "-c", """
import os, runpy, sys, unittest
assert os.environ["MODELS_CONFIG_FILE"] == sys.argv.pop(1)
runpy.run_module("unittest", run_name="__main__", alter_sys=True)
""", CALLER_REGISTRY_PIN, "direct_case.Example.test_inherited_registry_pin_is_clear")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_registry_pin_set_in_a_test_survives_later_boundary_calls(self) -> None:
        self.environment["MODELS_CONFIG_FILE"] = CALLER_REGISTRY_PIN
        result = self.run_case("test_registry_pin_set_in_a_test_stays")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def selection_checkout(self) -> Path:
        checkout = self.root / "checkout"
        copy_test_runner(checkout)
        berth = checkout / "scripts/berth/tests"
        berth.mkdir(parents=True)
        _ = (berth / "test_two_cases.py").write_text(TWO_CASES)
        _ = (berth / "check_installed_hooks.py").write_text(TWO_CASES)
        return checkout

    def test_successive_single_selections_refuse_the_second_case(self) -> None:
        checkout = self.selection_checkout()
        result = self.invoke(sys.executable, "-c", """
import unittest
from scripts.berth.tests.test_two_cases import Example
runner = unittest.TextTestRunner()
assert runner.run(Example("test_first")).wasSuccessful()
runner.run(Example("test_second"))
""", cwd=checkout)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(result.stderr.endswith(startup.MULTI_TEST_REFUSAL + "\n"), result.stderr)
        self.assertTrue((checkout / "scripts/berth/tests/first-ran").exists())
        self.assertFalse((checkout / "scripts/berth/tests/second-ran").exists())

    @unittest.skipUnless(sys.platform == "linux", "The launcher identity uses the Linux process table")
    def test_one_command_refuses_the_second_process_and_a_new_command_passes(self) -> None:
        checkout = self.selection_checkout()
        _ = (self.root / "startup/sitecustomize.py").write_text(
            LIMIT_FIXTURE + f"startup._is_agent = lambda pid: pid == {os.getpid()}\n")
        first = "scripts.berth.tests.test_two_cases.Example.test_first"
        second = "scripts.berth.tests.test_two_cases.Example.test_second"
        result = self.invoke("sh", "-c", '"$1" -m unittest "$2" && "$1" -m unittest "$3"; exit $?',
                             "command", sys.executable, first, second, cwd=checkout)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(result.stderr.endswith(startup.MULTI_TEST_REFUSAL + "\n"), result.stderr)
        marker = checkout / "scripts/berth/tests/second-ran"
        self.assertTrue((marker.parent / "first-ran").exists())
        self.assertFalse(marker.exists())
        fresh = self.invoke(sys.executable, "-m", "unittest", second, cwd=checkout)
        self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
        self.assertTrue(marker.exists())

    def test_a_direct_test_keeps_its_lock_in_the_folder_of_its_session(self) -> None:
        sessions = self.root / "sessions"
        (sessions / ".id").mkdir(parents=True)
        for caller, name in (("CODEX_THREAD_ID", "worker"), ("CLAUDE_CODE_SESSION_ID", "verify")):
            with self.subTest(caller=caller):
                (sessions / name).mkdir()
                (sessions / ".id" / f"{name}-session").symlink_to(name)
                self.environment |= {"CODEX_THREAD_ID": "", caller: f"{name}-session"}
                result = self.run_case("test_short")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual({path.name for path in (sessions / name / "direct-test").iterdir()},
                                 {"CACHEDIR.TAG", "lock"})

    def test_a_held_lock_refuses_the_second_claim_and_adds_no_file(self) -> None:
        folder = self.root / "direct-test"
        with mock.patch.object(startup, "_agent_command", return_value=None):
            for _ in range(2):
                held = startup._claim_direct_test(str(folder))  # pyright: ignore[reportPrivateUsage]
                try:
                    with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                        _ = startup._claim_direct_test(str(folder))  # pyright: ignore[reportPrivateUsage]
                finally:
                    os.close(held)
                self.assertEqual({path.name for path in folder.iterdir()}, {"CACHEDIR.TAG", "lock"})

    def holding_test(self) -> subprocess.Popen[str]:
        _ = (self.root / "holder.py").write_text("""
import os, sys, unittest
class Holder(unittest.TestCase):
    def test_hold(self):
        print(os.environ["DEVTOOLS_TEST_RUN_FOLDER"], flush=True)
        sys.stdin.read(1)
""")
        child = subprocess.Popen([sys.executable, "-m", "unittest", "holder"], cwd=self.root, env=self.environment,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop_holder, child)
        assert child.stdout is not None
        self.assertTrue(select.select([child.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
        line = cast(str, child.stdout.readline()).strip()
        folder = cast(str, child.stdout.readline()).strip() if line == LIMIT_REQUEST else line
        self.assertTrue(folder)
        self.environment["DEVTOOLS_TEST_RUN_FOLDER"] = folder
        return child

    def stop_holder(self, child: subprocess.Popen[str]) -> None:
        if child.poll() is None:
            child.kill()
            _ = child.communicate(timeout=TEST_HANG_GUARD_SECS)

    def test_parallel_direct_runs_refuse_the_second_until_sigkill(self) -> None:
        checkout = self.selection_checkout()
        self.environment["UNIT_DETACHED_RUN"] = "1"
        child = self.holding_test()
        command = (sys.executable, "-m", "unittest", "scripts.berth.tests.test_two_cases.Example.test_first")
        result = self.invoke(*command, cwd=checkout)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr, startup.MULTI_TEST_REFUSAL + "\n")
        marker = checkout / "scripts/berth/tests/first-ran"
        self.assertFalse(marker.exists())
        self.stop_holder(child)
        self.assertEqual(child.returncode, -signal.SIGKILL)
        fresh = self.invoke(*command, cwd=checkout)
        self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
        self.assertTrue(marker.exists())

    def test_another_callers_held_folder_does_not_exempt_a_suite(self) -> None:
        checkout = self.selection_checkout()
        self.environment["CODEX_THREAD_ID"] = "holder"
        _ = self.holding_test()
        self.environment["CODEX_THREAD_ID"] = "sibling"
        single = self.run_case("test_short")
        self.assertEqual(single.returncode, 0, single.stdout + single.stderr)
        result = self.invoke(sys.executable, "-m", "unittest", "scripts.berth.tests.test_two_cases", cwd=checkout)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr, startup.MULTI_TEST_REFUSAL + "\n")
        self.assertFalse((checkout / "scripts/berth/tests/first-ran").exists())

    def test_a_second_selection_still_checks_its_count(self) -> None:
        checkout = self.selection_checkout()
        first = checkout / "scripts/berth/tests/first-ran"
        second = checkout / "scripts/berth/tests/second-ran"
        selections = ("unittest.defaultTestLoader.loadTestsFromTestCase(Example)",
                      "unittest.TestSuite(unittest.FunctionTestCase(getattr(Example(name), name))"
                      + " for name in ('test_first', 'test_second'))")
        for selection in selections:
            with self.subTest(selection=selection):
                result = self.invoke(sys.executable, "-c", f"""
import unittest
from scripts.berth.tests.test_two_cases import Example

runner = unittest.TextTestRunner()
assert runner.run(Example("test_first")).wasSuccessful()
runner.run({selection})
""", cwd=checkout)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertTrue(result.stderr.endswith(startup.MULTI_TEST_REFUSAL + "\n"), result.stderr)
                self.assertTrue(first.exists())
                self.assertFalse(second.exists())
                first.unlink()

    def test_direct_selection_allows_the_installed_hook_check(self) -> None:
        checkout = self.selection_checkout()
        result = self.invoke(sys.executable, "-m", "unittest", "scripts.berth.tests.check_installed_hooks", cwd=checkout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((checkout / "scripts/berth/tests/first-ran").exists())
        self.assertTrue((checkout / "scripts/berth/tests/second-ran").exists())

    def test_one_direct_test_can_start_a_child_with_three_cases(self) -> None:
        checkout = self.selection_checkout()
        folder = checkout / "scripts/berth/tests"
        _ = (folder / "test_two_cases.py").write_text(TWO_CASES + """
    def test_third(self) -> None:
        Path(__file__).with_name("third-ran").touch()
""")
        startup_hook = self.root / "startup/sitecustomize.py"
        for platform in dict.fromkeys((sys.platform, "darwin")):
            with self.subTest(platform=platform):
                _ = startup_hook.write_text(LIMIT_FIXTURE + f"""
from types import SimpleNamespace
from scripts.lib import build_folders, removal_guard
build_folders.sys = removal_guard.sys = SimpleNamespace(**vars(sys))
sys.platform = {platform!r}
""")
                result = self.invoke(sys.executable, "-c", f"""
import os, subprocess, sys, unittest

def child() -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "unittest", "scripts.berth.tests.test_two_cases"],
        cwd=sys.argv[1], env={{**os.environ, "TMPDIR": sys.argv[2]}},
        capture_output=True, text=True, timeout={TEST_HANG_GUARD_SECS!r})

class Parent(unittest.TestCase):
    def test_child(self) -> None:
        result = child()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 3 tests", result.stderr)

suite = unittest.defaultTestLoader.loadTestsFromTestCase(Parent)
before = child()
assert before.returncode == 1 and before.stderr == {startup.MULTI_TEST_REFUSAL + "\n"!r}, before
raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
""", str(checkout), str(self.root), cwd=REPO)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                for name in ("first-ran", "second-ran", "third-ran"):
                    marker = folder / name
                    self.assertTrue(marker.exists())
                    marker.unlink()

    @unittest.skipUnless(sys.platform == "linux", "Direct test scopes use Linux systemd")
    def test_forked_child_can_use_the_parent_scope_exemption(self) -> None:
        checkout = self.selection_checkout()
        result = self.invoke(sys.executable, "-c", f"""
import os, sys, unittest
from unittest.mock import patch
from scripts.berth.tests.test_two_cases import Example

startup = sys.modules["_devtools_python_startup"]
runner = unittest.TextTestRunner()
assert runner.run(Example("test_first")).wasSuccessful()
startup.runtime_test_proof.process_cgroup = lambda pid: "/fixture/{FIXTURE_SCOPE}"
# The parent now runs in its own direct test scope, which enforces the deadline.
startup.runtime_test_proof._direct_test_scope_enforces_deadline = lambda unit: unit == "{FIXTURE_SCOPE}"
child = os.fork()
if child == 0:
    with patch.object(startup, "_begin_direct_test", side_effect=AssertionError("scope restarted")):
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Example)
        raise SystemExit(not runner.run(suite).wasSuccessful())
_, status = os.waitpid(child, 0)
raise SystemExit(os.waitstatus_to_exitcode(status))
""", cwd=checkout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines().count(LIMIT_REQUEST), 1)
        self.assertTrue((checkout / "scripts/berth/tests/second-ran").exists())

    def test_direct_module_refuses_two_tests_and_cleans_up_the_limit(self) -> None:
        checkout = self.selection_checkout()
        result = self.invoke(sys.executable, "-m", "unittest", "scripts.berth.tests.test_two_cases", cwd=checkout)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, startup.MULTI_TEST_REFUSAL + "\n")
        if sys.platform == "linux":
            self.assertIn(LIMIT_REQUEST, result.stdout)
        self.assertEqual(list((self.root / "test-runs").glob("*")), [])
        self.assertFalse((checkout / "scripts/berth/tests/first-ran").exists())
        self.assertFalse((checkout / "scripts/berth/tests/second-ran").exists())

    def test_direct_selection_refuses_two_tests_loaded_through_checkout_alias(self) -> None:
        checkout = self.selection_checkout()
        alias = self.root / "alias"
        alias.symlink_to(checkout, target_is_directory=True)
        result = self.invoke(sys.executable, "-c", """
import importlib.util
import sys
import unittest

spec = importlib.util.spec_from_file_location("alias_tests", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromModule(module))
""", str(alias / "scripts/berth/tests/test_two_cases.py"), cwd=checkout)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr, startup.MULTI_TEST_REFUSAL + "\n")
        self.assertFalse((checkout / "scripts/berth/tests/first-ran").exists())
        self.assertFalse((checkout / "scripts/berth/tests/second-ran").exists())

    def test_direct_run_accepts_one_named_test_from_a_module_with_two(self) -> None:
        checkout = self.selection_checkout()
        result = self.invoke(sys.executable, "-m", "unittest", "scripts.berth.tests.test_two_cases.Example.test_second",
                             cwd=checkout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((checkout / "scripts/berth/tests/first-ran").exists())
        self.assertTrue((checkout / "scripts/berth/tests/second-ran").exists())

    def test_verified_gate_runs_both_tests(self) -> None:
        case = self.root / "two_cases.py"
        manager_query = self.root / "manager-query"
        write_stdlib_tool(self.root / "busctl",
                          f"from pathlib import Path\nPath({str(manager_query)!r}).touch()\nraise SystemExit(1)\n")
        self.environment["PATH"] = os.pathsep.join((str(self.root), self.environment["PATH"]))
        self.environment["PYTHONPATH"] = startup.startup_pythonpath(str(self.root))
        result = run_gate_test_fixture(
            case, [str(REPO / "scripts/lib/py"), str(MODULE_RUN), str(self.root), case.name], self.environment)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse(manager_query.exists())
        self.assertTrue((self.root / "first-ran").exists())
        self.assertTrue((self.root / "second-ran").exists())

    @unittest.skipUnless(sys.platform == "linux", "Direct test scopes use Linux systemd")
    def test_direct_scope_child_runs_both_tests(self) -> None:
        properties = f"t {CASE_LIMIT * 1_000_000}\ni {signal.SIGKILL.value}\n"
        write_stdlib_tool(self.root / "busctl", f"print({properties!r}, end='')\n")
        self.environment["PATH"] = os.pathsep.join((str(self.root), self.environment["PATH"]))
        probe = WITHOUT_GATE_ANCESTRY + f"""
import runpy
sys.modules["_devtools_python_startup"].runtime_test_proof.process_cgroup = lambda pid: "/fixture/{FIXTURE_SCOPE}"
runpy.run_module("unittest", run_name="__main__", alter_sys=True)
"""
        fixture = self.root / "parent_case.py"
        _ = fixture.write_text(f"""
import os, subprocess, sys, unittest

class Parent(unittest.TestCase):
    def test_child(self) -> None:
        environment = {{**os.environ, "PYTHONPATH": {startup.startup_pythonpath("")!r}}}
        subprocess.run([sys.executable, "-c", {probe!r}, "two_cases"], env=environment,
                       check=True, timeout={TEST_HANG_GUARD_SECS!r})
""")
        result = self.invoke(sys.executable, "-m", "unittest", "parent_case.Parent.test_child")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines().count(LIMIT_REQUEST), 1)
        self.assertTrue((self.root / "first-ran").exists())
        self.assertTrue((self.root / "second-ran").exists())

    def test_no_user_manager_runs_the_test_in_a_private_folder(self) -> None:
        self.environment = without_user_test_manager(self.root, self.environment)
        self.environment["PYTHONPATH"] = startup.startup_pythonpath("")
        result = self.invoke(sys.executable, "-c", DIRECT_TEST_STARTUP + """
import os, unittest
case = unittest.defaultTestLoader.loadTestsFromName("direct_case.Example.test_short")
assert unittest.TextTestRunner().run(case).wasSuccessful()
print("folder=" + os.environ["TMPDIR"])
""")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        folder = Path(result.stdout.splitlines()[-1].removeprefix("folder="))
        self.assertIn("fixture stdout\n", result.stdout)
        self.assertEqual(self.stops(), [])
        self.assertEqual(folder.parent, self.root / "test-runs")
        self.assertFalse(folder.exists())

    @unittest.skipUnless(sys.platform == "linux", "Direct test limits use Linux process records")
    def test_child_with_inherited_scope_starts_its_own_watchdog(self) -> None:
        from scripts.lib import testing_folders

        checkout = self.selection_checkout()
        self.environment = without_user_test_manager(self.root, self.environment)
        _ = (self.root / "startup/sitecustomize.py").write_text(DIRECT_TEST_STARTUP + f"""
def report_watchdog(event: str, arguments: tuple[object, ...]) -> None:
    if event != "os.posix_spawn":
        return
    command = arguments[1]
    if isinstance(command, list) and command[-3:-1] == ["watchdog", {str(CASE_LIMIT)!r}]:
        print("child watchdog started", flush=True)

sys.addaudithook(report_watchdog)
""")
        with mock.patch.dict(os.environ, self.environment), testing_folders.test_run_folder() as folder:
            self.environment[testing_folders.RUN_FOLDER_ENV] = str(folder)
            result = self.invoke(sys.executable, "-m", "unittest", "scripts.berth.tests.test_two_cases", cwd=checkout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "child watchdog started\n")
        self.assertIn("Ran 2 tests", result.stderr)

    @unittest.skipUnless(sys.platform == "linux", "Direct test limits use Linux process records")
    def test_no_user_manager_stops_a_long_test_at_the_direct_limit(self) -> None:
        self.environment = without_user_test_manager(self.root, self.environment)
        self.environment["PYTHONPATH"] = startup.startup_pythonpath("")
        for writable in (True, False):
            with self.subTest(writable=writable):
                if not writable:
                    self.environment["XDG_STATE_HOME"] = str(self.root / "direct_case.py")
                result = self.invoke(sys.executable, "-c", DIRECT_TEST_STARTUP + """
import sys, unittest
case = unittest.defaultTestLoader.loadTestsFromName(sys.argv[1])
unittest.TextTestRunner().run(case)
""", "direct_case.Example.test_hang")
                self.assertEqual(result.returncode, -signal.SIGKILL.value, result.stdout + result.stderr)
                self.assertIn("fixture started\n", result.stdout)
                self.assertNotIn("fixture finished", result.stdout)
                self.assertIn(LIMIT_LINE, result.stderr)
                if writable:
                    self.assertEqual(self.stops(), [("test_times.conf direct_test.time_limit_seconds", CASE_LIMIT, HANG_WORK)])
                else:
                    self.assertEqual(result.stderr.count("limit stop not recorded:"), 1)

    @unittest.skipUnless(sys.platform == "linux", "Direct test limits use Linux process records")
    def test_failed_manager_check_stops_before_the_test(self) -> None:
        bus = self.root / "bus"
        bus.touch()
        write_stdlib_tool(self.root / "busctl", "import sys\nprint('fixture bus refused', file=sys.stderr)\nsys.exit(1)\n")
        self.environment.update(DBUS_SESSION_BUS_ADDRESS=f"unix:path={bus}",
                                PATH=os.pathsep.join((str(self.root), self.environment["PATH"])),
                                PYTHONPATH=startup.startup_pythonpath(""))
        result = self.invoke(sys.executable, "-c", DIRECT_TEST_STARTUP + """
import unittest
case = unittest.defaultTestLoader.loadTestsFromName("direct_case.Example.test_long")
unittest.TextTestRunner().run(case)
""")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("direct test: could not check the user systemd manager: fixture bus refused", result.stderr)
        self.assertNotIn("fixture started", result.stdout)

    @unittest.skipUnless(sys.platform == "linux", "Direct test limits use Linux process records")
    @unittest.skipIf(os.geteuid() == 0, "Root can read a folder with mode 000.")
    def test_unreadable_bus_socket_stops_before_the_test(self) -> None:
        locked = self.root / "locked"
        locked.mkdir(mode=0)
        self.addCleanup(locked.chmod, 0o700)
        self.environment.update(DBUS_SESSION_BUS_ADDRESS=f"unix:path={locked / 'bus'}",
                                PYTHONPATH=startup.startup_pythonpath(""))
        result = self.invoke(sys.executable, "-c", DIRECT_TEST_STARTUP + """
import unittest
case = unittest.defaultTestLoader.loadTestsFromName("direct_case.Example.test_long")
unittest.TextTestRunner().run(case)
""")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("direct test: [Errno 13] Permission denied", result.stderr)
        self.assertNotIn("fixture started", result.stdout)

    @unittest.skipUnless(sys.platform == "linux", "Direct test scopes use Linux systemd")
    def test_scope_name_without_enforcement_cannot_bypass_the_direct_limit(self) -> None:
        for properties in (f"t {2**64 - 1}\ni {signal.SIGKILL.value}\n", f"t 90000000\ni {signal.SIGTERM.value}\n"):
            with (self.subTest(properties=properties),
                  mock.patch.object(runtime_test_proof, "_verified_gate", return_value=False),
                  mock.patch.object(runtime_test_proof, "_descends_from_gate_module", return_value=False),
                  mock.patch.object(runtime_test_proof, "process_cgroup", return_value=f"/fixture/{FIXTURE_SCOPE}"),
                  mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, properties))):
                self.assertFalse(runtime_test_proof.within_test_limit())

    @unittest.skipUnless(sys.platform == "linux", "Gate commands use Linux process records")
    def test_each_installed_gate_entry_point_is_a_gate_parent(self) -> None:
        home = self.root / "installed-home"
        production = home / ".claude/scripts/production"
        production.mkdir(parents=True)
        for name, expected in (("gate.py", True), ("targeted_test.py", False), ("merge_checkpoint.py", True),
                               ("other_tool.py", False)):
            entry = production / name
            _ = entry.write_text("import sys\nprint('ready', flush=True)\nsys.stdin.read()\n")
            with self.subTest(entry=name):
                process = subprocess.Popen([sys.executable, str(entry)], cwd=self.root,
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                try:
                    # Popen can return before Linux publishes the child's command line.
                    assert process.stdout is not None
                    readable, _, _ = select.select([process.stdout], [], [], TEST_HANG_GUARD_SECS)
                    self.assertTrue(readable, "the gate fixture did not report readiness")
                    self.assertEqual(process.stdout.readline(), b"ready\n")
                    with mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_dir=str(home))):
                        recognized = runtime_test_proof._gate_command(str(process.pid))  # pyright: ignore[reportPrivateUsage]
                    self.assertEqual(recognized, expected)
                finally:
                    _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    def test_short_direct_test_preserves_output_and_exit_status(self) -> None:
        self.environment["PYTHONWARNINGS"] = "default"
        result = self.invoke(sys.executable, "-c", """
import os, runpy
print(f"entry={os.getpid()}", flush=True)
runpy.run_module("unittest", run_name="__main__", alter_sys=True)
""", "direct_case.Example.test_short")
        stdout, stderr = result.stdout, result.stderr
        self.assertEqual(result.returncode, 0, stdout + stderr)
        entry = next(line.removeprefix("entry=") for line in stdout.splitlines() if line.startswith("entry="))
        self.assertIn(f"pid={entry}\n", stdout)
        self.assertIn("fixture stdout\n", stdout)
        self.assertIn("fixture stderr\n", stderr)
        self.assertNotIn("ResourceWarning", stderr)
        if sys.platform == "linux":
            self.assertEqual(stdout.splitlines().count(LIMIT_REQUEST), 1)
        result = self.run_case("test_failure")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("fixture failure", result.stderr)
        self.assertNotIn(LIMIT_LINE, result.stderr)

    def test_direct_test_child_keeps_no_session_hook_of_another_checkout(self) -> None:
        """A test child outside every checkout gets this checkout's hook and imports this checkout."""
        other = str(self.root / "other/scripts/lib/session_python_startup")
        self.environment["PYTHONPATH"] = os.pathsep.join((other, self.environment["PYTHONPATH"]))
        result = self.run_case("test_child_environment")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        paths = next(line for line in lines if line.startswith("child PYTHONPATH=")).removeprefix("child PYTHONPATH=")
        self.assertNotIn(other, paths.split(os.pathsep))
        self.assertEqual(os.path.realpath(paths.split(os.pathsep)[0]),
                         os.path.realpath(REPO / "scripts/lib/session_python_startup"))
        self.assertIn("child conf=" + os.path.realpath(REPO / "scripts/lib/conf.py"), lines)

    def test_live_gate_starts_its_module_without_the_direct_limit(self) -> None:
        case = self.root / "gate_case.py"
        _ = case.write_text(GATE_CASE)
        shim = str(REPO / "scripts/lib/py")
        manager_query = self.root / "manager-query"
        write_stdlib_tool(self.root / "busctl", f"from pathlib import Path\nPath({str(manager_query)!r}).touch()\n")
        environment = {**self.environment, "PYTHONPATH": startup.startup_pythonpath(""),
                       "MODELS_CONFIG_FILE": CALLER_REGISTRY_PIN,
                       "PATH": os.pathsep.join((str(self.root), self.environment["PATH"]))}
        run = run_gate_test_fixture(
            case, [shim, "-c", GATE_FIXTURE, shim, str(MODULE_RUN), str(self.root), case.name], environment)
        result = run.stdout
        self.assertEqual(run.returncode, 0, result)
        self.assertIn(f"gate source descriptor: {sys.platform == 'linux'}", result)
        self.assertIn("fixture finished", result)
        self.assertNotIn(LIMIT_LINE, result)
        self.assertFalse(manager_query.exists())
        self.assertFalse((self.root / "test-runs").exists())

    @unittest.skipUnless(sys.platform == "linux", "Gate ancestry uses Linux process records")
    def test_gate_descendant_keeps_its_environment_without_a_second_limit(self) -> None:
        case = self.root / "test_gate_child.py"
        shim = str(REPO / "scripts/lib/py")
        _ = case.write_text(NESTED_FIXTURE + f"""
import unittest
class GateChild(unittest.TestCase):
    def test_child(self):
        run_nested(Path({str(self.root)!r}), {shim!r}, {NESTED_TEST_PROBE!r}, {TEST_HANG_GUARD_SECS!r})
""")
        environment = {**self.environment, "PYTHONPATH": str(self.root)}
        result = run_gate_test_fixture(case, [shim, str(MODULE_RUN), str(self.root), case.name], environment)
        self.assertEqual(result.returncode, 0, result.stdout)

    @unittest.skipUnless(sys.platform == "linux", "Direct test scopes use Linux systemd")
    def test_direct_scope_descendant_keeps_its_environment_without_a_second_limit(self) -> None:
        shim = str(REPO / "scripts/lib/py")
        properties = f"t {CASE_LIMIT * 1_000_000}\ni {signal.SIGKILL.value}\n"
        write_stdlib_tool(self.root / "busctl", f"print({properties!r}, end='')\n")
        self.environment["PATH"] = os.pathsep.join((str(self.root), self.environment["PATH"]))
        probe = WITHOUT_GATE_ANCESTRY + f"""
startup.runtime_test_proof.process_cgroup = lambda pid: "/fixture/{FIXTURE_SCOPE}"
""" + NESTED_TEST_PROBE
        result = self.invoke(sys.executable, "-c", NESTED_FIXTURE + f"""
run_nested(Path({str(self.root)!r}), {shim!r}, {probe!r}, {TEST_HANG_GUARD_SECS!r}, "direct")
""")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_live_non_gate_parent_does_not_bypass_the_limit(self) -> None:
        self.environment["GATE_PARENT_PID"] = str(os.getpid())
        self.assert_limit_before_fixture(self.run_case("test_long"))


    def test_worker_script_starts_the_limit_at_the_runner(self) -> None:
        script = self.root / "worker.py"
        _ = script.write_text("from direct_case import Example\nfrom unittest import TextTestRunner\n"
                              + "TextTestRunner().run(Example('test_long'))\n")
        self.assert_limit_before_fixture(self.invoke(sys.executable, str(script)))

    def test_loader_starts_the_limit_before_loading_tests(self) -> None:
        _ = (self.root / "slow_loader.py").write_text(
            "print('fixture started', flush=True)\n"
            + "print('fixture finished', flush=True)\n")
        self.assert_limit_before_fixture(self.invoke(
            sys.executable, "-c", "import unittest; unittest.defaultTestLoader.loadTestsFromName('slow_loader')"))

    def test_suite_and_case_start_the_limit_without_a_runner(self) -> None:
        for expression in ("Example('test_long').run()", "unittest.TestSuite([Example('test_long')]).run(unittest.TestResult())"):
            with self.subTest(expression=expression):
                self.assert_limit_before_fixture(self.invoke(
                    sys.executable, "-c", "import unittest; from direct_case import Example; " + expression))

    def test_importing_unittest_mock_does_not_start_the_limit(self) -> None:
        result = self.invoke(sys.executable, "-c", "import unittest.mock; print('done')")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "done\n")
        self.assertFalse((self.root / "test-runs").exists())

    def test_setup_records_a_config_read_from_another_thread(self) -> None:
        log = self.root / "config-reads"
        self.environment["CONF_READ_LOG"] = str(log)
        result = self.invoke(sys.executable, "-c", """
import threading
import unittest
from unittest.mock import patch

from scripts.lib import conf, testing_folders

start_test_run = testing_folders.start_test_run

def start_with_reader():
    reader = threading.Thread(target=conf.read, args=("parallel",))
    reader.start()
    reader.join()
    start_test_run()

with patch.object(testing_folders, "start_test_run", start_with_reader):
    unittest.defaultTestLoader.loadTestsFromName("direct_case.Example.test_short")
""")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("parallel", log.read_text().splitlines() if log.exists() else [])

    def test_failed_setup_preserves_the_child_config_log(self) -> None:
        log = self.root / "config-reads"
        _ = self.environment.pop("CONF_READ_LOG", None)
        result = self.invoke(sys.executable, "-c", """
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from scripts.lib import conf, testing_folders

conf.read("before")
os.environ["CONF_READ_LOG"] = sys.argv[1]
with patch.object(testing_folders, "start_test_run", side_effect=OSError("setup failed")):
    try:
        unittest.defaultTestLoader.loadTestsFromName("direct_case.Example.test_short")
    except SystemExit as error:
        assert error.code == 1
    else:
        raise AssertionError("Setup did not fail")

subprocess.run([sys.executable, "-c", "from scripts.lib import conf; conf.read('child')"], check=True)
""", str(log))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("setup failed", result.stderr)
        self.assertEqual(log.read_text().splitlines() if log.exists() else [], ["child"])

    def test_macos_checkout_without_a_test_folder_needs_no_config_recorder(self) -> None:
        library = self.root / "scripts/lib"
        library.mkdir(parents=True)
        (library / "py").touch()
        _ = (library / "conf.py").write_text("# Configuration reader from an older checkout.\n")
        result = self.invoke(sys.executable, "-c", """
import sys
import unittest

sys.platform = "darwin"
unittest.defaultTestLoader.loadTestsFromName("direct_case.Example.test_short")
assert "scripts.lib.conf_reads" not in sys.modules
""")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_startup_only_checkout_runs_a_direct_test_without_a_config_reader(self) -> None:
        library = self.root / "scripts/lib"
        library.mkdir(parents=True)
        (library / "py").touch()
        result = self.invoke(sys.executable, "-c", """
import unittest

unittest.defaultTestLoader.loadTestsFromName("direct_case.Example.test_short")
""")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_two_startup_hooks_share_one_direct_limit(self) -> None:
        copy = self.root / "copy"
        copy_test_runner(copy)
        hook = copy / "scripts/lib/python_startup/sitecustomize.py"
        with hook.open("a") as output:
            _ = output.write("\nif __name__ == 'sitecustomize': print('copy hook', flush=True)\n")
        self.environment["PYTHONPATH"] += os.pathsep + str(self.root)
        result = self.invoke(str(copy / "scripts/lib/py"), "-c", """
import sys, unittest
from direct_case import Example
state = sys.modules["_devtools_checkout"]
print("following hooks:", sum(hasattr(hook, "start_process") for hook in getattr(state, "startup_hooks", ())), flush=True)
print("unittest boundaries:", int(unittest.__dict__.get("_devtools_test_boundary", False)), flush=True)
unittest.TextTestRunner().run(Example("test_long"))
""")
        self.assertIn("copy hook\n", result.stdout, result.stderr)
        self.assertIn("following hooks: 1\n", result.stdout, result.stderr)
        self.assertIn("unittest boundaries: 1\n", result.stdout, result.stderr)
        self.assert_limit_before_fixture(result)


    def test_direct_test_work_limits_long_arguments_and_replaces_surrogates(self) -> None:
        with mock.patch.object(sys, "argv", ["test_case.py", "case\udcff" + "x" * 1500]):
            work = startup._direct_test_work()  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(len(work), 1000)
        self.assertTrue(work.startswith("direct test test_case.py case?"))
        self.assertTrue(work.isprintable())

    def test_observer_requests_scope_deadline_and_reports_timeout(self) -> None:
        close = os.close

        def close_real_descriptor(descriptor: int) -> None:
            if descriptor != 12:
                close(descriptor)

        output, errors = io.StringIO(), io.StringIO()
        with (mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.environment["XDG_STATE_HOME"]}),
              mock.patch.object(startup, "_CGROUP_ROOT", str(self.root)),
              mock.patch.object(runtime_test_proof, "process_cgroup", return_value="/user.slice/fixture.slice/test.service"),
              mock.patch.object(startup, "_start_transient_unit") as start,
              mock.patch.object(subprocess, "run") as run,
              mock.patch("select.select", return_value=([], [], [])),
              mock.patch.object(startup, "_settle_direct_test_scope", return_value=True) as settle,
              mock.patch.object(os, "dup", return_value=12),
              mock.patch.object(os, "close", new=close_real_descriptor),
              contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors)):
            startup._observe_direct_test(os.getpid(), CASE_LIMIT, 2**31, FIXTURE_SCOPE, HANG_WORK)  # pyright: ignore[reportPrivateUsage]
        start.assert_called_once_with(FIXTURE_SCOPE, (
            ("PIDFDs", "ah", "1", "12"),
            ("Slice", "s", "fixture.slice"),
            ("RuntimeMaxUSec", "t", str(CASE_LIMIT * 1_000_000)),
            ("KillSignal", "i", str(signal.SIGKILL.value)),
            ("MemoryMax", "t", "2147483648"),
        ), (12,))
        run.assert_called_once_with(["systemctl", "--user", "start", "--", FIXTURE_SCOPE], check=True)
        settle.assert_called_once_with(FIXTURE_SCOPE)
        self.assertEqual(output.getvalue(), FIXTURE_SCOPE + "\n")
        self.assertEqual(errors.getvalue(), LIMIT_LINE + "\n")
        self.assertEqual(self.stops(), [("test_times.conf direct_test.time_limit_seconds", CASE_LIMIT, HANG_WORK)])

    def test_scope_name_carries_the_agent(self) -> None:
        token, uuid = "0" * 32, "51505394-82db-43d3-a528-136f4ee38d7a"
        for environment, agent in (({"CLAUDE_CODE_SESSION_ID": uuid}, f"session:{uuid}"),
                                   ({"CODEX_THREAD_ID": uuid, "CLAUDE_CODE_SESSION_ID": "1"}, f"codex:{uuid}"),
                                   ({"CLAUDE_CODE_SESSION_ID": "not/a session"}, ""), ({}, "")):
            with self.subTest(environment=environment), mock.patch.dict(os.environ, environment, clear=True):
                scope = runtime_test_proof.direct_test_scope(token, startup._calling_agent())  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(runtime_test_proof.direct_test_agent(scope), agent)
                self.assertEqual(runtime_test_proof.direct_test_unit("/user.slice/" + scope), scope)

    def test_clean_up_clears_a_scope_that_fails_at_the_end_of_its_stop(self) -> None:
        state = "ActiveState=deactivating"
        actions: list[str] = []

        def systemctl(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            nonlocal state
            actions.append(command[2])
            if command[2] == "stop":
                state = "ActiveState=failed"
            elif command[2] == "reset-failed":
                state = "ActiveState=inactive"
            return subprocess.CompletedProcess(command, 0, f"Result=timeout\n{state}\n")

        with mock.patch.object(subprocess, "run", side_effect=systemctl):
            self.assertTrue(startup._settle_direct_test_scope(FIXTURE_SCOPE))  # pyright: ignore[reportPrivateUsage]
        self.assertEqual((actions, state), (["stop", "show", "reset-failed"], "ActiveState=inactive"))

    def test_observer_keeps_the_lowest_memory_limits_below_the_slice(self) -> None:
        for caller, inner, expected in (("max", "max", "2147483648"),
                                        ("8589934592", "max", "2147483648"),
                                        ("1073741824", "3000000000", "1073741824"),
                                        ("1073741824", "805306368", "805306368")):
            with self.subTest(caller=caller):
                self.assert_scope_memory(caller, inner, expected)
                self.assertEqual(self.stops(), [])

    def assert_scope_memory(self, caller: str, inner: str, expected: str) -> None:
        cgroup = "/user.slice/fixture.slice/outer.scope/inner"
        limits = {
            "user.slice/fixture.slice": {"memory.max": "1000"},
            "user.slice/fixture.slice/outer.scope": {"memory.max": caller, "memory.high": "max",
                                                     "memory.swap.max": "0"},
            "user.slice/fixture.slice/outer.scope/inner": {"memory.max": inner, "memory.high": "536870912",
                                                           "memory.swap.max": "max"},
        }
        with tempfile.TemporaryDirectory() as root:
            for folder, files in limits.items():
                (Path(root) / folder).mkdir(parents=True, exist_ok=True)
                for name, value in files.items():
                    _ = (Path(root) / folder / name).write_text(value + "\n")
            with (mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.environment["XDG_STATE_HOME"]}),
                  mock.patch.object(startup, "_CGROUP_ROOT", root),
                  mock.patch.object(runtime_test_proof, "process_cgroup", return_value=cgroup),
                  mock.patch.object(startup, "_start_transient_unit") as start,
                  mock.patch.object(subprocess, "run"),
                  mock.patch("select.select", return_value=([], [], [])),
                  mock.patch.object(startup, "_settle_direct_test_scope", return_value=False),
                  mock.patch.object(os, "dup", return_value=12),
                  mock.patch.object(os, "close"),
                  contextlib.redirect_stdout(io.StringIO())):
                startup._observe_direct_test(os.getpid(), CASE_LIMIT, 2**31, FIXTURE_SCOPE, HANG_WORK)  # pyright: ignore[reportPrivateUsage]
        start.assert_called_once_with(FIXTURE_SCOPE, (
            ("PIDFDs", "ah", "1", "12"),
            ("Slice", "s", "fixture.slice"),
            ("RuntimeMaxUSec", "t", str(CASE_LIMIT * 1_000_000)),
            ("KillSignal", "i", str(signal.SIGKILL.value)),
            ("MemoryMax", "t", expected),
            ("MemoryHigh", "t", "536870912"),
            ("MemorySwapMax", "t", "0"),
        ), (12,))
