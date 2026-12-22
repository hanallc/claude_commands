"""Independent scratch repositories and real runner jobs for gate tests."""

from __future__ import annotations

from scripts.production.change_review_test_support import registered_fixture_image

from scripts.lib.checkout_test_support import copy_runtime, copy_test_runner

from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.build_queue import admission_client, admission_records

from scripts.agents import remote
from scripts.copies import copies
from scripts.copies.copies_test_support import CALLER_RUN_VARIABLES, copies_environment, copy_fixture_snapshot

from collections.abc import Callable, Generator, Mapping, Sequence
from dataclasses import dataclass
from textwrap import dedent
import argparse
import json
import contextlib
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import tempfile
from typing import ClassVar, ParamSpec, TypedDict, cast, override
import unittest
from unittest import mock


from scripts.build_queue import admission_protocol as wire
from scripts.build_queue.admission_test_support import AdmissionFixture, caller_admission, only_admitted
from scripts.lib import build_folders
from scripts.lib.git_test_support import fixture_git_environment, write_fixture_git_config
from scripts.lint import memory_admit, sweep
from scripts.lint.memory_test_support import config_environment, fake_memory_readings, write_config_fixture
from scripts.production.nightly_test_support import nightly_gate
from scripts.production import change_review, gate, showrunners, staff, unit_lookup
from scripts.production.checkpoint_gate import PromotionCiPolicy
from scripts.production.change_review_test_support import fixture_list_items
from scripts.production.staff_test_support import build_fixture_sessions, fixture_member, isolated_staff_file
from scripts.production.cli_fixture import invoke_cli
from scripts.test_times.gate_record import GateRunRecord
from scripts.buildlog import index
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS, LauncherHangGuard
from scripts.lib.python_startup.sitecustomize import TEST_RUNNER_FILES


# Script completion deadlines only bound hangs; startup can be slow under load.
SCRIPT = Path(__file__).with_name("gate.py")
# Fixture data, independent of the checkout's test folders.
FIXTURE_FOLDERS = ("lib", "hooks", "message", "notify", "direct", "fixture_a", "fixture_b", "fixture_c")
# Each folder holds test_first.py, and lib also holds test_second.py.


def fixture_type_folders(suites: Sequence[str]) -> list[str]:
    """Name the folders supplied by the fixture and its runner files."""
    files = (Path(name) for name in TEST_RUNNER_FILES if name.startswith("scripts/") and name.endswith(".py"))
    return sorted({f"scripts/{suite}" for suite in suites} | {f"scripts/{path.parts[1]}" for path in files})

GATE_TEST_SETTINGS = """# range: 1..
gate_time_limit_factor=100
# range: 1..
whole_machine_jobs_per_cpu=1.0
# whole: 0..
memory_stop_reruns=1
# whole: 0..
rerun.max_failed_modules=8
# whole: 3..4096
nightly.type_line_bytes=512
# whole: 1..100
time_limit_notice.names=10
"""
# The fixture has no Mac placement. The client refuses it without contacting the queue.
MAC_GATE_TEST_SETTINGS = (
    "admission_client_command=" + shlex.join((sys.executable, "-c", "raise SystemExit(125)"))
    + "\n# range: 5e-324..\nterminate_grace_seconds=3\n"
)


def install_test_runner(checkout: Path) -> Path:
    """Install the runner, its bootstrap, and its descendant helper in the copy."""
    copy_test_runner(checkout)
    return checkout / "scripts/test_times/module_run.py"


def prepared_gate_main(arguments: Sequence[str]) -> int:
    """Run fixture suites on their private runner or supplied queue placement."""
    with nightly_gate() if "--types-only" in arguments else contextlib.nullcontext():
        return _prepared_gate_main(arguments)


def _prepared_gate_main(arguments: Sequence[str]) -> int:
    if not {"--tests-only", "--affected", "--types-only"}.intersection(arguments):
        return gate.main(arguments)
    if os.environ.get(admission_client.RESERVED_STEP_ENV) and "BUILDLOG_PLACEMENT_FILE" not in os.environ:
        return gate.main(arguments)
    parsed = gate.parse_gate_arguments(arguments, argparse.ArgumentParser(), repo_default=str(Path.cwd()))
    reader, writer = os.pipe()
    try:
        _ = os.write(writer, f"{os.getpid()}\n".encode("ascii"))
    finally:
        os.close(writer)
    target = (contextlib.nullcontext() if "BUILDLOG_PLACEMENT_FILE" in os.environ
              else mock.patch.object(gate, "checked_gate_target", return_value="natedev"))
    with (target, mock.patch.dict(os.environ, {"BUILDLOG_PREPARED_COPY": str(Path(parsed.repo).resolve()),
                                              copies.PREPARED_GATE_FD: str(reader)})):
        try:
            return gate.main(arguments)
        finally:
            if os.environ.pop(copies.PREPARED_GATE_FD, ""):
                os.close(reader)


def write_nightly_child_fixture(checkout: Path) -> None:
    """Create the two entry paths that the launcher checks."""
    for name in ("scripts/lib/py", "scripts/production/gate.py"):
        path = checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            _ = path.write_text("raise SystemExit('Use the nightly fixture process boundary')\n")


def write_nightly_child_program(checkout: Path, body: str) -> None:
    """Run the gate code from the test source in a child with a fixture checkout."""
    shim = checkout / "scripts/lib/py"
    _ = shim.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I "$@"\n')
    shim.chmod(0o755)
    program = checkout / "scripts/production/gate.py"
    _ = program.write_text(dedent(f"""\
        from pathlib import Path
        import sys

        entry = Path(__file__).resolve()
        sys.path.insert(0, {str(SCRIPT.resolve().parents[2])!r})
        sys.argv[0] = {str(SCRIPT.resolve())!r}
        from scripts.production import gate

        sys.argv[0] = str(entry)
        gate.__file__ = str(entry)

        """) + body)


def run_nightly_child_fixture(arguments: Sequence[str], checkout: Path) -> int:
    """Run the child command with its fixture checkout."""
    with nightly_child_checkout(checkout):
        return gate.main(arguments)


@contextlib.contextmanager
def nightly_child_checkout(checkout: Path) -> Generator[None]:
    """Supply the checkout that would contain the child entry script."""
    run = gate.nightly

    def nightly(args: gate.GateArguments, entry_checkout: Path) -> int:
        del entry_checkout
        return run(args, checkout)

    with mock.patch.object(gate, "nightly", side_effect=nightly):
        yield


