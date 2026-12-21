"""Check coverage after process launches, exec and fork."""

from __future__ import annotations
import os
import sys
import unittest
from scripts.test_times.coverage_overlap_test_support import (
    CoverageOverlapFixture, FAILED_EXEC_CHILD, PRELUDE, STARTUP_PRELUDE, THREAD_PRELUDE, child_script_sources,
)


class CoverageOverlapTests(CoverageOverlapFixture):
    def test_failed_launch_keeps_its_test_and_the_next_test_known(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_failed_launch.py": PRELUDE + '''
class FailedLaunch(unittest.TestCase):
    def test_a_failed_launch(self) -> None:
        with self.assertRaises(FileNotFoundError):
            subprocess.Popen([str(Path(__file__).with_name("missing-program"))])
        with self.assertRaises(FileNotFoundError):
            subprocess.Popen([str(Path(__file__).with_name("missing-program"))],
                             cwd=Path(__file__).parent)
        self.assertEqual(left(), "left")

    def test_b_next(self) -> None:
        self.assertEqual(right(), "right")
'''})
        for method in ("test_a_failed_launch", "test_b_next"):
            with self.subTest(method=method):
                row = fixture.row(method)
                self.assertEqual(row["status"], "pass")
                self.assertEqual(row["child"], "none")
                self.assertEqual(row["line_count"], 1)
                self.assertFalse(row["candidate"])

    def test_python_child_catching_failed_launch_still_reports_lines(self) -> None:
        fixture = self.run_fixture(child_script_sources("child_launch", '''
from pathlib import Path
import subprocess
from product import right

try:
    subprocess.Popen([str(Path(__file__).with_name("missing-program"))])
except FileNotFoundError:
    print(right())
''', '''
class FailedChildLaunch(unittest.TestCase):
    def test_a_child(self) -> None:
        child = run_child()
        self.assertEqual(child.stdout.strip(), "right")

    def test_b_parent(self) -> None:
        self.assertEqual(right(), "right")
'''))
        child = fixture.row("test_a_child")
        parent = fixture.row("test_b_parent")
        self.assertEqual(child["status"], "pass")
        self.assertEqual(child["child"], "none")
        self.assertFalse(child["candidate"])
        self.assertTrue(parent["candidate"])
        self.assertEqual(parent["covered_by"], [child["id"]])

    def test_caught_failed_exec_keeps_the_runner_collecting(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_failed_exec.py": PRELUDE + '''
class FailedExec(unittest.TestCase):
    def test_a_failed_exec(self) -> None:
        missing = str(Path(__file__).with_name("missing-program"))
        with self.assertRaises(FileNotFoundError):
            os.execv(missing, [missing])
        self.assertEqual((left(), right()), ("left", "right"))

    def test_b_after(self) -> None:
        self.assertEqual(right(), "right")
'''})
        failed = fixture.row("test_a_failed_exec")
        after = fixture.row("test_b_after")
        self.assertEqual(failed["status"], "pass")
        self.assertEqual(failed["child"], "none")
        self.assertEqual(failed["line_count"], 2)
        self.assertFalse(failed["candidate"])
        self.assertEqual(after["status"], "pass")
        self.assertEqual(after["child"], "none")
        self.assertTrue(after["candidate"])
        self.assertEqual(after["covered_by"], [failed["id"]])

    def test_failed_exec_child_final_report_keeps_lines_after_the_snapshot(self) -> None:
        fixture = self.run_fixture(child_script_sources("failed_exec_child", FAILED_EXEC_CHILD, '''
class FailedExecChild(unittest.TestCase):
    def test_a_child(self) -> None:
        child = run_child()
        self.assertEqual(child.stdout.splitlines(), ["left", "right"])

    def test_b_parent(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))
'''))
        child = fixture.row("test_a_child")
        parent = fixture.row("test_b_parent")
        self.assertEqual(child["status"], "pass")
        self.assertEqual(child["child"], "none")
        self.assertFalse(child["candidate"])
        self.assertEqual(parent["line_count"], 2)
        self.assertTrue(parent["candidate"])
        self.assertEqual(parent["covered_by"], [child["id"]])

    def test_snapshot_without_a_final_report_cannot_cover_another_test(self) -> None:
        fixture = self.run_fixture(child_script_sources("snapshot_child", FAILED_EXEC_CHILD + "os._exit(0)\n", '''
