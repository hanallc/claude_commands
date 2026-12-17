"""Check coverage ownership for threads and children that outlive a test."""

from __future__ import annotations
import os
import unittest
from scripts.test_times.coverage_overlap_test_support import (
    CoverageOverlapFixture, PRELUDE, THREAD_PRELUDE, WAITING_CHILD, WAITING_SPAWN, WAITING_THREAD,
    child_script_sources,
)


class CoverageOverlapTests(CoverageOverlapFixture):
    def test_child_outliving_its_test_marks_overlapping_tests_unknown(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_overlap.py": PRELUDE + WAITING_CHILD + '''
class Overlap(WaitingChild):
    def test_a_start(self) -> None:
        type(self).start_child()
        self.assertEqual(cast(TextIO, self.child.stdout).readline().strip(), "ready")
        self.assertEqual(left(), "left")

    def test_b_overlap(self) -> None:
        self.assertEqual(right(), "right")
        self.child.communicate(input="finish", timeout=10)
        self.assertEqual(self.child.returncode, 0)

    def test_c_after_exit(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))
'''})
        for method in ("test_a_start", "test_b_overlap"):
            with self.subTest(method=method):
                row = fixture.row(method)
                self.assertEqual(row["child"], "unknown: child outlived its test")
                self.assertFalse(row["candidate"])
        after_exit = fixture.row("test_c_after_exit")
        self.assertEqual(after_exit["child"], "none")
        self.assertFalse(after_exit["candidate"])

    def test_class_setup_child_marks_only_its_class_unknown(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_shared.py": PRELUDE + WAITING_CHILD + '''
class Shared(WaitingChild):
    @classmethod
    def setUpClass(cls) -> None:
        cls.start_child()
        if cast(TextIO, cls.child.stdout).readline().strip() != "ready":
            raise AssertionError("The shared child did not start")

    def test_a_left(self) -> None:
        self.assertEqual(left(), "left")

    def test_b_right(self) -> None:
        self.assertEqual(right(), "right")
        self.child.communicate(input="finish", timeout=10)
        self.assertEqual(self.child.returncode, 0)

class Unshared(unittest.TestCase):
    def test_z_unshared(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))
'''})
        for method in ("test_a_left", "test_b_right"):
            with self.subTest(method=method):
                row = fixture.row(method)
                self.assertEqual(row["child"], "unknown: shared child")
                self.assertFalse(row["candidate"])
        unshared = fixture.row("test_z_unshared")
        self.assertEqual(unshared["child"], "none")
        self.assertFalse(unshared["candidate"])

    def test_completed_class_setup_children_keep_tests_known(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_completed_setup.py": PRELUDE + '''
class Completed(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["git", "--version"], stdout=subprocess.DEVNULL, check=True)
        subprocess.run([sys.executable, "-c", "from product import right; right()"],
                       cwd=Path(__file__).parent, check=True)

    def test_left(self) -> None:
        self.assertEqual(left(), "left")

    def test_right(self) -> None:
        self.assertEqual(right(), "right")
'''})
        for method in ("test_left", "test_right"):
            with self.subTest(method=method):
                row = fixture.row(method)
                self.assertEqual(row["child"], "none")
                self.assertEqual(row["line_count"], 1)
                self.assertFalse(row["candidate"])

    def test_setup_python_without_report_marks_only_live_tests_unknown(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_setup_missing.py": PRELUDE + WAITING_CHILD + '''
class SetupMissing(WaitingChild):
    report_coverage = False

    @classmethod
    def setUpClass(cls) -> None:
        cls.start_child()
        if cast(TextIO, cls.child.stdout).readline().strip() != "ready":
            raise AssertionError("The shared child did not start")

    def test_a_live(self) -> None:
        self.assertEqual(left(), "left")

    def test_b_finish(self) -> None:
        self.child.communicate(input="finish", timeout=10)
        self.assertEqual(self.child.returncode, 0)
        self.assertEqual(right(), "right")

    def test_c_after(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))
'''})
        for method in ("test_a_live", "test_b_finish"):
            with self.subTest(method=method):
                row = fixture.row(method)
                self.assertEqual(row["status"], "pass")
                self.assertEqual(row["child"], "unknown: shared child")
                self.assertFalse(row["candidate"])
        after = fixture.row("test_c_after")
        self.assertEqual(after["child"], "none")
        self.assertEqual(after["line_count"], 2)
        self.assertFalse(after["candidate"])

    def test_owned_child_exit_between_tests_keeps_the_next_test_known(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_between.py": PRELUDE + WAITING_CHILD + '''