@dataclass
class NightlyFixtureProcess:
    run: Callable[[], int]
    returncode: int | None = None
    stdin: None = None
    stdout: None = None
    stderr: None = None

    def wait(self, *, timeout: float | None = None) -> int:
        del timeout
        if self.returncode is None:
            self.returncode = 1
            self.returncode = self.run()
        return self.returncode


@contextlib.contextmanager
def nightly_child_process(run: Callable[[Sequence[str], Path], int] = run_nightly_child_fixture) -> Generator[None]:
    """Substitute only the process that the nightly launcher starts."""
    popen = cast(Callable[..., object], subprocess.Popen)

    def start(command: Sequence[str], *arguments: object, **options: object) -> object:
        if "--nightly-copy-commit" not in command:
            return popen(command, *arguments, **options)
        checkout = cast(Path, options["cwd"])
        environment = cast(Mapping[str, str], options["env"])
        name = "CLAUDE_NIGHTLY_START_FD"
        launch_fd = int(environment[name])
        confirm = descriptors.enter_context(os.fdopen(os.dup(launch_fd), "wb", buffering=0))

        def invoke() -> int:
            with confirm:
                descriptor = os.dup(confirm.fileno())
                with mock.patch.dict(os.environ, {name: str(descriptor)}):
                    try:
                        return run(command[2:], checkout)
                    finally:
                        if os.environ.pop(name, ""):
                            os.close(descriptor)

        return NightlyFixtureProcess(invoke)

    with contextlib.ExitStack() as descriptors, mock.patch.object(subprocess, "Popen", side_effect=start):
        yield


# The fake tools on PATH are Bash: a Python start for each call cost about 60 ms.
TOOL_STUB = r'''#!__BASH__
quote() {
    local value=$1
    value=${value//\\/\\\\}
    value=${value//\"/\\\"}
    value=${value//$'\n'/\\n}
    value=${value//$'\r'/\\r}
    value=${value//$'\t'/\\t}
    REPLY="\"$value\""
}
wait_for() {
    local deadline=$((SECONDS + __TEST_HANG_GUARD_SECS__))
    until [[ -e $1 ]]; do
        if ((SECONDS >= deadline)); then
            echo "fixture state never became ready under $state" >&2
            exit 1
        fi
        sleep 0.01
    done
}
state=$GATE_TEST_STATE
name=${0##*/}
cd -P . || exit 1
directory=$PWD
arguments="" separator=""
for argument in "$@"; do quote "$argument"; arguments+="$separator$REPLY"; separator=", "; done
quote "$name"
event="{\"tool\": $REPLY, \"args\": [$arguments], "
quote "$directory"
printf '%s\n' "$event\"cwd\": $REPLY, \"pid\": $$}" >> "$state/tools.jsonl" || exit 1
case $name in
systemd-run)
    [[ -e $state/scope-fails ]] && exit 1
    while (($#)) && [[ $1 != -- ]]; do shift; done
    (($#)) || exit 1
    shift
    exec "$@"
    ;;
basedpyright)
    printf ran > "$state/types-ran" || exit 1
    [[ -e $state/types-barrier ]] && wait_for "$state/modules.jsonl"
    # The parent publishes only after measuring this type job's real RSS.
    if [[ -e $state/types-hold ]]; then
        : > "$state/type-$$.started"
        wait_for "$state/type-$$.sampled"
    fi
    if [[ -e $state/types-red ]]; then
        printf 'scripts/fixture.py:1: error: fixture type error\n1 error, 0 warnings, 0 notes\n'
        exit 1
    fi
    printf '0 errors, 0 warnings, 0 notes\n'
    exit 0
    ;;
uv)
    if [[ -e $state/uv-fails ]]; then
        echo "fixture: no network" >&2
        exit 2
    fi
    if [[ ${1-} == venv ]]; then
        python=${!#}/bin/python
        mkdir -p "${python%/*}" && : > "$python" || exit 1
    fi
    exit 0
    ;;
ssh)
    exit 255
    ;;
suite-python)
    exec __PYTHON__ "$@"
    ;;
esac
echo "unexpected tool: $name" >&2
exit 1
'''.replace("__TEST_HANG_GUARD_SECS__", str(TEST_HANG_GUARD_SECS)).replace(
    "__BASH__", shutil.which("bash") or "/bin/bash").replace("__PYTHON__", shlex.quote(sys.executable))

# The gate starts these tools with an interpreter. The stub imports only the standard library.
PY_TOOL_STUB = '''#!__PYTHON__
import json
import os
from pathlib import Path
import subprocess
import sys

state = Path(os.environ["GATE_TEST_STATE"])
name = Path(sys.argv[0]).name
with (state / "tools.jsonl").open("a") as output:
    output.write(json.dumps({"tool": name, "args": sys.argv[1:], "cwd": os.getcwd(), "pid": os.getpid()}) + "\\n")
if name == "style_sync.py":
    args = sys.argv[1:]
    repo = args[args.index("--repo-dir") + 1]
    branch = args[args.index("--branch") + 1]
    observed = subprocess.run(["git", "-C", repo, "ls-remote", "origin", "refs/heads/" + branch],
                              capture_output=True, text=True, check=True, timeout=__TEST_HANG_GUARD_SECS__).stdout.split()[0]
    (state / "notified-tip").write_text(observed)
    raise SystemExit(1 if (state / "notify-fails").exists() else 0)
if name == "send.py":
    if (state / "send-fails").exists():
        print("fixture message failed", file=sys.stderr)
        raise SystemExit(3)
    raise SystemExit(0)
raise SystemExit("unexpected tool: " + name)
'''.replace("__TEST_HANG_GUARD_SECS__", str(TEST_HANG_GUARD_SECS)).replace("__PYTHON__", sys.executable)