class SnapshotChild(unittest.TestCase):
    def test_a_child(self) -> None:
        child = run_child()
        self.assertEqual(child.stdout.splitlines(), ["left", "right"])

    def test_b_parent(self) -> None:
        self.assertEqual(left(), "left")
'''))
        child = fixture.row("test_a_child")
        parent = fixture.row("test_b_parent")
        self.assertEqual(child["status"], "pass")
        self.assertEqual(child["child"], "unknown: 1 python children, 0 reported")
        self.assertFalse(child["candidate"])
        self.assertEqual(parent["child"], "none")
        self.assertFalse(parent["candidate"])

    def test_successful_exec_keeps_lines_from_both_collector_instances(self) -> None:
        fixture = self.run_fixture(child_script_sources("transition_child", '''
import os
import sys
from product import left

print(left(), flush=True)
os.execv(sys.executable, [sys.executable, "-c", "from product import right; print(right())"])
''', '''
class TransitionChild(unittest.TestCase):
    def test_a_child(self) -> None:
        child = run_child()
        self.assertEqual(child.stdout.splitlines(), ["left", "right"])

    def test_b_parent(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))
'''))
        child = fixture.row("test_a_child")
        parent = fixture.row("test_b_parent")
        self.assertEqual(child["child"], "none")
        self.assertFalse(child["candidate"])
        self.assertTrue(parent["candidate"])
        self.assertEqual(parent["covered_by"], [child["id"]])

    @unittest.skipUnless(hasattr(os, "fork"), "The fixture needs os.fork")
    def test_python_exec_from_a_worker_fork_keeps_shared_ownership(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_worker_exec.py": PRELUDE + THREAD_PRELUDE + '''
class WorkerExec(unittest.TestCase):
    release = threading.Event()
    statuses: list[int] = []
    worker: threading.Thread

    @classmethod
    def work(cls) -> None:
        require_event(cls.release)
        child = os.fork()
        if child == 0:
            os.chdir(Path(__file__).parent)
            os.execv(sys.executable, [sys.executable, "-c", "from product import right; right()"])
            os._exit(1)
        cls.statuses.append(os.waitpid(child, 0)[1])

    @classmethod
    def setUpClass(cls) -> None:
        cls.worker = threading.Thread(target=cls.work)
        cls.worker.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.release.set()
        join_thread(cls.worker)

    def test_a_worker_exec(self) -> None:
        self.assertEqual(left(), "left")
        self.release.set()
        join_thread(self.worker)
        self.assertEqual(self.statuses, [0])

    def test_b_parent(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))
'''})
        shared = fixture.row("test_a_worker_exec")
        parent = fixture.row("test_b_parent")
        self.assertEqual(shared["status"], "pass")
        self.assertIn("shared thread", shared["child"])
        self.assertEqual(shared["line_count"], 1)
        self.assertFalse(shared["candidate"])
        self.assertEqual(parent["child"], "none")
        self.assertFalse(parent["candidate"])

    def test_consecutive_failed_execs_leave_no_launch_or_cause(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_repeated_exec.py": PRELUDE + '''
class RepeatedExec(unittest.TestCase):
    def test_a_failures(self) -> None:
        missing = str(Path(__file__).with_name("missing-program"))
        with self.assertRaises(FileNotFoundError):
            os.execv(missing, [missing])
        with self.assertRaises(FileNotFoundError):
            os.execv(missing, [missing])
        self.assertEqual((left(), right()), ("left", "right"))

    def test_b_after(self) -> None:
        self.assertEqual(right(), "right")
'''})
        failed = fixture.row("test_a_failures")
        after = fixture.row("test_b_after")
        self.assertEqual(failed["status"], "pass")
        self.assertEqual(failed["child"], "none")
        self.assertEqual(failed["line_count"], 2)
        self.assertFalse(failed["candidate"])
        self.assertEqual(after["child"], "none")
        self.assertTrue(after["candidate"])
        self.assertEqual(after["covered_by"], [failed["id"]])

    def test_runner_failed_exec_writes_no_child_report_or_cause(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_runner_report.py": PRELUDE + '''
