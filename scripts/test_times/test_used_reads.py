"""Test the record of the repository files that a test module and its children use."""
from __future__ import annotations

from contextlib import ExitStack
from hashlib import sha256
from inspect import getsource
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import cast
import unittest
from unittest import mock

from scripts.lib.checkout_test_support import direct_test_fixture_environment
from scripts.lib import conf_reads
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import gate
from scripts.test_times import module_run as used_reads

REPOSITORY = Path(__file__).resolve().parents[2]
RUNNER = Path(__file__).with_name("module_run.py").resolve()


class RepositoryPathTests(unittest.TestCase):
    def test_used_reads_keep_direct_config_paths(self) -> None:
        repository = str(REPOSITORY)
        tracked = REPOSITORY / "config/review/code.md"
        self.assertTrue(tracked.is_file())
        self.assertEqual(used_reads.used_paths([f"f\t{tracked}"], [], repository, "/tmp/module"),
                         ["config/review/code.md"])

    def test_a_path_in_a_copy_maps_to_the_longest_repository_path(self) -> None:
        temporary = "/build/module"
        repository = str(REPOSITORY)
        cases = {
            f"{temporary}/home/.claude/scripts/lib/conf.sh": "scripts/lib/conf.sh",
            f"{temporary}/home/.claude/scripts/lib/__pycache__/conf_reads.cpython-313.pyc": "scripts/lib/conf_reads.py",
            f"{repository}/scripts/lib/conf.sh": "scripts/lib/conf.sh",
            f"{repository}/scripts/lib/__pycache__/conf_reads.cpython-313.pyc": "scripts/lib/conf_reads.py",
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(used_reads.repository_path(path, repository, temporary, folder=False), expected)
        self.assertEqual(used_reads.repository_path(f"{temporary}/x/scripts/agents", repository, temporary, folder=True),
                         "scripts/agents/")
        self.assertEqual(used_reads.repository_path(repository, repository, temporary, folder=True), "/")

    def test_configuration_outside_paths_and_fixture_files_map_to_nothing(self) -> None:
        temporary = "/build/module"
        repository = str(REPOSITORY)
        for path in (f"{temporary}/home/.claude/config/machines.conf",
                     f"{temporary}/fixture/only_in_the_fixture.txt", "/etc/hostname"):
            with self.subTest(path=path):
                self.assertIsNone(used_reads.repository_path(path, repository, temporary, folder=False))


@unittest.skipUnless(sys.platform.startswith("linux"), "The child read watch uses Linux inotify")
class ChildReadWatchTests(unittest.TestCase):
    def test_a_module_run_without_the_record_switch_starts_no_watch_and_names_no_log(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        environment = {key: value for key, value in os.environ.items()
                       if key not in (used_reads.RECORD_USED_READS, used_reads.USED_READS_LOG)}
        with mock.patch.dict(os.environ, {**environment, "TEST_TIMES_OUT": str(root / "times.json")}, clear=True):
            self.assertIsInstance(used_reads.start_watch(root, root / "used-reads.log"), used_reads.NoChildReadWatch)
            self.assertNotIn(used_reads.USED_READS_LOG, os.environ)

    def test_the_watch_sees_a_child_read_in_a_new_folder_and_not_a_write(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        watch = used_reads.ChildReadWatch(root)
        self.addCleanup(watch.close)
        folder = root / "home" / ".claude" / "scripts" / "lib"
        folder.mkdir(parents=True)
        watch.drain()
        read, written = folder / "conf.sh", folder / "written.sh"
        _ = read.write_text("x\n", encoding="utf-8")
        watch.drain()
        watch.reads.clear()
        _ = written.write_text("y\n", encoding="utf-8")
        _ = subprocess.run(["cat", str(read)], check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        watch.drain()
        self.assertTrue(watch.complete)
        self.assertEqual(watch.reads, {str(read)})


class UsedReadLogTests(unittest.TestCase):
    def test_path_with_carriage_return_or_line_feed_marks_reads_unknown(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in ("a\rb", "a\nb"):
            with self.subTest(name=name):
                payload, log = root / name, root / "used.log"
                payload.touch()
                log.unlink(missing_ok=True)
                script = (f"import sys; sys.path.insert(0, {str(REPOSITORY)!r}); from pathlib import Path; "
                          "from scripts.test_times.module_run import install_used_read_log; "
                          f"install_used_read_log(({str(root)!r},), {str(log)!r}); "
                          f"Path({str(payload)!r}).read_bytes()")
                _ = subprocess.run([sys.executable, "-I", "-c", script], cwd=root, check=True,
                                   capture_output=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertTrue(any(row.startswith("unknown\t") for row in log.read_text().splitlines()))

    def test_the_runner_passes_read_recording_to_children_through_the_startup_hook(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        log, payload = root / "used.log", root / "child-read"
        payload.touch()
        child = f"""import os
from pathlib import Path
assert {used_reads.USED_READS_LOG!r} not in os.environ
Path({str(payload)!r}).read_bytes()
"""
        case = root / "test_reads.py"
        _ = case.write_text(f"""import subprocess, sys, unittest

class Reads(unittest.TestCase):
    def test_child(self):
        subprocess.run([sys.executable, "-c", {child!r}], check=True)
""", encoding="utf-8")
        runner = f"""import sys
from pathlib import Path
sys.path[:0] = [{str(REPOSITORY)!r}, {str(root)!r}]
from scripts.test_times import module_run
module_run.run_module(module_run.NoConfigReadLog(), Path({str(root)!r}), Path({str(root / 'violations')!r}))
"""
        environment = direct_test_fixture_environment(root)
        environment.update({used_reads.USED_READS_LOG: str(log), "PYTHONPATH": ""})
        result = subprocess.run([sys.executable, "-I", "-c", runner, str(root), case.name],
                                env=environment, capture_output=True, text=True, check=False,
                                timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"f\t{payload}", log.read_text(encoding="utf-8").splitlines())

    def test_a_python_child_logs_reads_listings_and_commands_but_not_copies(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        log = root / "used.log"
        roots = used_reads.record_roots(REPOSITORY, root)
        source = (getsource(used_reads.install_used_read_log)
                  + f"\ninstall_used_read_log({roots!r}, {str(log)!r})\n"
                  + f"""
import os, shutil, subprocess
open({str(REPOSITORY / "scripts/lib/conf.sh")!r}).read()
shutil.copy2({str(REPOSITORY / "scripts/lib/conf_record.sh")!r}, {str(root / "copy.sh")!r})
os.listdir({str(REPOSITORY / "scripts/agents")!r})
subprocess.run(["true", {str(REPOSITORY / "scripts/lib/unit_env.sh")!r}], check=True)
""")
        _ = subprocess.run([sys.executable, "-I", "-c", source], check=True, capture_output=True,
                           timeout=TEST_HANG_GUARD_SECS)
        entries = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(used_reads.used_paths(entries, (), str(REPOSITORY), str(root)),
                         ["scripts/agents/", "scripts/lib/conf.sh", "scripts/lib/unit_env.sh"])


@unittest.skipUnless(sys.platform.startswith("linux"), "The runner supervisor adopts descendants on Linux only")
class GateModuleRecordTests(unittest.TestCase):
    def test_a_gate_module_records_its_own_and_its_child_reads(self) -> None:
        from scripts.lib import build_folders

        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(tempfile.TemporaryDirectory())).resolve()
            module = cleanup.enter_context(build_folders.tool_folder("module", root))
            fixture_repository = root / "repository"
            models = fixture_repository / "config" / "models.conf"
            models.parent.mkdir(parents=True)
            model_text = b"[assignments]\ndirect=codex\n"
            _ = models.write_bytes(model_text)
            case = root / "test_reads.py"
            _ = case.write_text(f"""import json, os, shutil, subprocess, unittest
from pathlib import Path
from unittest.mock import patch
from scripts.lib import conf_reads

REPOSITORY = Path({str(REPOSITORY)!r})

class Reads(unittest.TestCase):
    def test_reads(self):
        _ = (REPOSITORY / "scripts/lib/conf.sh").read_text()
        _ = (REPOSITORY / "config/review/code.md").read_text()
        scope = json.loads(os.environ[conf_reads.CONF_INPUT_SCOPE])
        scope[0] = {str(fixture_repository)!r}
        with patch.dict(os.environ, {{conf_reads.CONF_INPUT_SCOPE: json.dumps(scope)}}):
            _ = conf_reads.read_text(Path({str(models)!r}))
        copy = Path(os.environ["TMPDIR"]) / "home" / ".claude" / "scripts" / "lib"
        shutil.copy2(REPOSITORY / "scripts/lib/conf_record.sh", copy / "conf_record.sh")
        shutil.copy2(REPOSITORY / "scripts/lib/buildlog_run.sh", copy / "buildlog_run.sh")
        os.listdir(copy)
        subprocess.run(["cat", str(copy / "conf_record.sh")], check=True, capture_output=True)
""", encoding="utf-8")
            # The folder exists before the watch starts. A file in a folder that the watch adds late
            # counts as read, so a copy into a new folder can be recorded.
            (module / "home" / ".claude" / "scripts" / "lib").mkdir(parents=True)
            environment = direct_test_fixture_environment(root)
            environment.update({**interpreter_cache_environment(root / "cache"), "HOME": str(root / "home"),
                                "GATE_PARENT_PID": str(os.getpid()), "PYTHONPATH": str(root),
                                used_reads.RECORD_USED_READS: "1", used_reads.RECORD_MODULE_INPUTS: "1"})
            environment = gate.test_module_environment(module, environment)
            result = subprocess.run([str(REPOSITORY / "scripts/lib/py"), str(RUNNER), str(root), case.name],
                                    cwd=REPOSITORY, env=environment, capture_output=True, text=True, check=False,
                                    timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)
            times = cast(dict[str, object], json.loads((module / "test-times.json").read_text(encoding="utf-8")))
            used = set(cast(list[str], times["used_reads"]))
            self.assertLessEqual({"scripts/lib/conf.sh", "scripts/lib/conf_record.sh", "config/review/code.md"}, used)
            self.assertNotIn("scripts/lib/buildlog_run.sh", used)
            self.assertNotIn("config/models.conf", used)
            config = cast(list[str], times["config_reads"])
            self.assertIn("@unverified_folder_listing", config)
            inputs = [conf_reads.parse_input(row) for row in config if row.startswith(conf_reads.INPUT_PREFIX)]
            self.assertIn("models", config)
            self.assertEqual([(source.location, source.path, source.digest) for source in inputs
                              if source.stem == "models"],
                             [("repository", "config/models.conf", sha256(model_text).hexdigest())])


if __name__ == "__main__":
    _ = unittest.main()