SUITE_MODULE = '''import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import time
import tempfile
import unittest

TEST_HANG_GUARD_SECS = __TEST_HANG_GUARD_SECS__
state = Path(os.environ["GATE_TEST_STATE"])
module = Path(__file__)
suite = module.relative_to(Path.cwd() / "scripts").parts[0]
module_name = module.relative_to(Path.cwd() / "scripts" / suite).as_posix()

def record(event):
    with (state / "modules.jsonl").open("a") as output:
        fcntl.flock(output, fcntl.LOCK_EX)
        output.write(json.dumps(event) + "\\n")
        output.flush()

class FixtureTest(unittest.TestCase):
    def test_gate_fixture(self):
        tmp = Path(os.environ["TMPDIR"])
        self.assertTrue(tmp.is_dir())
        self.assertTrue(tmp.is_relative_to(Path(os.environ["GATE_FIXTURE_TMP"])), tmp)
        buildlog = Path(os.environ["BUILDLOG_DIR"])
        self.assertTrue(buildlog.is_dir())
        self.assertTrue(buildlog.is_relative_to(tmp), buildlog)
        (buildlog / "fixture-log").write_text("private log")
        with (state / "buildlogs.jsonl").open("a") as output:
            fcntl.flock(output, fcntl.LOCK_EX)
            output.write(json.dumps({"tmpdir": str(tmp), "buildlog": str(buildlog)}) + "\\n")
        import select
        self.assertTrue(select.select([sys.stdin], [], [], TEST_HANG_GUARD_SECS)[0], "module stdin did not close")
        self.assertEqual(sys.stdin.read(), "")
        self.assertEqual(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_DFL)
        self.assertEqual(signal.getsignal(signal.SIGQUIT), signal.SIG_DFL)
        if os.environ.get("GATE_TEST_ISOLATION") == "1":
            self.assertNotIn(str(Path.cwd()), os.environ.get("PYTHONPATH", "").split(os.pathsep))
            self.assertIn(str(Path.cwd()), sys.path)
            self.assertNotIn(os.environ["GATE_TEST_PYTHONPATH"], sys.path)
            self.assertNotIn(os.environ["GATE_TEST_REPO"], sys.path)
        record({"suite": suite, "module": module_name, "pid": os.getpid(),
                "event": "start", "tmpdir": str(tmp)})
        if (state / "sample-module-memory").exists():
            import subprocess
            checkout = Path(os.environ["GATE_TEST_REPO"])
            (state / (str(os.getpgrp()) + ".memory-ready")).touch()
            subprocess.run([str(checkout / "scripts/lib/py"),
                            str(checkout / "scripts/direct/wait_for_test_state.py"),
                            str(state / (str(os.getpgrp()) + ".memory-done"))],
                           check=True, timeout=TEST_HANG_GUARD_SECS)
        death = state / ("signal-" + suite)
        if death.exists():
            if death.read_text() == "once":
                death.unlink()
            os.kill(os.getpid(), signal.SIGTERM)
        if suite == "hooks" and (state / "tool-commands.json").exists():
            import subprocess
            commands = json.loads((state / "tool-commands.json").read_text())
            environment = dict(os.environ)
            if (state / "own-tool-stubs").exists():
                tools = tmp / "own-tools"
                tools.mkdir()
                for command in commands:
                    stub = tools / command[0]
                    stub.write_text("#!/bin/sh\\nexit 0\\n")
                    stub.chmod(0o755)
                environment["PATH"] = str(tools) + os.pathsep + environment["PATH"]
            statuses = [subprocess.run(command, env=environment, check=False, timeout=TEST_HANG_GUARD_SECS).returncode for command in commands]
            (state / "tool-statuses.json").write_text(json.dumps(statuses))
        if (state / "concurrency-barrier").exists():
            (state / (str(os.getpgrp()) + ".started")).touch()
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            while not (state / (str(os.getpgrp()) + ".released")).exists():
                if time.monotonic() >= deadline:
                    self.fail("runner never released the module")
                time.sleep(0.01)
        attempt = state / "attempts" / suite / module_name
        attempt.parent.mkdir(parents=True, exist_ok=True)
        first_run = not attempt.exists()
        attempt.write_text("ran")
        if (state / ("fail-first-" + suite)).exists() and first_run:
            self.fail("fixture first run in " + suite + "/" + module.name)
        if (state / ("fail-always-" + suite)).exists():
            self.fail("fixture failure in " + suite + "/" + module.name)
        if not first_run:
            print("fixture rerun in " + suite + "/" + module.name)
        if (state / "leak-child").exists() and suite == "hooks":
            import subprocess
            child = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=(state / "detached-child").exists())
            (state / "child-pid.tmp").write_text(str(child.pid))
            # Publish by rename: a reader must never see the file empty.
            os.replace(state / "child-pid.tmp", state / "child-pid")
        if (state / "modify-tracked").exists() and suite == "hooks":
            Path("unit.txt").write_text("gate debris\\n")
            self.fail("fixture edited a tracked checkpoint file")
        if (state / "hold-module").exists() and suite == "hooks":
            (state / "module-held.tmp").write_text(str(os.getpgrp()))
            # Publish by rename: a reader must never see the file empty.
            os.replace(state / "module-held.tmp", state / "module-held")
            signal.alarm(TEST_HANG_GUARD_SECS)
            signal.pause()
        if (state / "barrier").exists() and suite == "lib":
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            while True:
                with (state / "modules.jsonl").open() as source:
                    starts = [json.loads(line) for line in source if line.strip()]
                if len([row for row in starts if row["suite"] == "lib" and row["event"] == "start"]) == 2:
                    break
                if time.monotonic() >= deadline:
                    self.fail("module processes never overlapped")
                time.sleep(0.01)
        if (state / ("red-" + suite)).exists():
            self.fail("fixture failure in " + suite + "/" + module.name)
        record({"suite": suite, "module": module_name, "pid": os.getpid(),
                "event": "finish", "tmpdir": str(tmp)})
'''.replace("__TEST_HANG_GUARD_SECS__", str(TEST_HANG_GUARD_SECS))


class ToolCall(TypedDict):
    tool: str
    args: list[str]
    cwd: str
    pid: int


class ModuleEvent(TypedDict):
    suite: str
    module: str
    pid: int
    event: str
    tmpdir: str


GateTestParameters = ParamSpec("GateTestParameters")


def gate_suites(*suites: str) -> Callable[[Callable[GateTestParameters, None]], Callable[GateTestParameters, None]]:
    """Declare the discovery subjects expected independently of the runner."""
    def decorate(test: Callable[GateTestParameters, None]) -> Callable[GateTestParameters, None]:
        setattr(test, "gate_test_suites", suites)
        return test
    return decorate


def suites_for_case(case: unittest.TestCase) -> tuple[str, ...]:
    method: object = getattr(type(case), case._testMethodName, None)
    return cast(tuple[str, ...], getattr(method, "gate_test_suites", ("hooks",)))


def wait_for_file(path: Path) -> None:
    wait_until(path.exists, path.parent, timeout=TEST_HANG_GUARD_SECS)


@dataclass(frozen=True)
class GateFixtureSeed:
    snapshot: Path
    base: str
    checkpoint: str


# Resolve both tools before a fixture replaces PATH.
CP = shutil.which("cp") or "cp"
RM = shutil.which("rm") or "rm"


def seal_runtime(snapshot: Path) -> None:
    """Clear the write bits of each seed runtime file that a case links."""
    tool_bin = snapshot / "tools" / "bin"
    for folder, folders, files in os.walk(snapshot / "tools"):
        if Path(folder) == tool_bin:
            folders.clear()
            continue
        for name in files:
            path = os.path.join(folder, name)
            mode = os.lstat(path).st_mode
            if not stat.S_ISLNK(mode) and mode & 0o222:
                os.chmod(path, mode & ~0o222)