class RunnerReport(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["sh", "-c", "true"], check=True)

    def test_a_failed_exec(self) -> None:
        directory = Path(os.environ["NATEST_COVERAGE_DIR"])
        before = sorted(directory.glob("*.json"))
        missing = str(Path(__file__).with_name("missing-program"))
        with self.assertRaises(FileNotFoundError):
            os.execv(missing, [missing])
        self.assertEqual(left(), "left")
        self.assertEqual(sorted(directory.glob("*.json")), before)

    def test_b_after(self) -> None:
        self.assertEqual(right(), "right")
'''})
        for method in ("test_a_failed_exec", "test_b_after"):
            with self.subTest(method=method):
                row = fixture.row(method)
                self.assertEqual(row["status"], "pass")
                self.assertEqual(row["child"], "none")
                self.assertEqual(row["line_count"], 1)
                self.assertFalse(row["candidate"])

    def test_stopped_collector_does_not_change_launch_environment(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_stopped.py": PRELUDE + '''
import atexit
import json

def launch_after_collection() -> None:
    launches: list[list[object]] = []
    for explicit in (True, False):
        os.environ.pop("NATEST_COVERAGE_LAUNCH", None)
        environment = dict(os.environ) if explicit else None
        with subprocess.Popen(
                [sys.executable, "-c", "import json, os; "
                 "print(json.dumps(os.environ.get('NATEST_COVERAGE_LAUNCH')))"],
                env=environment, stdout=subprocess.PIPE, text=True) as child:
            output = child.communicate(timeout=10)[0]
            if child.returncode != 0:
                raise AssertionError("The child failed after collection")
        changed = "NATEST_COVERAGE_LAUNCH" in (environment if environment is not None else os.environ)
        launches.append([json.loads(output), changed])
    print("Stopped launches: " + json.dumps(launches))

atexit.register(launch_after_collection)

class Stopped(unittest.TestCase):
    def test_run(self) -> None:
        self.assertEqual(left(), "left")
'''})
        self.assertEqual(fixture.row("test_run")["status"], "pass")
        self.assertIn("Stopped launches: [[null, false], [null, false]]", fixture.table)

    def test_child_chains_the_next_sitecustomize(self) -> None:
        _ = self.run_fixture({
            "next/sitecustomize.py": '''
from pathlib import Path
marker = Path(__file__).with_name("marker")
_ = marker.write_text("The next startup runs", encoding="utf-8")
''',
            "scripts/fixture/test_chain.py": PRELUDE + STARTUP_PRELUDE + '''
class Chain(unittest.TestCase):
    def test_chain(self) -> None:
        following = Path(__file__).resolve().parents[2] / "next"
        for active in (True, False):
            with self.subTest(active=active):
                marker = following / "marker"
                marker.unlink(missing_ok=True)
                env = dict(os.environ)
                env["PYTHONPATH"] = os.pathsep.join(
                    [COVERAGE_CHILD, str(following), env.get("PYTHONPATH", "")])
                if not active:
                    env.pop("NATEST_COVERAGE_TEST", None)
                subprocess.run([sys.executable, "-c", "pass"], env=env, check=True)
                self.assertEqual(marker.read_text(encoding="utf-8"), "The next startup runs")
''',
        })

    @unittest.skipUnless("sitecustomize" in sys.modules, "The interpreter has no sitecustomize of its own")
    def test_child_preserves_nix_pythonpath(self) -> None:
        _ = self.run_fixture({
            "nix_extra/fixture_nix_path.py": 'VALUE = "The Nix path remains"\n',
            "scripts/fixture/test_nix.py": PRELUDE + STARTUP_PRELUDE + '''
class Nix(unittest.TestCase):
    def test_nix(self) -> None:
        extra = Path(__file__).resolve().parents[2] / "nix_extra"
        env = dict(os.environ)
        env["NIX_PYTHONPATH"] = os.pathsep.join([str(extra), env.get("NIX_PYTHONPATH", "")])
        child = subprocess.run(
            [sys.executable, "-c", "import json, sys, fixture_nix_path; "
             "print(json.dumps([fixture_nix_path.VALUE, sys.path]))"],
            env=env, text=True, capture_output=True, check=True)
        value, paths = json.loads(child.stdout)
        self.assertEqual(value, "The Nix path remains")
        self.assertIn(str(extra), paths)
''',
        })

    def test_inactive_child_startup_writes_no_coverage(self) -> None:
        _ = self.run_fixture({"scripts/fixture/test_inactive.py": PRELUDE + STARTUP_PRELUDE + '''
