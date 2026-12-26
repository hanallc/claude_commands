"""Shared fixtures for coverage overlap tests."""

from __future__ import annotations
from typing import TYPE_CHECKING
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
from typing import ClassVar, cast, override
import unittest
from scripts.build_queue.admission_test_support import AdmissionFixture
from scripts.lib.checkout_test_support import copy_runtime
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.git_test_support import commit_repository
from scripts.lint.memory_test_support import config_environment, write_config_fixture

if TYPE_CHECKING:
    from scripts.test_times.coverage_overlap import CoverageReport, CoverageRow


TOOL = Path(__file__).with_name("coverage_overlap.py").resolve()


CHILD_STARTUP = TOOL.with_name("coverage_child")


# A fixture child outside a gate or a direct test scope starts its own direct test, so it needs the committed limit.
_CONF_LINES = (TOOL.parents[2] / "config/test_times.conf").read_text().splitlines()


_LIMIT_AT = next(index for index, line in enumerate(_CONF_LINES) if line.startswith("direct_test.time_limit_seconds="))


# The key and its range line.
DIRECT_TEST_LIMIT = "\n".join(_CONF_LINES[_LIMIT_AT - 1:_LIMIT_AT + 1]) + "\n"


@dataclass(frozen=True)
class FixtureCoverage:
    report: CoverageReport
    table: str

    def row(self, method: str) -> CoverageRow:
        matches = [row for row in self.report["tests"] if row["id"].endswith(f".{method}")]
        if len(matches) != 1:
            raise AssertionError(f"Expected one row for {method}: {self.report}")
        return matches[0]


PRODUCT = '''\
def left() -> str:
    return "left"

def right() -> str:
    return "right"
'''


PRELUDE = '''\
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import unittest
from product import left, right

def slow() -> None:
    _ = hashlib.pbkdf2_hmac("sha256", b"fixture", b"salt", 100000)
'''


STARTUP_PRELUDE = '''\
import json
COVERAGE_CHILD = str(Path(__file__).resolve().parents[1] / "test_times" / "coverage_child")
'''


WAITING_CHILD = '''\
from typing import TextIO, cast

class WaitingChild(unittest.TestCase):
    child: subprocess.Popen[str]
    report_coverage = True

    @classmethod
    def start_child(cls) -> None:
        environment = dict(os.environ)
        if not cls.report_coverage:
            environment.pop("NATEST_COVERAGE_TEST", None)
        cls.child = subprocess.Popen(
            [sys.executable, "-c", "from product import right; "
             "import sys; print('ready', flush=True); sys.stdin.read(); right()"],
            cwd=Path(__file__).parent, env=environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.child.poll() is None:
            cls.child.kill()
        cls.child.communicate(timeout=10)
'''


WAITING_SPAWN = '''\
class WaitingSpawn(unittest.TestCase):
    child: int
    release: int

    @classmethod
    def start_child(cls) -> None:
        incoming, cls.release = os.pipe()
        ready, outgoing = os.pipe()
        try:
            cls.child = os.posix_spawn(
                sys.executable,
                [sys.executable, "-I", "-c", "import os; os.write(1, b'ready'); os.read(0, 1)"],
                dict(os.environ),
                file_actions=[(os.POSIX_SPAWN_DUP2, incoming, 0), (os.POSIX_SPAWN_DUP2, outgoing, 1)])
        finally:
            os.close(incoming)
            os.close(outgoing)
        cls.addClassCleanup(cls.finish_child)
        try:
            if os.read(ready, 5) != b"ready":
                raise AssertionError("The unheld child did not start")
        finally:
            os.close(ready)

    @classmethod
    def finish_child(cls) -> None:
        try:
            _ = os.write(cls.release, b"x")
            if os.waitpid(cls.child, 0) != (cls.child, 0):
                raise AssertionError("The unheld child failed")
        finally:
            os.close(cls.release)
'''


THREAD_PRELUDE = '''\
import threading

def require_event(event: threading.Event) -> None:
    if not event.wait(timeout=10):
        raise AssertionError("The worker did not reach the boundary")

def join_thread(worker: threading.Thread) -> None:
    worker.join(timeout=10)
    if worker.is_alive():
        raise AssertionError("The worker did not stop")
'''


WAITING_THREAD = THREAD_PRELUDE + '''\
class WaitingThread(unittest.TestCase):
    ready = threading.Event()
    release = threading.Event()
    values: list[str] = []
    worker: threading.Thread

    @classmethod
    def work(cls) -> None:
        cls.ready.set()
        require_event(cls.release)
        cls.values.append(right())

    @classmethod
    def start_thread(cls) -> None:
        cls.worker = threading.Thread(target=cls.work)
        cls.worker.start()
        require_event(cls.ready)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.release.set()
        join_thread(cls.worker)
'''


FAILED_EXEC_CHILD = '''\
import os
from pathlib import Path
from product import left, right

print(left(), flush=True)
missing = str(Path(__file__).with_name("missing-program"))
try:
    os.execv(missing, [missing])
except FileNotFoundError:
    print(right(), flush=True)
'''