def restore_seed(snapshot: Path, root: Path) -> None:
    """Copy the private case files and keep the links to the sealed runtime."""
    _ = subprocess.run([CP, "-a", "--", f"{snapshot}/.", str(root)], check=True)
    # save_fixture_seed leaves out publication state, but an older seed can hold it.
    publication = root / "config" / build_folders.FIXTURE_PUBLICATION_DIR
    if publication.exists():
        remove_tree(publication)


def remove_tree(path: Path) -> None:
    """Remove the case tree without following its runtime links."""
    _ = subprocess.run([RM, "-rf", "--", str(path)], check=True)


class MergeGateFixture(unittest.TestCase):
    suite_mode: ClassVar[gate.SuiteMode] = gate.SuiteMode.GATE

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path()
        self.origin: Path = Path()
        self.checkout: Path = Path()
        self.unit: Path = Path()
        self.main: Path = Path()
        self.bin: Path = Path()
        self.state: Path = Path()
        self.quiet_production: Path = Path()
        self.environment: dict[str, str] = {}
        self.base: str = ""
        self.checkpoint: str = ""
        self.suites: tuple[str, ...] = ()
        self.admission_started: bool = False

    admission: AdmissionFixture = cast(AdmissionFixture, cast(object, None))

    fixture_root: ClassVar[Path]

    fixture_snapshot: ClassVar[Path]

    fixture_seeds: ClassVar[dict[tuple[str, ...], GateFixtureSeed]]

    @classmethod
    def fixture_configuration(cls, directory: Path) -> dict[str, str]:
        return config_environment(directory)

    @classmethod
    def fixture_runs_parent(cls, configuration: Path) -> Path:
        run = build_folders.active_test_run_folder()
        fixture = os.environ.get("GATE_FIXTURE_TMP")
        if run is not None and fixture and run.is_relative_to(Path(fixture).resolve()):
            configuration = run
        parent = configuration.resolve() / "gate-test-runs"
        parent.mkdir(mode=0o700, exist_ok=True)
        return parent

    @classmethod
    @override
    def setUpClass(cls) -> None:
        configuration = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="gate-config-", dir="/tmp")))
        test_runs = cls.fixture_runs_parent(configuration)
        environment = fixture_git_environment(configuration)
        # A test run inside copies.py run or a queue placement inherits that run's gate targets,
        # prepared copy and placement. A gate under test then asks the caller's queue for a placement.
        # A test run from a session also inherits that session's owner, which the fixture queue cannot resolve.
        # The fixture gets the owner that a gate box gives a module.
        for key in ("BASH_ENV", "STAFF_CONFIG", admission_client.RESERVED_STEP_ENV,
                    *CALLER_RUN_VARIABLES, *admission_records.OWNER_VARIABLES):
            _ = environment.pop(key, None)
        environment.update(admission_records.named_owner(environment, gate.GATE_MODULE_OWNER))
        environment.update(cls.fixture_configuration(configuration))
        _ = cast(object, cls.enterClassContext(mock.patch.dict(os.environ, environment, clear=True)))
        private = cls.enterClassContext(build_folders.temporary_build_folder(
            build_folders.UniqueBuildFolder("mg-", build_folders.ExplicitBuildParent(test_runs))))
        parent = gate.gate_test_parent(private)
        parent.mkdir(mode=0o700)
        directory = cls.enterClassContext(build_folders.temporary_build_folder(
            build_folders.BuildFolderSpec(kind="legacy-unique", parent=parent,
                                          purpose="gate-test-", suffix_length=8)))
        cls.fixture_root = directory / "case"
        cls.fixture_snapshot = directory / "snapshot"
        cls.fixture_snapshot.mkdir()
        cls.fixture_seeds = {}

    @override
    def setUp(self) -> None:
        from scripts.message import session_send

        _ = self.enterContext(LauncherHangGuard(self.id()).protect())
        self.addCleanup(remove_tree, self.fixture_root)
        self.restore_fixture(suites_for_case(self))
        _ = self.enterContext(mock.patch.object(session_send, "SEND_SCRIPT", self.bin / "send.py"))
        self.admission = caller_admission(self, self.root, self.environment)
        self.admission_started = True

    @property
    def gate_alert_address(self) -> str:
        record = staff.StaffSnapshot.decode(Path(self.environment["STAFF_FILE"]).read_text())
        return f"staff:{staff.require_duty_holder(record, staff.Duty.GATE_ALERTS).id}"

    def restore_fixture(self, folders: tuple[str, ...]) -> None:
        """Restore a clean private tree with only the test folders this case needs."""
        restart_admission = self.admission_started
        if restart_admission:
            self.admission.close()
        if self.fixture_root.exists():
            remove_tree(self.fixture_root)
        self.suites = folders
        if folders not in self.fixture_seeds:
            self.fixture_root.mkdir()
            self.build_fixture(self.fixture_root)
            snapshot = self.fixture_snapshot / str(len(self.fixture_seeds))
            self.save_fixture_seed(snapshot)
            self.fixture_seeds[folders] = GateFixtureSeed(snapshot, self.base, self.checkpoint)
        else:
            # Git worktree metadata has absolute paths. Each copy must return
            # to the seed's original path, with its private origin and refs.
            restore_seed(self.fixture_seeds[folders].snapshot, self.fixture_root)
        self.bind_fixture(self.fixture_root)
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_folders.conf",
                                 f"roots.build={self.fixture_root / 'build'}\n"
                                 + f"roots.build.natedev={self.fixture_root / 'build'}\n")
        self.configure_gate("program_first_peak_gib.gate=4\n")
        # The fixture tree has few sources. Extraction in the gate process costs less than
        # nine spawned workers; test_affected_modules covers the worker pool.
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "gate.conf", "affected_tests.extract.processes=1\n")
        seed = self.fixture_seeds[folders]
        self.base, self.checkpoint = seed.base, seed.checkpoint
        if restart_admission:
            self.admission = caller_admission(self, self.root, self.environment)

    @property
    def module_count(self) -> int:
        return len(self.suites) + int("lib" in self.suites)

    def configure_gate(self, overrides: str) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "build_admission.conf", overrides)

    def record_module_peaks(self, peaks: dict[str, float]) -> None:
        gate.save_measures(self.state / "runner" / "module_peak_mib.json", peaks)

    @contextlib.contextmanager
    def sampling_module_memory(self, attempts: dict[str, Sequence[float]]) -> Generator[list[gate.RunningGateJob]]:
        """Sample real, held modules with private per-attempt memory readings."""
        self.write(self.state / "sample-module-memory", "held")
        started: list[gate.RunningGateJob] = []
        counts: dict[str, int] = {}
        readings: dict[int, float] = {}
        sampled: set[int] = set()
        start = gate.start_gate_job

        def start_held(suite: str, path: Path, argv: list[str], repo: Path,
                       environment: dict[str, str], log: Path, *,
                       kind: gate.GateJobKind = gate.GateJobKind.TEST_MODULE) -> gate.RunningGateJob:
            job = start(suite, path, argv, repo, environment, log, kind=kind)
            started.append(job)
            if kind is gate.GateJobKind.TEST_MODULE:
                key = f"{suite}/{job.module}"
                values = attempts.get(key, (32.0,))
                number = counts.get(key, 0)
                readings[job.process.pid] = values[min(number, len(values) - 1)]
                counts[key] = number + 1
                wait_for_file(self.state / f"{job.process.pid}.memory-ready")
            return job

        def sample(roots: set[int]) -> dict[int, float]:
            result = {pid: readings.get(pid, 32.0) for pid in roots}
            result[os.getpid()] = sum(value for pid, value in result.items() if pid != os.getpid()) + 32.0
            for pid in roots & readings.keys():
                # The next sample releases a job even if the runner fails to stop it.
                if pid in sampled:
                    (self.state / f"{pid}.memory-done").touch()
                sampled.add(pid)
            return result

        with mock.patch.object(gate, "start_gate_job", side_effect=start_held), \
                mock.patch.object(gate, "process_memory_mib", side_effect=sample):
            yield started

    def bind_fixture(self, root: Path) -> None:
        self.root = root
        self.origin = self.root / "origin.git"
        self.checkout = self.root / "merge"
        self.unit = self.root / "unit"
        self.main = self.root / "main"
        self.bin = self.root / "tools/bin"
        self.state = self.root / "state"
        self.quiet_production = self.checkout / "quiet-production.md"
        home = self.root / "home"
        git_config = write_fixture_git_config(root.parent)
        self.environment = {
            **os.environ, **copies_environment(root, repository="origin"), **interpreter_cache_environment(root / "cache"),
            "REVIEW_LINKS_ROOT": str(self.root / "links"), "HOME": str(home), "STAFF_FILE": str(home / "staff.json"), "XDG_STATE_HOME": str(home / "state"),
            "CODEX_HOME": str(home / "codex"), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(git_config),
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            "GATE_TEST_STATE": str(self.state),
            # Children reuse dataclass code from a private root, never the shared /var/tmp cache.
            "CLAUDE_DATACLASS_CODE_ROOT": str(self.fixture_root.parent / "dataclass-code"),
            "TMPDIR": str(self.fixture_root.parent),
            "GATE_FIXTURE_TMP": str(self.fixture_root.parent),
            "GATE_TEST_REPO": str(SCRIPT.parents[2]),
            "GATE_PYTHON": str(self.bin / "suite-python"),
            "GATE_BASEDPYRIGHT": str(self.bin / "basedpyright"),
            "GATE_UV": str(self.bin / "uv"),
            "GATE_STATE_DIR": str(self.state / "runner"),
            "GATE_PASSED_DIR": str(self.state / "passes"),
            "BUILD_TARGETS_STATE_DIR": str(self.state / "build-targets"),
            "MAC_TEST_STATE_DIR": str(self.state / "mac-test"),
            "GATE_STYLE_SYNC": str(self.bin / "style_sync.py"),
            "BUILDLOG_SCOPE": "0",
            # A gate that runs as a detached run has its own slice; the fixture gate never has one.
            "DETACHED_RUN_SLICE": "",
            "BUILD_HOLD_DIR": str(self.root / "holders"),
            "BUILD_HOLD_RELEASE_DIR": str(self.root / "release"),
            "STAFF_FILE": str(self.root / "staff.json"),
            "UNIT_RUN_DIR": "", "UNIT_SESSION_DIR": "",
            "PLAN_DELEGATE_BOARD_DIR": "", "PLAN_DELEGATE_SESSION_DIR": "",
            # The calling showrunner is found from these update timers, never the live ones.
            "NOTIFIER_STATE_DIR": str(home / "notifier"),
            "SHOWRUNNER_STATE_DIR": str(home / ".local/state/showrunner"),
            **build_fixture_sessions("fixture-showrunner"),
        }
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            _ = self.environment.pop(key, None)
        self.environment["GATE_TEST_PYTHONPATH"] = self.environment.get("PYTHONPATH", "")
        readings = root / "memory"
        readings.mkdir(exist_ok=True)
        self.environment.update({key: value for key, value in fake_memory_readings(readings).items()
                                 if key != "CONF_DIR"})
        self.environment.update({
            "BUILDLOG_DIR": str(root / "buildlog"),
            "BUILDLOG_JOBSERVER_FIFO": str(root / "jobserver"),
            "BUILDLOG_CALL_ID": "", "BUILDLOG_CALLER": "gate",
            "NOTIFIER_SESSIONS_DIR": str(home / "sessions"),
        })
        # Each case needs its own FIFO after the snapshot is complete.
        if self.origin.exists():
            os.mkfifo(self.environment["BUILDLOG_JOBSERVER_FIFO"])
            descriptor = os.open(self.environment["BUILDLOG_JOBSERVER_FIFO"], os.O_RDWR | os.O_NONBLOCK)
            self.addCleanup(os.close, descriptor)
            _ = os.write(descriptor, b"+" * 31)
            # Set the private staff paths for this case. The seed already has the List.
            with isolated_staff_file(Path(self.environment["STAFF_FILE"]), self.environment):
                fixture_list_items(self.environment, 1, 2, 3, 4)

    def jobserver_tokens(self) -> bytes:
        """Read the private pool without changing the available slots."""
        descriptor = os.open(self.environment["BUILDLOG_JOBSERVER_FIFO"], os.O_RDWR | os.O_NONBLOCK)
        try:
            try:
                tokens = os.read(descriptor, 4096)
            except BlockingIOError:
                tokens = b""
            if tokens:
                self.assertEqual(os.write(descriptor, tokens), len(tokens))
            return tokens
        finally:
            os.close(descriptor)

    def supply_jobserver(self, tokens: bytes) -> None:
        descriptor = os.open(self.environment["BUILDLOG_JOBSERVER_FIFO"], os.O_RDWR | os.O_NONBLOCK)
        try:
            try:
                _ = os.read(descriptor, 4096)
            except BlockingIOError:
                pass
            if tokens:
                self.assertEqual(os.write(descriptor, tokens), len(tokens))
        finally:
            os.close(descriptor)

    @property
    def admission_directory(self) -> Path:
        return Path(self.environment["BUILDLOG_DIR"]) / "admission"

    def gate_history(self) -> list[dict[str, object]]:
        path = self.admission_directory / "anon_peaks.jsonl"
        return [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()] if path.exists() else []

    def occupy_memory_queue(self) -> wire.Admitted:
        request = self.admission.request(need=21 * admission_records.GIB, step="build")
        with self.admission.loop_turn():
            return only_admitted(self.admission.server.handle_request(request))

    def assert_gate_released(self) -> None:
        self.assertEqual(self.admission.server.reservations, {})
        self.assertEqual(self.admission.server.waiters, {})
        for suffix in ("reservation", "waiting", "max", "wave"):
            self.assertEqual(list(self.admission_directory.glob("*." + suffix)), [], suffix)

    @contextlib.contextmanager
    def observing_admission(self, observe: Callable[[admission_records.AdmissionWaitSnapshot], None]) -> Generator[None]:
        server = self.admission.server
        previous = server.reply_filter

        def observed(reply: wire.Reply) -> wire.Reply:
            if isinstance(reply, wire.Wait):
                observe(reply.snapshot)
            elif isinstance(reply, wire.Admitted):
                record = next(row for row in server.reservations.values() if row.reservation_id == reply.reservation)
                waiter = record.queue_waiter
                inputs = server.last_inputs
                result = server.last_result
                self.assertIsInstance(inputs, admission_records.QueueInputs)
                self.assertIsInstance(result, memory_admit.PassResult)
                assert isinstance(inputs, admission_records.QueueInputs)
                assert isinstance(result, memory_admit.PassResult)
                outcome = next(row for row in result.rows if row.owner == admission_records.waiter_owner(waiter))
                peak = admission_records.ExpectedPeak(reply.need, reply.source, waiter.get("need_runs", 0),
                    memory_admit.read_need_basis(waiter.get("need_basis")))
                available = inputs.host.available if isinstance(inputs.host, admission_records.HostMemory) else 0
                policy = server.last_policy
                assert isinstance(policy, admission_records.AdmissionPolicy)
                observe(admission_records.AdmissionWaitSnapshot(outcome.decision, peak, tuple(inputs.running),
                    available, record.repo, record.step, policy, server.last_diagnostics))
            return previous(reply)

        server.reply_filter = observed
        try:
            yield
        finally:
            server.reply_filter = previous

    def install_fixture_runner(self) -> None:
        _ = install_test_runner(self.checkout)

    def install_tool_runtime(self) -> None:
        shared = self.fixture_snapshot / "runtime"
        if not shared.is_dir():
            copy_runtime(shared / "tools")
            seal_runtime(shared)
        tools = self.bin.parent
        tools.mkdir()
        for folder in ("scripts", "config"):
            (tools / folder).symlink_to(shared / "tools" / folder, target_is_directory=True)

    def save_fixture_seed(self, snapshot: Path) -> None:
        copy_fixture_snapshot(self.fixture_root, snapshot)

    def build_fixture(self, root: Path) -> None:
        self.bind_fixture(root)
        self.install_tool_runtime()
        self.bin.mkdir()
        self.state.mkdir()
        _ = write_config_fixture(self.root / "config/buildlog.conf")
        for configuration in (self.root, Path(self.environment["CONF_DIR"])):
            _ = write_config_fixture(configuration / "gate.conf", GATE_TEST_SETTINGS)
            self.write(configuration / "mac_gate.conf", MAC_GATE_TEST_SETTINGS)
        # These tests prove gate behavior without a near deadline from their short jobs.
        history = Path(self.environment["BUILDLOG_DIR"])
        history.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(index.index_path_in(history))) as connection, connection:
            # Each schema statement commits alone; a disposable fixture skips the fsync of each commit.
            connection.execute("PRAGMA synchronous = OFF").close()
            connection.execute("PRAGMA journal_mode = MEMORY").close()
            index.create_schema(connection)
            # A full run's limit reads runs with its own job count, so seed every count a gate can use.
            vcpus = os.cpu_count() or 1
            connection.executemany("""INSERT INTO gate_runs
                (id, started_at, step, vcpus, max_jobs, status, aborted, selection, wall_s)
                VALUES (?, '2000-01-01', 'gate', ?, ?, 0, 0, 'full', 1000000)""",
                [(f"fixture-normal-{jobs}", vcpus, jobs) for jobs in range(1, vcpus + 1)]).close()
        (self.root / "home").mkdir()
        # A gate always names a production. List 2607: a merge with a change for an item needs a change list,
        # so the fixture production has one, found from its showrunner, and the List has the fixture items.
        self.write(self.quiet_production, "# Quiet production\n\n- **Change review:**\n")
        with isolated_staff_file(Path(self.environment["STAFF_FILE"]), self.environment):
            owner = fixture_member("showrunner", name="quiet", doc=staff.LiveDoc(remote.local_machine(), self.quiet_production))
            _ = staff.move_duty(staff.Duty.GATE_ALERTS, owner.id)
        _ = self.git(self.root, "init", "--bare", str(self.origin))
        _ = self.git(self.root, "init", "-b", "main", str(self.checkout))
        with (self.checkout / ".git/info/exclude").open("a", encoding="utf-8") as stream:
            _ = stream.write(f"\n/{self.quiet_production.name}\n")
        _ = self.git(self.checkout, "config", "user.name", "Merge Gate Fixture")
        _ = self.git(self.checkout, "config", "user.email", "gate@example.invalid")
        _ = self.git(self.checkout, "remote", "add", "origin", str(self.origin))
        self.write(self.checkout / "settings.json", '{"fixture": true}\n')
        self.write(self.checkout / "subject.txt", "base\n")
        self.write(self.checkout / "Cargo.toml", "[workspace]\n")
        self.write(self.checkout / "scripts" / "production" / "README.md", "Type-check fixture.\n")
        self.install_fixture_runner()
        shim = self.checkout / "scripts/lib/py"
        shim.parent.mkdir(parents=True, exist_ok=True)
        _ = shutil.copy2(SCRIPT.parents[1] / "lib/py", shim)
        write_nightly_child_fixture(self.checkout)
        for suite in self.suites:
            self.write(self.checkout / "scripts" / suite / "test_first.py", SUITE_MODULE)
        if "lib" in self.suites:
            self.write(self.checkout / "scripts" / "lib" / "test_second.py", SUITE_MODULE)
        self.write(self.checkout / ".gitignore", "__pycache__/\n")
        self.base = self.commit(self.checkout, "base")
        _ = self.git(self.checkout, "push", "-u", "origin", "main")
        _ = self.git(self.checkout, "checkout", "-b", "integration")
        _ = self.git(self.checkout, "push", "-u", "origin", "integration")
        _ = self.git(self.checkout, "worktree", "add", "-b", "unit-phase", str(self.unit))
        _ = self.git(self.checkout, "worktree", "add", str(self.main), "main")
        self.write(self.unit / "unit.txt", "checkpoint\n")
        self.checkpoint = self.commit(self.unit, "unit checkpoint")
        _ = self.git(self.unit, "push", "-u", "origin", "unit-phase")
        for name in ("basedpyright", "uv", "ssh", "suite-python", "style_sync.py", "systemd-run", "send.py"):
            self.write(self.bin / name, PY_TOOL_STUB if name.endswith(".py") else TOOL_STUB)
            (self.bin / name).chmod(0o755)
        with isolated_staff_file(Path(self.environment["STAFF_FILE"]), self.environment):
            fixture_list_items(self.environment, 1, 2, 3, 4)

    def write(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(content, encoding="utf-8")

    def assert_process_stopped(self, pid: int) -> None:
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        while True:
            try:
                state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
            # A process reaped between the open and the read is gone, so it is stopped.
            except (FileNotFoundError, ProcessLookupError):
                return
            if state == "Z":
                return
            if time.monotonic() >= deadline:
                self.fail(f"gate left running child {pid}")
            time.sleep(0.01)

    def git(self, checkout: Path, *arguments: str) -> str:
        # Every caller supplies one of this fixture's disposable paths explicitly.
        self.assertTrue(checkout.is_relative_to(self.root))
        result = subprocess.run(["git", "-C", str(checkout), *arguments],
                                env=self.environment, capture_output=True, text=True,
                                check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, (arguments, result.stdout, result.stderr))
        return result.stdout.strip()

    def commit(self, checkout: Path, subject: str, *, fixture_trailer: bool = True) -> str:
        if checkout == self.unit and fixture_trailer and "Change-Review:" not in subject:
            subject += "\n\nChange-Review: none — fixture"
        _ = self.git(checkout, "add", ".")
        _ = self.git(checkout, "commit", "-m", subject)
        return self.git(checkout, "rev-parse", "HEAD")

    def gate_run_records(self) -> list[GateRunRecord]:
        paths = sorted(Path(self.environment["BUILDLOG_DIR"]).glob("*/*.jsonl"))
        return [cast(GateRunRecord, cast(object, row))
                for row in sweep.build_log_rows(paths) if row.get("kind") == "gate_run"]

    def prepare_affected_subject(self) -> tuple[Path, str]:
        subject = self.checkout / "scripts/hooks/affected_subject.py"
        self.write(subject, "VALUE = 1\n")
        self.write(self.checkout / "scripts/hooks/test_first.py", "from scripts.hooks import affected_subject\n" + SUITE_MODULE)
        return subject, self.commit(self.checkout, "dependency fixture")

    def run_gate(self, *extra: str, checkpoint: str = "", previous: str = "",
                 ignored_signals: bool = False, callers_production: bool = False,
                 own_process: bool = False, forked: bool = False,
                 preamble: str = "") -> subprocess.CompletedProcess[str]:
        arguments = ["--repo", str(self.checkout),
             "--merge-branch", "integration", "--unit-branch", "unit-phase",
             "--checkpoint", checkpoint or self.checkpoint,
             "--previous-checkpoint", previous or self.base,
             "--unit", "fixture", "--phase", "l2",
             "--body", "Fixture checkpoint gate.",
             "--main-repo", str(self.main),
             *([] if callers_production or "--production" in extra else ["--production", "quiet"]),
             *extra]
        if self.suite_mode is gate.SuiteMode.TARGETED:
            arguments = ["--affected", "--repo", str(self.checkout), *extra]
        if forked:
            return self.run_gate_fork(*arguments, ignored_signals=ignored_signals, preamble=preamble)
        if own_process or ignored_signals:
            return subprocess.run(
                [*self.gate_command(ignored_signals=ignored_signals, preamble=preamble), *arguments], cwd=self.root,
                env=self.environment, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        # Restore the registry's state paths after each call.
        with contextlib.ExitStack() as scope:
            for name, value in {
                "NOTIFIER_STATE_DIR": Path(self.environment["NOTIFIER_STATE_DIR"]),
                "SHOWRUNNER_STATE_DIR": Path(self.environment["SHOWRUNNER_STATE_DIR"]),
            }.items():
                _ = scope.enter_context(mock.patch.object(showrunners, name, value))
            if "--promote" in arguments:
                promote = gate.promote

                def promote_after_collection(args: gate.GateArguments) -> None:
                    if not args.legacy_direct_main:
                        tip = self.git(self.origin, "rev-parse", f"refs/heads/{args.merge_branch}")
                        _ = self.save_ci_receipt(tip, production=args.production)
                    promote(args)

                _ = scope.enter_context(mock.patch.object(gate, "promote", side_effect=promote_after_collection))
            return invoke_cli(gate, lambda: prepared_gate_main(arguments), arguments,
                              self.environment, self.root)

    def gate_command(self, *, ignored_signals: bool = False, preamble: str = "") -> list[str]:
        source = "import sys, signal; "
        if ignored_signals:
            source += ("[signal.signal(sig, signal.SIG_IGN) for sig in "
                       "(signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)]; ")
        source += ("from scripts.production import gate; \n"
                   + "from pathlib import Path\nimport os\nfrom scripts.message import session_send\n"
                   + "session_send.SEND_SCRIPT = Path(os.environ['GATE_TEST_STATE']).parent / 'bin/send.py'\n"
                   + "from scripts.production.gate_test_support import prepared_gate_main\n"
                   + preamble + "\n"
                   + "raise SystemExit(prepared_gate_main(sys.argv[1:]))")
        return [str(SCRIPT.parents[1] / "lib/py"), "-c", source]

    def run_gate_fork(self, *arguments: str, ignored_signals: bool = False,
                      preamble: str = "") -> subprocess.CompletedProcess[str]:
        """Run the gate_command source in a forked child, without a new interpreter's imports."""
        from scripts.lib.command_locks import COMMAND_LOCKS
        from scripts.lib.fork_test_support import forked_main

        source = self.gate_command(ignored_signals=ignored_signals, preamble=preamble)[-1]

        def forget_parent_descriptors() -> None:
            # forked_main closes the parent's descriptors, as a new interpreter has none of them.
            _ = COMMAND_LOCKS.set(())

        def main() -> int:
            exec(compile(source, "<gate child>", "exec"), {"__name__": "__main__"})
            return 0

        return forked_main(main, ["-c", *arguments], self.environment, self.root,
                           timeout=TEST_HANG_GUARD_SECS, fork_guard=self.admission.loop_turn(),
                           prepare=forget_parent_descriptors)

    def run_promote_only(self, *extra: str, explicit_checkout: bool = True,
                         own_process: bool = False) -> subprocess.CompletedProcess[str]:
        arguments = [*(["--repo", str(self.checkout)] if explicit_checkout else []), "--merge-branch", "integration",
                     "--promote-only", "--main-repo", str(self.main),
                     *([] if "--production" in extra else ["--production", "quiet"]), *extra]
        if own_process:
            return subprocess.run(
                [str(SCRIPT.resolve().parents[1] / "lib" / "py"), str(SCRIPT), *arguments],
                cwd=self.root, env=self.environment, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        with contextlib.ExitStack() as scope:
            for name, value in {
                "NOTIFIER_STATE_DIR": Path(self.environment["NOTIFIER_STATE_DIR"]),
                "SHOWRUNNER_STATE_DIR": Path(self.environment["SHOWRUNNER_STATE_DIR"]),
            }.items():
                _ = scope.enter_context(mock.patch.object(showrunners, name, value))
            return invoke_cli(gate, lambda: gate.main(arguments), arguments, self.environment, self.root)

    def calls(self) -> list[ToolCall]:
        path = self.state / "tools.jsonl"
        return [cast(ToolCall, json.loads(line)) for line in path.read_text().splitlines()] if path.exists() else []

    def module_events(self) -> list[ModuleEvent]:
        path = self.state / "modules.jsonl"
        return [cast(ModuleEvent, json.loads(line)) for line in path.read_text().splitlines()] if path.exists() else []

    def pass_records(self) -> list[dict[str, object]]:
        path = Path(self.environment["GATE_PASSED_DIR"]) / "passed-trees.jsonl"
        return [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()] if path.exists() else []

    def write_nightly_red_marker(self) -> tuple[Path, str]:
        marker = Path(self.environment["GATE_STATE_DIR"]) / "full-required"
        notice = json.dumps({"tree": "red-tree", "at": "2026-10-29T00:00:00+00:00"})
        self.write(marker, notice)
        return marker, notice

    def clear_gate_events(self) -> None:
        for name in ("modules.jsonl", "tools.jsonl", "types-ran"):
            (self.state / name).unlink(missing_ok=True)

    def assert_all_modules_started(self) -> None:
        starts = [(row["suite"], row["module"]) for row in self.module_events() if row["event"] == "start"]
        self.assertCountEqual(starts, [(suite, "test_first.py") for suite in self.suites]
                              + ([("lib", "test_second.py")] if "lib" in self.suites else []))

    def assert_not_pushed(self) -> None:
        self.assertEqual(self.git(self.origin, "rev-parse", "integration"), self.base)

    def assert_refused_before_gate(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_not_pushed()
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.module_events(), [])

    def checkpoint_commit(self, message: str) -> str:
        """A checkpoint(...) commit on the unit branch, dated after the Change-Review rule landed."""
        _ = registered_fixture_image(Path(self.environment["REVIEW_LINKS_ROOT"]), "012345abcdef")
        self.write(self.unit / "visible.txt", message)
        _ = self.git(self.unit, "add", ".")
        self.environment["GIT_COMMITTER_DATE"] = "2026-10-15T12:00:00-04:00"
        try:
            _ = self.git(self.unit, "commit", "-m", message)
        finally:
            del self.environment["GIT_COMMITTER_DATE"]
        _ = self.git(self.unit, "push", "origin", "unit-phase")
        return self.git(self.unit, "rev-parse", "HEAD")

    def review_list(self) -> tuple[Path, Path]:
        """A change-review list holding C7, and the production doc that names it."""
        review = Path(self.environment["HOME"]) / "rust/hanadocs/change-review/change-review - fixture-showrunner.md"
        self.write(review, "## To review\n\n| # | Change | Merged | On the Mac build | How to check |\n"
                   + "| --- | --- | --- | --- | --- |\n| C7 | old | 2026-10-14 | yes | - |\n")
        doc = self.checkout / "production.md"
        with (self.checkout / ".git/info/exclude").open("a", encoding="utf-8") as stream:
            _ = stream.write(f"\n/{doc.name}\n")
        self.write(doc, f"# p\n\n## Production Context\n\n- **Change review:** `{review}`\n")
        # The quiet production merges into the same branch. With a list of its own it would take this merge.
        self.write(self.quiet_production, "# Quiet production\n")
        with isolated_staff_file(Path(self.environment["STAFF_FILE"]), self.environment):
            _ = fixture_member("showrunner", name="fixture-showrunner", doc=staff.LiveDoc(remote.local_machine(), doc))
            # The fixture unit runs phase l2, so its change goes on List item L2.
            fixture_list_items(self.environment, 2)
        return review, doc

    def save_ci_receipt(self, tip: str, *, production: str = "quiet",
                        policy: PromotionCiPolicy = "standard") -> Path:
        with isolated_staff_file(Path(self.environment["STAFF_FILE"]), dict(self.environment)):
            record = staff.snapshot()
            document = change_review.production_doc(production, record=record)
            owner = unit_lookup.doc_owner(document, record)
        state = Path(self.environment["SHOWRUNNER_STATE_DIR"]) / owner.id / "session/waiting_state"
        receipt = state / "ci_points.json"
        self.write(receipt, json.dumps({"count": 1, "tip": tip, "policy": policy}))
        return receipt

    def publish_for_promotion(self) -> gate.GateArguments:
        _ = self.git(self.checkout, "merge", "--ff-only", "unit-phase")
        _ = self.git(self.checkout, "push", "origin", "integration")
        tip = self.git(self.origin, "rev-parse", "refs/heads/integration")
        _ = self.save_ci_receipt(tip)
        return gate.GateArguments(main_repo=str(self.main), merge_branch="integration", production="quiet")

    @contextlib.contextmanager
    def release_lock_held_by_child(self) -> Generator[subprocess.Popen[str], None, None]:
        lock = Path(self.environment["BUILD_HOLD_RELEASE_DIR"]) / "release.lock"
        self.write(lock, "")
        ready = self.state / "release-lock-held"
        source = """import fcntl, signal, sys
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_DFL)
with Path(sys.argv[1]).open("r+") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    Path(sys.argv[2]).touch()
    sys.stdin.readline()
    fcntl.flock(lock, fcntl.LOCK_UN)
"""
        process = subprocess.Popen(
            [sys.executable, "-c", source, str(lock), str(ready)], env=self.environment,
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            wait_for_file(ready)
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