class Inactive(unittest.TestCase):
    def test_inactive(self) -> None:
        output = Path(__file__).resolve().parents[2] / "inactive_output"
        output.mkdir()
        env = dict(os.environ)
        env.pop("NATEST_COVERAGE_TEST", None)
        env["NATEST_COVERAGE_DIR"] = str(output)
        env["PYTHONPATH"] = os.pathsep.join([COVERAGE_CHILD, env.get("PYTHONPATH", "")])
        child = subprocess.run(
            [sys.executable, "-c", "from product import right; print(right())"],
            cwd=Path(__file__).parent, env=env, text=True, capture_output=True, check=True)
        self.assertEqual(child.stdout.strip(), "right")
        self.assertEqual(list(output.iterdir()), [])
'''})

    def test_test_support_and_outside_lines_do_not_count(self) -> None:
        fixture = self.run_fixture({
            "outside.py": 'def outside() -> str:\n    return "outside"\n',
            "scripts/fixture/fixture_test_support.py": 'def support() -> str:\n    return "support"\n',
            "scripts/fixture/test_filter.py": PRELUDE + '''
from scripts.fixture.fixture_test_support import support
from outside import outside

def helper_in_test() -> str:
    return "test"

class Filter(unittest.TestCase):
    def test_a_plain(self) -> None:
        self.assertEqual(left(), "left")

    def test_z_filtered(self) -> None:
        slow()
        self.assertEqual(left(), "left")
        self.assertEqual((support(), outside(), helper_in_test()), ("support", "outside", "test"))
''',
        })
        plain = fixture.row("test_a_plain")
        filtered = fixture.row("test_z_filtered")
        self.assertTrue(filtered["candidate"])
        self.assertEqual(filtered["line_count"], 1)
        self.assertEqual(filtered["covered_by"], [plain["id"]])

    def test_named_modules_share_one_coverage_run(self) -> None:
        fixture = self.run_fixture({
            "scripts/fixture/test_first.py": PRELUDE + '''
class First(unittest.TestCase):
    def test_first(self) -> None:
        self.assertTrue(os.environ["BUILDLOG_RESERVED_STEP"])
        self.assertIn("test_gate_pidfd", vars(sys.modules["_devtools_checkout"]))
        self.assertEqual(left(), "left")
''',
            "scripts/fixture/test_second.py": PRELUDE + '''
class Second(unittest.TestCase):
    def test_second(self) -> None:
        slow()
        self.assertEqual(left(), "left")
''',
        })
        first = fixture.row("test_first")
        second = fixture.row("test_second")
        self.assertTrue(second["candidate"])
        self.assertEqual(second["covered_by"], [first["id"]])
        self.assertFalse(first["candidate"])

    @unittest.skipUnless(hasattr(os, "fork"), "The fixture needs os.fork")
    def test_fork_marks_coverage_unknown(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_fork.py": PRELUDE + '''
class Fork(unittest.TestCase):
    def test_fork(self) -> None:
        self.assertEqual(left(), "left")
        child = os.fork()
        if child == 0:
            os._exit(0)
        self.assertEqual(os.waitpid(child, 0), (child, 0))
'''})
        row = fixture.row("test_fork")
        self.assertEqual(row["child"], "unknown: fork")
        self.assertFalse(row["candidate"])

    @unittest.skipUnless(hasattr(os, "fork"), "The fixture needs os.fork")
    def test_fork_with_python_exec_keeps_child_coverage_known(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_exec.py": PRELUDE + '''
class Exec(unittest.TestCase):
    def test_a_exec(self) -> None:
        os.chdir(Path(__file__).parent)
        child = os.fork()
        if child == 0:
            os.execl(sys.executable, sys.executable, "-c", "from product import right; right()")
        self.assertEqual(os.waitpid(child, 0), (child, 0))

    def test_z_parent(self) -> None:
        self.assertEqual(right(), "right")
'''})
        child = fixture.row("test_a_exec")
        parent = fixture.row("test_z_parent")
        self.assertEqual(child["child"], "none")
        self.assertEqual(child["line_count"], 3)
        self.assertTrue(parent["candidate"])
        self.assertEqual(parent["covered_by"], [child["id"]])


if __name__ == "__main__":
    _ = unittest.main()