def child_script_sources(name: str, child_source: str, parent_body: str) -> dict[str, str]:
    """Build a child script and its measured parent module."""
    parent_source = PRELUDE + f'''
def run_child() -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(Path(__file__).with_name({name + ".py"!r}))],
        cwd=Path(__file__).parent, capture_output=True, text=True, check=True)
''' + parent_body
    return {
        f"scripts/fixture/{name}.py": child_source,
        f"scripts/fixture/test_{name}.py": parent_source,
    }


class CoverageOverlapFixture(unittest.TestCase):
    template: ClassVar[Path]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.template = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        copy_runtime(cls.template, configuration=False)
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        # Each hard link changes the inode's ctime. The file keeps its contents and mtime.
        for args in (("init", "--quiet"), ("config", "core.trustctime", "false"), ("add", "--", ".")):
            _ = subprocess.run(["git", *args], cwd=cls.template, env=env, capture_output=True,
                               check=True, timeout=TEST_HANG_GUARD_SECS)

    @contextmanager
    def fixture_command(self, sources: dict[str, str], *, macos: bool = False
                        ) -> Generator[tuple[subprocess.CompletedProcess[str], Path]]:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Git can write its files in place. Give each test a private index and object store.
            for flags, name in (("-al", "scripts"), ("-a", ".git")):
                _ = subprocess.run(["cp", flags, self.template / name, root], check=True, timeout=TEST_HANG_GUARD_SECS)
            folder = root / "scripts" / "fixture"
            folder.mkdir(parents=True)
            tooling = root / "scripts" / "test_times"
            library = root / "scripts" / "lib"
            _ = write_config_fixture(root / "config" / "test_times.conf",
                                     "coverage_leaf_programs=git\n# whole: 1..\nmodule_cost.max_output_replay_bytes=1048576\n"
                                     + DIRECT_TEST_LIMIT)
            sources = {
                "scripts/fixture/product.py": PRODUCT,
                **sources,
            }
            if macos:
                for path in ("config/build_folders.conf", "config/waits.conf"):
                    sources[path] = (TOOL.parents[2] / path).read_text()
            for relative, source in sources.items():
                destination = root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.unlink(missing_ok=True)
                _ = destination.write_text(textwrap.dedent(source).replace(
                    "from product import", "from scripts.fixture.product import"), encoding="utf-8")
            output = root / "coverage.json"
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith(("GIT_", "NATEST_COVERAGE_"))}
            env.update({**interpreter_cache_environment(root / "cache"), "HOME": str(root / "home"), "CONF_DIR": str(root / "config"),
                   "BUILDLOG_DIR": str(root / "buildlog"), "PYTHONDONTWRITEBYTECODE": "1",
                   "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                   "COVERAGE_OUT": str(output)})
            _ = commit_repository(root, "Create coverage fixtures", env=env)
            patterns = sorted(Path(name).name for name in sources
                              if Path(name).name.startswith("test_") and Path(name).suffix == ".py")
            command = [str(library / "py"), str(tooling / TOOL.name), str(folder), *patterns]
            if macos:
                hooks = root / "macos-startup"
                hooks.mkdir()
                # Load the host's proxy and time zone settings before simulating macOS.
                _ = (hooks / "sitecustomize.py").write_text(
                    """import urllib.request
import zoneinfo
import sys
from types import SimpleNamespace
from scripts.lib import build_folders, removal_guard
build_folders.sys = removal_guard.sys = SimpleNamespace(**vars(sys))
sys.platform = 'darwin'
""")
                result = subprocess.run(
                    command, cwd=root, env={**env, "TMPDIR": str(root),
                                            "PYTHONPATH": str(hooks), "ADMISSION_SOCKET": str(root / "no-queue"),
                                            "BUILDLOG_RESERVED_STEP": ""},
                    capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                yield result, output
                return
            admission_root = root / "admission"
            _ = write_config_fixture(admission_root / "build_targets.conf",
                                     f"lanes.natedev.{root.name.lower()}=99\n")
            with AdmissionFixture(root=admission_root) as admission, admission.serving():
                admitted_env = {**env, **{key: value for key, value in os.environ.items()
                                        if not key.startswith(("GIT_", "NATEST_COVERAGE_"))},
                                **config_environment(root / "config"), "COVERAGE_OUT": str(output),
                                "PYTHONDONTWRITEBYTECODE": "1"}
                result = subprocess.run(
                    command,
                    cwd=root, env=admitted_env, capture_output=True, text=True,
                    check=False, timeout=TEST_HANG_GUARD_SECS,
                )
                self.assertTrue(admission.callers_released(), result.stdout + result.stderr)
            yield result, output

    def run_fixture(self, sources: dict[str, str]) -> FixtureCoverage:
        with self.fixture_command(sources) as (result, output):
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            report = cast("CoverageReport", json.loads(output.read_text(encoding="utf-8")))
            return FixtureCoverage(report, result.stdout)
