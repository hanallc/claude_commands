"""Check coverage candidates with isolated repository modules."""

from __future__ import annotations
from typing import TYPE_CHECKING
from contextlib import redirect_stderr
import fcntl
import json
import io
import os
from pathlib import Path
import signal
from typing import cast
import unittest
from unittest.mock import patch
from scripts.test_times import coverage_overlap
from scripts.test_times.coverage_overlap import TestCoverage, select_candidates
from scripts.test_times.coverage_overlap_test_support import CoverageOverlapFixture, PRELUDE, TOOL

if TYPE_CHECKING:
    from scripts.test_times.coverage_overlap import CoverageReport


class CoverageOverlapTests(CoverageOverlapFixture):
    def test_admission_refusal_reports_blocked_before_coverage_starts(self) -> None:
        from scripts.test_times import measurement_gate

        with (patch.object(measurement_gate, "measurement_place",
                           side_effect=measurement_gate.MeasurementBlocked("queue refused")),
              redirect_stderr(io.StringIO()) as stderr):
            status = coverage_overlap.main([str(TOOL.parent), Path(__file__).name])
        self.assertEqual(status, 2)
        self.assertEqual(stderr.getvalue(), "coverage overlap: BLOCKED: queue refused\n")

    def test_macos_coverage_runs_multiple_cases_without_a_local_queue(self) -> None:
        with self.fixture_command({"scripts/fixture/test_macos.py": PRELUDE + '''
class MacCoverage(unittest.TestCase):
    def test_first(self) -> None:
        self.assertEqual(sys.platform, "darwin")
        self.assertFalse(os.environ.get("BUILDLOG_RESERVED_STEP"))
        self.assertNotIn("DEVTOOLS_GATE_PARENT_SOURCE_FD", os.environ)
        self.assertEqual(left(), "left")

    def test_second(self) -> None:
        self.assertEqual(right(), "right")
'''}, macos=True) as (result, output):
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            report = cast("CoverageReport", json.loads(output.read_text(encoding="utf-8")))
            self.assertEqual([row["id"].rsplit(".", 1)[-1] for row in report["tests"]],
                             ["test_first", "test_second"])

    def test_macos_coverage_stops_its_child_on_sigterm(self) -> None:
        with self.fixture_command({"scripts/fixture/test_stop.py": PRELUDE + '''
import fcntl
import signal

class StopCoverage(unittest.TestCase):
    def test_stop(self) -> None:
        self.assertEqual(os.getsid(0), os.getpid())
        with Path(__file__).with_name("child-lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            print(os.getpid(), file=lock, flush=True)
            with open(os.devnull, "w") as quiet:
                os.dup2(quiet.fileno(), 1)
                os.dup2(quiet.fileno(), 2)
            signal.alarm(10)
            os.kill(os.getppid(), signal.SIGTERM)
            signal.pause()
'''}, macos=True) as (result, output):
            lock_path = output.parent / "scripts/fixture/child-lock"
            self.assertTrue(lock_path.exists(), result.stdout + result.stderr)
            with lock_path.open() as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.kill(int(lock.read()), signal.SIGKILL)
                    self.fail("The coverage child still owns the lock")
            self.assertEqual(result.returncode, -signal.SIGTERM, result.stdout + result.stderr)

    def test_module_import_failure_reports_one_line_without_running_tests(self) -> None:
        with self.fixture_command({
            "scripts/fixture/test_broken.py": 'raise RuntimeError("fixture import refused")\n',
            "scripts/fixture/test_not_run.py": '''
import unittest

class MustNotRun(unittest.TestCase):
    def test_execution(self) -> None:
        print("the suite ran")
        raise AssertionError("the suite must not run")
''',
        }) as fixture:
            result = fixture[0]
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr,
                             "coverage overlap: test_broken.py does not import: RuntimeError: fixture import refused\n")

    def test_repeated_lines_remain_visible_after_the_first_test(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_repeat.py": PRELUDE + '''
class Repeat(unittest.TestCase):
    def test_a_broad(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))

    def test_z_repeat(self) -> None:
        slow()
        self.assertEqual(left(), "left")