class AOwner(WaitingChild):
    def test_a_start(self) -> None:
        type(self).start_child()
        self.assertEqual(cast(TextIO, self.child.stdout).readline().strip(), "ready")
        self.assertEqual(left(), "left")

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.child.communicate(input="finish", timeout=10)
            if cls.child.returncode != 0:
                raise AssertionError("The child failed between tests")
        finally:
            super().tearDownClass()

class BAfter(unittest.TestCase):
    def test_b_after(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))
'''})
        owner = fixture.row("test_a_start")
        after = fixture.row("test_b_after")
        self.assertEqual(owner["child"], "unknown: child outlived its test")
        self.assertFalse(owner["candidate"])
        self.assertEqual(after["child"], "none")
        self.assertEqual(after["line_count"], 2)
        self.assertFalse(after["candidate"])

    def test_thread_from_an_earlier_test_cannot_give_lines_to_a_later_test(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_thread_owner.py": PRELUDE + WAITING_THREAD + '''
class ThreadOwner(WaitingThread):
    def test_a_start(self) -> None:
        type(self).start_thread()
        self.assertEqual(left(), "left")

    def test_b_shared(self) -> None:
        self.assertEqual(left(), "left")
        self.release.set()
        join_thread(self.worker)
        self.assertEqual(self.values, ["right"])

    def test_c_after(self) -> None:
        self.assertEqual(right(), "right")
'''})
        owner = fixture.row("test_a_start")
        shared = fixture.row("test_b_shared")
        after = fixture.row("test_c_after")
        self.assertEqual(owner["child"], "unknown: thread outlived its test")
        self.assertEqual(shared["child"], "unknown: shared thread")
        self.assertEqual((owner["line_count"], shared["line_count"], after["line_count"]), (1, 1, 1))
        for row in (owner, shared, after):
            self.assertFalse(row["candidate"])
        self.assertEqual(after["child"], "none")

    def test_shared_thread_is_seen_after_the_runner_runs_the_same_line(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_thread_line.py": PRELUDE + WAITING_THREAD + '''
class SameLine(WaitingThread):
    @classmethod
    def setUpClass(cls) -> None:
        cls.start_thread()

    def test_a_same_line(self) -> None:
        self.assertEqual(right(), "right")
        self.release.set()
        join_thread(self.worker)
        self.assertEqual(self.values, ["right"])

    def test_b_after(self) -> None:
        self.assertEqual(left(), "left")
'''})
        shared = fixture.row("test_a_same_line")
        self.assertEqual(shared["child"], "unknown: shared thread")
        self.assertEqual(shared["line_count"], 1)
        self.assertFalse(shared["candidate"])
        self.assertEqual(fixture.row("test_b_after")["child"], "none")

    def test_child_launched_by_a_setup_thread_has_no_test_owner(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_thread_child.py": PRELUDE + THREAD_PRELUDE + '''
class ThreadChild(unittest.TestCase):
    start = threading.Event()
    running = threading.Event()
    finish = threading.Event()
    values: list[str] = []
    worker: threading.Thread

    @classmethod
    def work(cls) -> None:
        require_event(cls.start)
        with subprocess.Popen(
                [sys.executable, "-c", "from product import right; "
                 "import sys; print('ready', flush=True); sys.stdin.read(); print(right())"],
                cwd=Path(__file__).parent, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, text=True) as child:
            if child.stdout is None or child.stdout.readline().strip() != "ready":
                raise AssertionError("The worker child did not start")
            cls.running.set()
            require_event(cls.finish)
            output = child.communicate(input="finish", timeout=10)[0]
            if child.returncode != 0:
                raise AssertionError("The worker child failed")
            cls.values.append(output.strip())

    @classmethod
    def setUpClass(cls) -> None:
        cls.worker = threading.Thread(target=cls.work)
        cls.worker.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.start.set()
        cls.finish.set()
        join_thread(cls.worker)

    def test_a_thread_child(self) -> None:
        self.start.set()
        require_event(self.running)
        self.assertEqual(left(), "left")
        self.finish.set()
        join_thread(self.worker)
        self.assertEqual(self.values, ["right"])

    def test_b_parent(self) -> None:
        self.assertEqual(right(), "right")
'''})
        shared = fixture.row("test_a_thread_child")
        parent = fixture.row("test_b_parent")
        self.assertEqual(shared["child"], "unknown: shared thread")
        self.assertEqual(shared["line_count"], 1)
        self.assertFalse(shared["candidate"])
        self.assertEqual(parent["child"], "none")
        self.assertEqual(parent["line_count"], 1)
        self.assertFalse(parent["candidate"])

    @unittest.skipUnless(hasattr(os, "posix_spawn"), "The fixture needs os.posix_spawn")
    def test_unobserved_launch_does_not_mark_later_modules_unknown(self) -> None:
        origins = {
            "runner": {"scripts/fixture/test_a_origin.py": PRELUDE + '''