'''})
        broad = fixture.row("test_a_broad")
        repeat = fixture.row("test_z_repeat")
        self.assertEqual((broad["line_count"], repeat["line_count"]), (2, 1))
        self.assertTrue(repeat["candidate"])
        self.assertEqual(repeat["covered_by"], [broad["id"]])
        self.assertFalse(broad["candidate"])
        self.assertEqual(repeat["status"], "pass")
        self.assertGreater(repeat["seconds"], broad["seconds"])
        self.assertIn(repeat["id"], fixture.table)
        self.assertIn(broad["id"], fixture.table)

    def test_one_unique_line_prevents_a_candidate(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_unique.py": PRELUDE + '''
class Unique(unittest.TestCase):
    def test_left(self) -> None:
        self.assertEqual(left(), "left")

    def test_right(self) -> None:
        self.assertEqual(right(), "right")
'''})
        for method in ("test_left", "test_right"):
            with self.subTest(method=method):
                row = fixture.row(method)
                self.assertEqual(row["line_count"], 1)
                self.assertFalse(row["candidate"])

    def test_equal_tests_remove_only_the_slower_test(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_equal.py": PRELUDE + '''
class Equal(unittest.TestCase):
    def test_fast(self) -> None:
        self.assertEqual(left(), "left")

    def test_slow(self) -> None:
        slow()
        self.assertEqual(left(), "left")
'''})
        fast = fixture.row("test_fast")
        slow = fixture.row("test_slow")
        self.assertGreater(slow["seconds"], fast["seconds"])
        self.assertTrue(slow["candidate"])
        self.assertEqual(slow["covered_by"], [fast["id"]])
        self.assertFalse(fast["candidate"])
        self.assertEqual((fast["line_count"], slow["line_count"]), (1, 1))

    def test_kept_tests_can_cover_a_candidate_together(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_union.py": PRELUDE + '''
class Union(unittest.TestCase):
    def test_both(self) -> None:
        slow()
        self.assertEqual((left(), right()), ("left", "right"))

    def test_left(self) -> None:
        self.assertEqual(left(), "left")

    def test_right(self) -> None:
        self.assertEqual(right(), "right")
'''})
        both = fixture.row("test_both")
        left = fixture.row("test_left")
        right = fixture.row("test_right")
        self.assertTrue(both["candidate"])
        self.assertEqual(set(both["covered_by"]), {left["id"], right["id"]})
        self.assertFalse(left["candidate"])
        self.assertFalse(right["candidate"])

    def test_python_child_lines_can_cover_another_test(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_child.py": PRELUDE + '''
class Child(unittest.TestCase):
    def test_a_child(self) -> None:
        subprocess.run([sys.executable, "-c", "from product import right; right()"],
                       cwd=Path(__file__).parent, check=True)

    def test_z_parent(self) -> None:
        self.assertEqual(right(), "right")
'''})
        child = fixture.row("test_a_child")
        parent = fixture.row("test_z_parent")
        self.assertEqual(child["child"], "none")
        self.assertFalse(child["candidate"])
        self.assertEqual((child["line_count"], parent["line_count"]), (3, 1))
        self.assertTrue(parent["candidate"])
        self.assertEqual(parent["covered_by"], [child["id"]])

    def test_child_uses_and_traces_its_copy_without_exporting_checkout_roots(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_copy.py": PRELUDE + '''
import json
import tempfile
from scripts.test_times.coverage_overlap import ChildEnvironment

class Copy(unittest.TestCase):
    def test_a_child(self) -> None:
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory:
            other = Path(directory) / "other"
            (other / "scripts/lib").mkdir(parents=True)
            (other / "scripts/lib/py").write_text("# Checkout marker.\\n")
            (other / "scripts/__init__.py").write_text("")
            extra = Path(directory) / "extra"
            extra.mkdir()
            (extra / "helper.py").write_text("VALUE = 1\\n")
            original = os.environ["PYTHONPATH"]
            os.environ["PYTHONPATH"] = os.pathsep.join((str(other), str(extra), original))
            environment = ChildEnvironment(Path(os.environ["NATEST_COVERAGE_DIR"]))
            try:
                environment.start_test(self.id())
                child = subprocess.run(
                    [sys.executable, "-c", "import json, os, helper; "
                     "from scripts.fixture import product; product.right(); "
                     "print(json.dumps([product.__file__, os.environ['PYTHONPATH']]))"],
                    cwd=Path(__file__).parent, capture_output=True, text=True, check=True)
                filename, inherited = json.loads(child.stdout)
                self.assertEqual(filename, str(root / "scripts/fixture/product.py"))
                self.assertIn(str(extra), inherited.split(os.pathsep))
                self.assertNotIn(str(other), inherited.split(os.pathsep))
                self.assertNotIn(str(root), inherited.split(os.pathsep))
            finally:
                environment.restore()
                os.environ["PYTHONPATH"] = original

    def test_z_parent(self) -> None:
        self.assertEqual(right(), "right")
'''})
        child = fixture.row("test_a_child")
        parent = fixture.row("test_z_parent")
        self.assertEqual(child["child"], "none")
        self.assertEqual(parent["line_count"], 1)
        self.assertTrue(parent["candidate"])
        self.assertEqual(parent["covered_by"], [child["id"]])

    def test_isolated_python_child_cannot_cover_another_test(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_isolated.py": PRELUDE + '''
class Isolated(unittest.TestCase):
    def test_a_child(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))
        subprocess.run([sys.executable, "-I", "-c", "pass"], check=True)

    def test_z_parent(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))
'''})
        child = fixture.row("test_a_child")
        parent = fixture.row("test_z_parent")
        self.assertEqual(child["child"], "unknown: 1 python children, 0 reported")
        self.assertFalse(child["candidate"])
        self.assertFalse(parent["candidate"])
        self.assertEqual(parent["line_count"], 2)
        self.assertEqual(parent["child"], "none")

    def test_git_child_keeps_coverage_known(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_git.py": PRELUDE + '''
class Git(unittest.TestCase):
    def test_a_git(self) -> None:
        self.assertEqual(left(), "left")
        subprocess.run(["git", "--version"], stdout=subprocess.DEVNULL, check=True)

    def test_z_parent(self) -> None:
        slow()
        self.assertEqual(left(), "left")
'''})
        git = fixture.row("test_a_git")
        parent = fixture.row("test_z_parent")
        self.assertEqual(git["child"], "none")
        self.assertEqual(parent["child"], "none")
        self.assertEqual((git["line_count"], parent["line_count"]), (1, 1))
        slower, faster = sorted((git, parent), key=lambda row: (-row["seconds"], row["id"]))
        self.assertTrue(slower["candidate"])
        self.assertEqual(slower["covered_by"], [faster["id"]])
        self.assertFalse(faster["candidate"])

    def test_known_git_and_parent_coverage_selects_the_slower_test_in_both_orders(self) -> None:
        lines = frozenset({("scripts/fixture/product.py", 2)})
        for git_seconds, parent_seconds, candidate, covering in (
            (2.0, 1.0, "git", "parent"),
            (1.0, 2.0, "parent", "git"),
        ):
            with self.subTest(git_seconds=git_seconds, parent_seconds=parent_seconds):
                tests = [TestCoverage("git", "pass", git_seconds, lines, "none"),
                         TestCoverage("parent", "pass", parent_seconds, lines, "none")]
                self.assertEqual(select_candidates(tests), {candidate: [covering]})

    def test_mocked_popen_preserves_child_coverage(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_mocked_popen.py": PRELUDE + '''
from unittest import mock

class MockedPopen(unittest.TestCase):
    def test_child(self) -> None:
        launch = subprocess.Popen
        with mock.patch.object(subprocess, "Popen", side_effect=launch):
            git = subprocess.run(["git", "--version"], capture_output=True, text=True, check=True)
            self.assertTrue(git.stdout.startswith("git version "))
            child = subprocess.run(
                [sys.executable, "-c", "from product import right; print(right())"],
                cwd=Path(__file__).parent, capture_output=True, text=True, check=True)
            self.assertEqual(child.stdout.strip(), "right")
        self.assertEqual(left(), "left")
'''})
        child = fixture.row("test_child")
        self.assertEqual(child["status"], "pass")
        self.assertEqual(child["child"], "none")
        self.assertEqual(child["line_count"], 4)

    def test_shell_launch_cannot_cover_another_test(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_shell.py": PRELUDE + '''
import shlex

class Shell(unittest.TestCase):
    def test_a_shell(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))
        command = shlex.join([sys.executable, "-I", "-c", "pass"])
        subprocess.run(["sh", "-c", command], check=True)

    def test_z_parent(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))
'''})
        shell = fixture.row("test_a_shell")
        parent = fixture.row("test_z_parent")
        self.assertEqual(shell["child"], "unknown: unverified launch sh")
        self.assertFalse(shell["candidate"])
        self.assertEqual(parent["child"], "none")
        self.assertFalse(parent["candidate"])


if __name__ == "__main__":
    _ = unittest.main()