class Origin(unittest.TestCase):
    def test_a_origin(self) -> None:
        child = os.posix_spawn(sys.executable, [sys.executable, "-I", "-c", "pass"], dict(os.environ))
        self.assertEqual(os.waitpid(child, 0), (child, 0))
        self.assertEqual(left(), "left")
'''},
            "descendant": child_script_sources("a_origin", '''
import os
import sys
from product import left

child = os.posix_spawn(sys.executable, [sys.executable, "-I", "-c", "pass"], dict(os.environ))
if os.waitpid(child, 0) != (child, 0):
    raise AssertionError("The descendant failed")
print(left())
''', '''
class Origin(unittest.TestCase):
    def test_a_origin(self) -> None:
        self.assertEqual(run_child().stdout.strip(), "left")
'''),
        }
        for origin, sources in origins.items():
            with self.subTest(origin=origin):
                fixture = self.run_fixture({
                    **sources,
                    "scripts/fixture/test_b_known.py": PRELUDE + '''
class Known(unittest.TestCase):
    def test_b_known(self) -> None:
        self.assertEqual(right(), "right")
''',
                    "scripts/fixture/test_c_repeat.py": PRELUDE + '''
class Repeat(unittest.TestCase):
    def test_c_repeat(self) -> None:
        slow()
        self.assertEqual(right(), "right")
''',
                })
                kept = fixture.row("test_b_known")
                repeat = fixture.row("test_c_repeat")
                for row in (kept, repeat):
                    self.assertEqual(row["status"], "pass")
                    self.assertEqual(row["child"], "none")
                    self.assertEqual(row["line_count"], 1)
                self.assertFalse(kept["candidate"])
                self.assertTrue(repeat["candidate"])
                self.assertEqual(repeat["covered_by"], [kept["id"]])
                owner = fixture.row("test_a_origin")
                self.assertIn("python children,", owner["child"])
                self.assertNotIn("child outlived its test", owner["child"])
                self.assertFalse(owner["candidate"])

    def test_test_clock_changes_do_not_change_child_lifetimes(self) -> None:
        fixture = self.run_fixture({
            "scripts/fixture/test_a_before.py": PRELUDE + '''
class Before(unittest.TestCase):
    def test_a_before(self) -> None:
        self.assertEqual(right(), "right")
''',
            "scripts/fixture/test_b_clock.py": PRELUDE + '''
from unittest import mock
import time

class Clock(unittest.TestCase):
    def test_b_clock(self) -> None:
        with mock.patch.object(time, "monotonic", return_value=100):
            subprocess.run([sys.executable, "-I", "-c", "pass"], check=True)
        self.assertEqual(left(), "left")
''',
            "scripts/fixture/test_c_after.py": PRELUDE + '''
class After(unittest.TestCase):
    def test_c_after(self) -> None:
        self.assertEqual(right(), "right")
''',
        })
        before = fixture.row("test_a_before")
        after = fixture.row("test_c_after")
        for row in (before, after):
            self.assertEqual(row["status"], "pass")
            self.assertEqual(row["child"], "none")
            self.assertEqual(row["line_count"], 1)
        clock = fixture.row("test_b_clock")
        self.assertEqual(clock["child"], "unknown: 1 python children, 0 reported")
        self.assertFalse(clock["candidate"])
        slower, faster = sorted((before, after), key=lambda row: (-row["seconds"], row["id"]))
        self.assertTrue(slower["candidate"])
        self.assertEqual(slower["covered_by"], [faster["id"]])
        self.assertFalse(faster["candidate"])

    def test_live_unreported_child_marks_only_overlapping_modules_unknown(self) -> None:
        fixture = self.run_fixture({
            "scripts/fixture/test_a_owner.py": PRELUDE + WAITING_CHILD + '''
import atexit

atexit.register(WaitingChild.tearDownClass)

class Owner(unittest.TestCase):
    def test_a_owner(self) -> None:
        WaitingChild.report_coverage = False
        WaitingChild.start_child()
        self.assertEqual(cast(TextIO, WaitingChild.child.stdout).readline().strip(), "ready")
        self.assertEqual(left(), "left")
''',
            "scripts/fixture/test_b_overlap.py": PRELUDE + '''
from scripts.fixture import test_a_owner as owner

class Overlap(unittest.TestCase):
    def test_b_overlap(self) -> None:
        self.assertEqual(right(), "right")
        owner.WaitingChild.child.communicate(input="finish", timeout=10)
        self.assertEqual(owner.WaitingChild.child.returncode, 0)
''',
            "scripts/fixture/test_c_after.py": PRELUDE + '''
class After(unittest.TestCase):
    def test_c_after(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))
''',
        })
        owner = fixture.row("test_a_owner")
        self.assertIn("1 python children, 0 reported", owner["child"])
        self.assertIn("child outlived its test", owner["child"])
        overlap = fixture.row("test_b_overlap")
        self.assertEqual(overlap["child"], "unknown: child outlived its test")
        for row in (owner, overlap):
            self.assertFalse(row["candidate"])
        after = fixture.row("test_c_after")
        self.assertEqual(after["child"], "none")
        self.assertEqual(after["line_count"], 2)
        self.assertFalse(after["candidate"])

    def test_live_unreported_child_at_collection_end_stays_unknown(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_alive.py": PRELUDE + WAITING_CHILD + '''
class Alive(WaitingChild):
    report_coverage = False

    def test_a_start(self) -> None:
        type(self).start_child()
        self.assertEqual(cast(TextIO, self.child.stdout).readline().strip(), "ready")
        self.assertEqual(left(), "left")

    def test_b_still_alive(self) -> None:
        self.assertIsNone(self.child.poll())
        self.assertEqual(right(), "right")
'''})
        owner = fixture.row("test_a_start")
        self.assertIn("1 python children, 0 reported", owner["child"])
        self.assertIn("child outlived its test", owner["child"])
        later = fixture.row("test_b_still_alive")
        self.assertEqual(later["child"], "unknown: child outlived its test")
        for row in (owner, later):
            self.assertEqual(row["status"], "pass")
            self.assertFalse(row["candidate"])

    @unittest.skipUnless(hasattr(os, "posix_spawn"), "The fixture needs os.posix_spawn")
    def test_unheld_setup_child_without_report_marks_live_tests_unknown(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_shared_spawn.py": PRELUDE + WAITING_SPAWN + '''
class SharedSpawn(WaitingSpawn):
    @classmethod
    def setUpClass(cls) -> None:
        cls.start_child()

    def test_a_left(self) -> None:
        self.assertEqual(os.waitpid(self.child, os.WNOHANG), (0, 0))
        self.assertEqual(left(), "left")

    def test_b_right(self) -> None:
        self.assertEqual(os.waitpid(self.child, os.WNOHANG), (0, 0))
        self.assertEqual(right(), "right")
'''})
        for method in ("test_a_left", "test_b_right"):
            with self.subTest(method=method):
                row = fixture.row(method)
                self.assertEqual(row["status"], "pass")
                self.assertEqual(row["child"], "unknown: shared child")
                self.assertEqual(row["line_count"], 1)
                self.assertFalse(row["candidate"])

    @unittest.skipUnless(hasattr(os, "posix_spawn"), "The fixture needs os.posix_spawn")
    def test_launch_without_popen_or_report_stays_unknown_for_later_tests(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_spawn.py": PRELUDE + WAITING_SPAWN + '''
class Spawn(WaitingSpawn):
    def test_a_spawn(self) -> None:
        type(self).start_child()
        self.assertEqual(os.waitpid(self.child, os.WNOHANG), (0, 0))
        self.assertEqual(left(), "left")

    def test_b_later(self) -> None:
        self.assertEqual(right(), "right")
'''})
        first = fixture.row("test_a_spawn")
        self.assertIn("1 python children, 0 reported", first["child"])
        self.assertIn("child outlived its test", first["child"])
        self.assertEqual(fixture.row("test_b_later")["child"], "unknown: child outlived its test")
        for method in ("test_a_spawn", "test_b_later"):
            row = fixture.row(method)
            self.assertEqual(row["status"], "pass")
            self.assertEqual(row["line_count"], 1)
            self.assertFalse(row["candidate"])

    def test_python_child_without_report_cannot_cover_another_test(self) -> None:
        fixture = self.run_fixture({"scripts/fixture/test_missing.py": PRELUDE + '''
class Missing(unittest.TestCase):
    def test_a_missing(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))
        env = dict(os.environ)
        env.pop("NATEST_COVERAGE_TEST", None)
        subprocess.run([sys.executable, "-c", "pass"], env=env, check=True)

    def test_z_parent(self) -> None:
        self.assertEqual((left(), right()), ("left", "right"))
'''})
        missing = fixture.row("test_a_missing")
        parent = fixture.row("test_z_parent")
        self.assertEqual(missing["child"], "unknown: 1 python children, 0 reported")
        self.assertFalse(missing["candidate"])
        self.assertEqual(parent["child"], "none")
        self.assertFalse(parent["candidate"])


if __name__ == "__main__":
    _ = unittest.main()
