"""Shared real verification, hold state and seeded tools for hold wait tests."""

from __future__ import annotations

from scripts.lib.process_supervisor import ManagedProcess, launch as launch_process

from scripts.lib.helper_tree_test_support import VERIFY_HELPERS, copy_helpers

from scripts.lib.checkout_test_support import fixture_shim_source

from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_pressure_reading

from scripts.build_queue.admission_test_support import (
    AdmissionFixture, caller_admission, caller_provider_controls, private_caller_provider,
)
from scripts.build_queue import admission_protocol as wire, placement

import json
import os
import select
import shutil
import selectors
import subprocess
import sys
import tempfile
import threading
import textwrap
import time
import unittest
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import ClassVar, Literal, TypedDict, cast, override
from unittest import mock

from scripts.build_hold import build_hold
from scripts.direct.recorder_fixture import invoke_recorder, record_wait_workers
from scripts.production import staff
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.direct.verify_mac_offload_test_support import (
    VerifyMacOffloadFixture, CallRecord, CARGO_STUB, hold_recorder_exits, install_fixed_cargo, wait_for_marker_exit,
)
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import inotify
from scripts.lib.release_waiter import RELEASE_CHANGES, LocalReleaseEvents, local_release_waiter
from scripts.lib.build_folders_test_support import tool_folders
from scripts.lib.fixture_test_support import clean_up_fixture, register_fixture_class_cleanup, set_up_fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS, write_process_tree
from scripts.lib.shell_test_support import shell_functions


VERIFY = Path(__file__).with_name("verify.sh")

TARGETS = VERIFY.parent.parent / "build_targets" / "build_targets.py"

INVOKE = VERIFY.parent.parent / "lint" / "invoke.sh"

CYCLE_ID = "c" * 32


VERIFY_WAITING = "; waiting (tests that can run on the Mac"

LINT_STEP = 'set -euo pipefail; source "$1"; sweep_after_step() { :; }; run_once cargo check'

LINT_STEP_PROBE = ('set -euo pipefail; source "$1"; probe=$2; sweep_after_step() { :; }; '
                   + 'cargo() { sh -c \'printf "%s|%s" "${BUILDLOG_CALL_ID-}" "${BUILDLOG_HOLD_CALL_ID-}"\' > "$probe"; '
                   + 'command cargo "$@"; }; run_once cargo check')

class WaitObservation(TypedDict):
    total: str
    waits: list[str]
    directory: str

class StepObservation(TypedDict):
    start: str
    mem_wait: str
    arguments: list[str]

class CallWithHoldWait(CallRecord):
    hold_wait_s: float

def read_cycle_file(path: Path) -> build_hold.HoldCycle:
    return cast(build_hold.HoldCycle, json.loads(path.read_text()))


def wait_for_verify_state(ready: Callable[[], bool], directory: Path, process: ManagedProcess[str],
                          what: str) -> None:
    """Wait for the fixture state or the caller's exit."""
    wait_until(lambda: ready() or process.poll() is not None, directory, processes=(process,))
    if not ready():
        raise AssertionError(f"verify exited {process.returncode} before {what}")


def install_release_check(environment: dict[str, str], check: Path, state: Path, source: str) -> None:
    """Replace the check that runs in each wait between two requests. Call this before verify.sh starts."""
    _ = check.write_text(source)
    environment.update(VERIFY_LOCAL_RELEASE_WAIT_SCRIPT=str(check),
                       TEST_WAIT_EPISODE=str(state / "hold-episode"),
                       TEST_WAIT_READY=str(state / "hold-ready"))


def wait_for_hold(admission: AdmissionFixture, environment: Mapping[str, str], process: ManagedProcess[str],
                  shell: int) -> None:
    """Keep Verify in wait.sh with its traps set until a signal comes. Call this after the wait starts.

    Verify and wait.sh replace each other with exec. Bash has no traps for about 5 ms during each exec, so a
    stop signal in that gap ends Verify with no cleanup. The product still has this gap.

    wait.sh sets its traps before it opens the start gate of its child, and it waits for the end of that child.
    The hold runs in the child. Thus the ready file proves that the exec is complete and that no other can start.
    """
    episode, ready = Path(environment["TEST_WAIT_EPISODE"]), Path(environment["TEST_WAIT_READY"])

    def name_waiting_episode(reply: wire.Reply) -> wire.Reply:
        if isinstance(reply, wire.PlacementWait):
            _ = episode.write_text(reply.episode)
        return reply

    admission.server.reply_filter = name_waiting_episode
    try:
        wait_for_verify_state(ready.exists, ready.parent, process, "the hold started")
    except TimeoutError:
        write_process_tree("verify signal hold")
        raise AssertionError(f"The hold did not start for the verify.sh shell {shell}. " + (
            f"The service told episode {episode.read_text()} to wait, but no program held it." if episode.exists()
            else "The service sent no wait reply after the wait started.")) from None


@contextmanager
def local_hold_environment(environment: Mapping[str, str]) -> Generator[None, None, None]:
    """Restore changed keys without clearing the admission reader's environment."""
    from scripts.build_targets import build_targets

    previous_values = {name: os.environ[name] for name in environment if name in os.environ}
    try:
        os.environ.update(environment)
        with hold_recorder_exits(), mock.patch.object(build_targets, "tell_wait_holder"):
            yield
    finally:
        for name in environment:
            if name in previous_values:
                os.environ[name] = previous_values[name]
            else:
                _ = os.environ.pop(name, None)


def grant_call(path: Path) -> None:
    release = path.parent.parent
    with local_hold_environment({
        "BUILD_HOLD_DIR": str(release.parent / "build-hold"),
        "BUILD_HOLD_RELEASE_DIR": str(release),
        "STAFF_FILE": str(release.parent / "staff.json"),
    }), mock.patch.object(build_hold, "socket_for", return_value=build_hold.RecipientLive("/test/socket")), \
         mock.patch.object(build_hold, "send_release", return_value=build_hold.ReleaseDelivered()):
        holders = build_hold.read_holders(build_hold.holder_directory())
        assert isinstance(holders, build_hold.ActiveHolders)
        for holder in holders.holders:
            _ = build_hold.release_cycle(build_hold.holder_directory(), holder.key)

def change_cycle(path: Path, change: Callable[[build_hold.HoldCycle], None]) -> None:
    release = path.parent.parent
    with local_hold_environment({
        "BUILD_HOLD_DIR": str(release.parent / "build-hold"),
        "BUILD_HOLD_RELEASE_DIR": str(release),
        "STAFF_FILE": str(release.parent / "staff.json"),
    }), build_hold.release_lock():
        cycle = build_hold.read_cycle()
        assert not isinstance(cycle, build_hold.NoCycle)
        change(cycle)
        build_hold.save_cycle(cycle)

@contextmanager
def release_registered_call(path: Path) -> Generator[None, None, None]:
    stop = threading.Event()
    failures: list[BaseException] = []
    root = path.parents[2]
    stopped = root / ".release-fixture-stopped"

    def release() -> None:
        try:
            with local_release_waiter(root, root, RELEASE_CHANGES | inotify.IN_MODIFY) as events:
                deadline = time.monotonic() + TEST_HANG_GUARD_SECS
                while True:
                    # Watch all existing descendants before checking; watching
                    # parents discovers directories that appear during startup.
                    events.arm()
                    if isinstance(events, LocalReleaseEvents):
                        for directory in root.rglob("*"):
                            if directory.is_dir() and not directory.is_symlink():
                                try:
                                    _ = inotify.add_watch(events.descriptor, directory, events.mask)
                                except FileNotFoundError:
                                    continue
                    if stop.is_set():
                        return
                    holds = tool_folders(root, "verify", nested=True)
                    queued = any(any(hold.glob("placement-*.json.queued")) or (hold / "waiter").exists()
                                 for hold in holds)
                    if path.exists() and queued:
                        grant_call(path)
                        return
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("the registered hold call never queued its placement")
                    if isinstance(events, LocalReleaseEvents):
                        # Read every subscribed directory event, including the
                        # nested waiter and the stop marker; production's
                        # hold-only name filter is deliberately narrower.
                        readable, _, _ = select.select([events.descriptor], [], [], remaining)
                        if readable:
                            _ = os.read(events.descriptor, 65536)
                    else:
                        events.wait(remaining)
        except BaseException as error:
            failures.append(error)

    worker = threading.Thread(target=release)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        stopped.touch()
        worker.join(timeout=TEST_HANG_GUARD_SECS)
        stopped.unlink(missing_ok=True)
        if worker.is_alive():
            raise AssertionError("Release fixture did not stop")
        if failures:
            raise AssertionError("Release fixture failed") from failures[0]



class VerifyHoldTools(VerifyMacOffloadFixture):
    """The existing shell contract, seeded once by each hold test class."""

    fixture_root: ClassVar[Path]
    fixture_seed: ClassVar[Path]
    fixture_environment: ClassVar[dict[str, str]]

    @classmethod
    @override
    def setUpClass(cls, *, fixture_parent: Path | None = None) -> None:
        # Copy files before starting the admission server for each test.
        builder = VerifyMacOffloadFixture()
        cls.addClassCleanup(clean_up_fixture, builder)
        builder.root = Path(builder.enterContext(tempfile.TemporaryDirectory(prefix="verify-hold-tools-", dir=fixture_parent)))
        builder.build_fixture()
        _ = copy_helpers(builder.home, "scripts/astra", "scripts/accounts")
        cls.fixture_root = builder.root
        seed_directory = cls.enterClassContext(tempfile.TemporaryDirectory(prefix="verify-hold-seed-", dir=fixture_parent))
        cls.fixture_seed = Path(seed_directory) / "seed"
        # These tests select a known interpreter, including recorder observers.
        # Version discovery is the lib/py suite's boundary. Preserve every
        # requested script and its real process, without a probe before each.
        library = builder.home / ".claude/scripts/lib"
        _ = copy_helpers(builder.home, *VERIFY_HELPERS)
        builder.write_executable(library / "py", fixture_shim_source())
        (builder.root / "unit").mkdir()
        cls.fixture_environment = {
            **builder.environment,
            "IN_NIX_SHELL": "pure",
            "UNIT_DETACHED_RUN": "1",
            "ROSTER_RUN_ROOT": str(builder.root / "unit"),
            "UNIT_RUN_ROOT": str(builder.root / "unit"),
            "SCRATCH_ROOT": str(builder.root / "scratch"),
        }
        _ = shutil.copytree(cls.fixture_root, cls.fixture_seed, symlinks=True)
        shutil.rmtree(cls.fixture_root)

    @override
    def setUp(self) -> None:
        self.root: Path = self.fixture_root
        self.addCleanup(shutil.rmtree, self.root)
        _ = shutil.copytree(self.fixture_seed, self.root, symlinks=True)
        self.addCleanup(self.assert_nothing_outlives)
        self.home: Path = self.root / "home"
        self.verify_script: Path = self.home / ".claude/scripts/direct/verify.sh"
        self.bin_directory: Path = self.root / "bin"
        self.board: Path = self.root / "board"
        self.runner: Path = self.root / "runner.py"
        self.runner_state: Path = self.root / "runner-state"
        self.cargo_events_path: Path = self.root / "cargo-events.jsonl"
        self.environment: dict[str, str] = self.fixture_environment.copy()
        # The class owns the bytecode cache. Each test restores source at the same path and mtime.
        self.environment["PYTHONPYCACHEPREFIX"] = str(self.fixture_seed.parent / "bytecode")
        _ = self.environment.pop("PYTHONDONTWRITEBYTECODE", None)
        admission = caller_admission(self, self.root, self.environment)
        admission.configure(waiting_pass_seconds=0.05)
        self.placement_policy: dict[str, str] = {}
        admission.server.host_probe = lambda key: private_caller_provider(
            admission, {**self.environment, **self.placement_policy}, key)
        controls = caller_provider_controls(self, admission)
        self.provider_observations: list[placement.HostEvidenceKey] = controls.observations

    @override
    def stop_verify(self, process: subprocess.Popen[str] | ManagedProcess[str]) -> None:
        # Stop owned processes before draining pipes that a descendant can hold open.
        if process.poll() is None or any(
            stream is not None and not stream.closed for stream in (process.stdout, process.stderr)
        ):
            super().stop_verify(process)


class VerifyHoldWaitFixture(unittest.TestCase):
    fixture: VerifyHoldTools

    cycle_file: Path = Path()

    @override
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture = VerifyHoldTools("runTest")
        self.wait_diagnostics: dict[int, str] = {}
        self.wait_output: dict[int, str] = {}

    @classmethod
    @override
    def setUpClass(cls, *, fixture_parent: Path | None = None) -> None:
        register_fixture_class_cleanup(cls.addClassCleanup, VerifyHoldTools).setUpClass(fixture_parent=fixture_parent)

    @override
    def setUp(self) -> None:
        _ = set_up_fixture(self.addCleanup, self.fixture)
        root = self.fixture.root
        pressure = root / "memory-pressure"
        write_pressure_reading(pressure)
        self.cycle_file = root / "release" / CYCLE_ID / "cycle.json"
        self.fixture.environment.update({
            "CLAUDE_PYTHON": "",
            "BUILDLOG_DIR": str(root / "buildlog"),
            "BUILDLOG_MEMORY_PRESSURE": str(pressure),
            "BUILD_HOLD_RELEASE_DIR": str(root / "release"),
            "STAFF_FILE": str(root / "staff.json"),
            "UNIT_RUN_DIR": "", "UNIT_SESSION_DIR": "",
            "UNIT_TEAM_ROLE": "", "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": "",
            "NOTIFIER_SESSIONS_DIR": str(root / "sessions"),
            "MAC_TEST_STATE_DIR": str(root / "mac-state"),
            "BUILD_TARGETS_POLL_S": "0.01", "BUILD_TARGETS_NOW": "",
            "TEST_RUNNER_MAC": "declined", "TEST_RUNNER_STATUS": "75",
            "BUILDLOG_HOLD_WAIT_FILE": "",
            "BUILDLOG_HOLD_WAITER_FILE": "",
        })

    def run_unblocked_step(self, command: str) -> subprocess.CompletedProcess[str]:
        """Call the real hold checks, command launcher, and call recorder."""
        install_fixed_cargo(self.fixture.bin_directory / "cargo")
        script = self.fixture.root / "unblocked-step.sh"
        _ = script.write_text('set -eo pipefail\nsource "$1"\n'
            + 'eval "$(declare -f build_hold_wait_local | sed \'1s/build_hold_wait_local/build_hold_wait_local_only/\')"\n'
            + shell_functions(VERIFY, "verify_helper", "publish_step_state", "step_state", "phase_wait_start", "phase_wait_finish",
                              "build_hold_wait_local", "collect_routing_wait", "collect_hold_wait", "note_event")
            + '''
PY=$HOME/.claude/scripts/lib/py
CMD=$2 ARGS=(sample) CALL_NOTED=0 CACHE_DIR=""
STEP_RECORD_ACTIVE=0 PHASE_WAIT_SESSION="" ROUTING_WAIT_STARTED=""
TOKEN_HELD=0 TEST_BUILD_INPUTS_READY=0
HOLD_WAIT_DIR=$TEST_HOLD_DIRECTORY
mkdir -p "$HOLD_WAIT_DIR"
export BUILDLOG_CALL_ID="direct-hold-$$" BUILDLOG_CALLER=verify BUILDLOG_SYNC=1
export BUILDLOG_HOLD_WAIT_FILE="$HOLD_WAIT_DIR/seconds" BUILDLOG_HOLD_WAIT_S=0
BUILDLOG_MAC="" BUILDLOG_MAC_HOLDER="" BUILDLOG_MAC_REASON="" BUILDLOG_MAC_S=""
BUILDLOG_MAC_COPY="" BUILDLOG_MAC_COPY_S="" BUILDLOG_MAC_COPY_COUNT="" BUILDLOG_MAC_COPY_NATEDEV_S=""
status=0
if [[ "$CMD" == check ]]; then
    run_once cargo check || status=$?
else
    run_once cargo nextest run || status=$?
fi
note_event ran 0 0 0 0 "$status"
exit "$status"
''')
        return subprocess.run(["bash", str(script), str(INVOKE), command], cwd=self.fixture.root,
            env={**self.fixture.environment, "TEST_HOLD_DIRECTORY": str(self.fixture.root / "direct-hold")},
            capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)

    def hold(self, key: str = "hana", *, purpose: str = "render checks") -> None:
        holders = Path(self.fixture.environment["BUILD_HOLD_DIR"])
        holders.mkdir(exist_ok=True)
        now = datetime.now().astimezone().isoformat()
        _ = (holders / key).write_text(json.dumps({"holder": "hana", "since": now, "for": purpose, "release_eta": "unknown"}))
        self.cycle_file.parent.mkdir(parents=True, exist_ok=True)
        _ = (self.cycle_file.parent.parent / "current").write_text(CYCLE_ID)
        cycle: build_hold.HoldCycle = {
            "id": CYCLE_ID, "opened_at": now, "release_started_at": "",
            "holders": {"hana": {"since": now, "released_at": ""}},
            "recipients": {}, "entries": [],
        }
        _ = self.cycle_file.write_text(json.dumps(cycle))

    def start(self, *arguments: str) -> ManagedProcess[str]:
        process = self.fixture.start_verify(*arguments)
        self.addCleanup(self.stop_process, process)
        return process

    def stop_process(self, process: ManagedProcess[str]) -> None:
        self.fixture.stop_verify(process)

    def start_memory_queued_lint(self) -> ManagedProcess[str]:
        """Keep the real admission client waiting behind a private memory limit."""
        admission = caller_admission(self.fixture, self.fixture.root, self.fixture.environment)
        with admission.loop_turn():
            _ = admission.occupy_host()
            admission.free(0)
        _ = Path(self.fixture.environment["LINT_CONFIG_READER"]).write_text(
            'lint_config_enabled() { [[ "$1" == clippy ]]; }\n'
            + 'lint_config_skip_notice() { :; }\n')
        self.fixture.environment.update({
            "UNIT_RUN_DIR": str(self.fixture.board), "BUILDLOG_SYNC": "1",
            "LINT_SKIP_SWEEP": "1",
        })
        process = self.start("lint", "sample")
        self.wait_for_call(process, "waiting for memory since")
        return process

    def memory_queue_pids(self) -> set[int]:
        admission = caller_admission(self.fixture, self.fixture.root, self.fixture.environment)
        with admission.loop_turn():
            return {waiting.request.owner.pid for waiting in admission.server.waiters.values()}

    def wait_for_owned_exit(self, process: ManagedProcess[str], timeout: float) -> set[int]:
        return wait_for_marker_exit(self.fixture.child_marker(), timeout, guardian=process.session_id)

    def wait_for_call(self, process: ManagedProcess[str], announcement: str = VERIFY_WAITING) -> None:
        self.wait_for_waiting_diagnostic(process, announcement)

    def wait_for_waiting_diagnostic(self, process: ManagedProcess[str],
                                    announcement: str = VERIFY_WAITING) -> None:
        # Registration precedes the first waiting announcement. Releasing before
        # that announcement can legitimately record zero waiting seconds.
        assert process.stderr is not None
        assert process.stdout is not None
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        captured = self.wait_diagnostics.get(process.pid, "")
        output = self.wait_output.get(process.pid, "")
        with selectors.DefaultSelector() as events:
            _ = events.register(process.stderr, selectors.EVENT_READ)
            _ = events.register(process.stdout, selectors.EVENT_READ)
            while announcement not in captured + output:
                remaining = deadline - time.monotonic()
                ready = events.select(max(0, remaining))
                if remaining <= 0 or not ready:
                    write_process_tree("verify hold wait announcement")
                    self.fail("Verification never announced its registered hold wait")
                for key, _ in ready:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        _ = events.unregister(key.fd)
                        if not events.get_map():
                            self.fail(f"Verification exited before waiting: {output + captured}")
                        continue
                    if key.fd == process.stderr.fileno():
                        captured += chunk.decode("utf-8")
                        self.wait_diagnostics[process.pid] = captured
                    else:
                        output += chunk.decode("utf-8")
                        self.wait_output[process.pid] = output

    def finish(self, process: ManagedProcess[str]) -> tuple[int, str]:
        try:
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        except subprocess.TimeoutExpired:
            write_process_tree("verify hold wait finish")
            raise
        return process.wait(), self.wait_output.pop(process.pid, "") + output + self.wait_diagnostics.pop(process.pid, "") + errors

    def set_hold_routing(self, runs_on: Literal["natedev_only", "any_target"]) -> None:
        targets = "natedev" if runs_on == "natedev_only" else "natedev,mac"
        settings = Path(self.fixture.environment["MAC_TEST_CONFIG"])
        _ = (self.fixture.root / "build_targets.conf").write_text(
            f"targets={targets}\nkind.natedev=local\nplatform.natedev=linux\nenabled.natedev=on\n"
            + f"kind.mac=ssh\nplatform.mac=macos\nsettings.mac={settings.name}\nenabled.mac=on\n"
            + f"lanes.natedev.{self.fixture.root.name.lower()}=99\n"
            + f"lanes.mac.{self.fixture.root.name.lower()}=1\nlanes.natedev.fixture=99\n"
            + UNREACHABLE_WAIT_FIXTURE)
        self.fixture.environment["BUILD_TARGETS_SCRIPT"] = str(TARGETS)

    def record_phase(self) -> Path:
        return self.record_phase_for_worker("fixture-impl")

    def record_phase_for_worker(self, runner_worker: str) -> Path:
        session = self.fixture.root / "unit-run"
        runner = staff.caller_identity()
        impl = (runner if runner_worker == "fixture-impl" else "") or fixture_runtime_id("thread-impl")
        record_wait_workers(self.fixture.root, session, self.fixture.environment, {"fixture-impl": "thread-impl"},
                            runtime_ids={"fixture-impl": impl})
        self.fixture.environment.update({"UNIT_RUN_DIR": str(session), "UNIT_PHASE_ID": "closed-server-phase",
                                         "UNIT_TEAM_ROLE": "impl", "CODEX_THREAD_ID": impl,
                                         "UNIT_PASS_OWNER": "launcher",
                                         "UNIT_HISTORY_DIR": str(self.fixture.root / "history"),
                                         "UNIT_SYNC_WRITES": "0", "CLAUDE_PROBE_SESSION": ""})
        for arguments in (
            ["start-run", "--session-dir", str(session), "--working-dir", str(self.fixture.root),
             "--main-family", "codex", "--main-model", "fixture", "--main-effort", "high",
             "--main-session-id", fixture_runtime_id("fixture-director")],
            ["start-phase", "--session-dir", str(session), "--phase-id", "6", "--phase-title", "Hold"],
            ["start-pass", "--session-dir", str(session), "--phase-id", "6", "--pass-kind", "impl",
             "--activity", "verify", "--called-task", "direct.impl", "--called-family", "codex",
             "--called-model", "fixture", "--worker-name", "fixture-impl"],
        ):
            result = invoke_recorder(arguments, self.fixture.environment, self.fixture.root)
            self.assertEqual(result.returncode, 0, result.stderr)
        return self.fixture.root / "history" / "runs" / f"{session.name}.jsonl"

    def assert_wait_follows_worker_thread(self, worker_name: str) -> None:
        history = self.record_phase_for_worker(worker_name)
        session = Path(self.fixture.environment["UNIT_RUN_DIR"])
        runner = staff.caller_identity() or fixture_runtime_id("thread-test")
        record_wait_workers(self.fixture.root, session, self.fixture.environment,
                            {worker_name: "thread-test"}, runtime_ids={worker_name: runner})
        for arguments in (
            ["start-phase", "--session-dir", str(session), "--phase-id", "7", "--phase-title", "Test"],
            ["start-pass", "--session-dir", str(session), "--phase-id", "7", "--pass-kind", "test",
             "--activity", "verify", "--called-task", "direct.test", "--called-family", "codex",
             "--called-model", "fixture", "--worker-name", worker_name],
        ):
            result = invoke_recorder(arguments, {**self.fixture.environment, "UNIT_TEAM_ROLE": "test"}, self.fixture.root)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.fixture.environment["CODEX_THREAD_ID"] = runner
        self.hold()
        process = self.start("test", "sample", "--local", "worker attribution", "--filter", "smoke")
        self.wait_for_call(process)
        grant_call(self.cycle_file)
        code, output = self.finish(process)
        self.assertEqual(code, 0, output)
        rows = [cast(dict[str, object], json.loads(line)) for line in history.read_text().splitlines()]
        worker_pass, = [row for row in rows if row["event_type"] == "pass_started" and row["worker_name"] == worker_name]
        started, = [row for row in rows if row["event_type"] == "wait_started"]
        finished, = [row for row in rows if row["event_type"] == "wait_finished"]
        for wait in (started, finished):
            self.assertEqual((wait["phase_id"], wait["phase_instance_id"], wait["pass_instance_id"],
                              wait["worker_name"], wait["owner_session"]),
                             ("7", worker_pass["phase_instance_id"], worker_pass["pass_instance_id"], worker_name, runner))

    def count_python_starts(self) -> Path:
        starts = self.fixture.root / "python-starts"
        self.fixture.environment.update({"TEST_PYTHON_STARTS": str(starts), "TEST_REAL_PYTHON": sys.executable})
        self.fixture.environment["VERIFY_PY_TRACE"] = str(self.fixture.root / "helper-starts")
        self.fixture.write_executable(self.fixture.bin_directory / "python3", '''import json, os, sys
from pathlib import Path
with Path(os.environ["TEST_PYTHON_STARTS"]).open("a") as output:
    output.write(json.dumps(sys.argv[1:]) + chr(10))
from scripts.lib.checkout_test_support import restore_startup_environment
restore_startup_environment()
os.execv(os.environ["TEST_REAL_PYTHON"], [os.environ["TEST_REAL_PYTHON"], *sys.argv[1:]])
''')
        return starts

    def hold_commands(self, starts: Path) -> list[list[str]]:
        commands: list[list[str]] = []
        calls = [cast(list[str], json.loads(line))
                 for line in starts.read_text().splitlines()] if starts.exists() else []
        trace = Path(self.fixture.environment["VERIFY_PY_TRACE"] + ".calls")
        if trace.exists():
            calls.extend(line.split("\t") for line in trace.read_text().splitlines())
        for arguments in calls:
            if (len(arguments) < 2 or Path(arguments[0]).name not in {"build_targets.py", "build_hold.py"}
                    or arguments[1] in {"eligible", "constraints", "submitting-session", "source-key",
                                        "assigned-info", "reserve", "recover-reservation", "release-wait"}):
                continue
            arguments[0] = Path(arguments[0]).name
            for option, replacement in (("--call-id", "c1"), ("--pid", "<pid>"), ("--cycle-id", CYCLE_ID)):
                if option in arguments:
                    arguments[arguments.index(option) + 1] = replacement
            commands.append(arguments)
        return commands

    def recorded_hold_wait(self) -> float:
        row = cast(CallWithHoldWait, self.fixture.call_records()[-1])
        return row["hold_wait_s"]

    def start_lint_step(self, caller: str, extra: dict[str, str] | None = None,
                        probe: Path | None = None) -> ManagedProcess[str]:
        """One compiling lint step, as `caller` runs it: no BUILDLOG_CALL_ID."""
        shell = [LINT_STEP_PROBE, "bash", str(INVOKE), str(probe)] if probe else [LINT_STEP, "bash", str(INVOKE)]
        process = self.enterContext(launch_process(
            ["bash", "-c", *shell],
            cwd=self.fixture.root, env={**self.fixture.environment, "BUILDLOG_CALLER": caller,
                                        "BUILDLOG_CALL_ID": "", **(extra or {})},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ))
        self.addCleanup(self.stop_process, process)
        return process

    def observe_waits(self) -> Path:
        observer = self.fixture.root / "python-observer"
        self.fixture.write_executable(observer, '''import json, os, sys
from pathlib import Path
if os.environ.get("TEST_PYTHON_STARTS"):
    with Path(os.environ["TEST_PYTHON_STARTS"]).open("a") as output:
        output.write(json.dumps(sys.argv[1:]) + chr(10))
from scripts.lib.checkout_test_support import restore_startup_environment
restore_startup_environment()
os.execv(os.environ["TEST_REAL_PYTHON"], [os.environ["TEST_REAL_PYTHON"], *sys.argv[1:]])
''')
        recorder = self.fixture.home / ".claude/scripts/buildlog/record.py"
        source = recorder.read_text()
        observation_code = '''
if sys.argv[1:2] == ["step"]:
    with Path(os.environ["TEST_STEP_OBSERVATIONS"]).open("a") as output:
        output.write(json.dumps({"start": sys.argv[3], "mem_wait": os.environ.get("BUILDLOG_MEM_WAIT_S", ""), "arguments": sys.argv[8:]}) + chr(10))
if sys.argv[1:2] == ["call"]:
    path = Path(os.environ["BUILDLOG_HOLD_WAIT_FILE"])
    Path(os.environ["TEST_WAIT_OBSERVATION"]).write_text(json.dumps({"total": os.environ.get("BUILDLOG_HOLD_WAIT_S", ""), "waits": path.read_text().splitlines() if path.exists() else [], "directory": str(path.parent)}))
'''
        anchor = "    return real_record()\n"
        assert source.count(anchor) == 1
        _ = recorder.write_text(source.replace(anchor, textwrap.indent(observation_code, "    ") + anchor))
        observation = self.fixture.root / "wait-observation"
        self.fixture.environment.update({"CLAUDE_PYTHON": str(observer), "TEST_REAL_PYTHON": sys.executable, "TEST_WAIT_OBSERVATION": str(observation), "TEST_STEP_OBSERVATIONS": str(self.fixture.root / "step-observations")})
        return observation

    def hold_after_first_step(self) -> None:
        cargo = self.fixture.bin_directory / "cargo"
        source = CARGO_STUB.replace(
            'if arguments[:1] == ["metadata"]:',
            '''if arguments[:1] == ["check"]:
    root = Path(os.environ["PACKAGE_ROOT"])
    holders = Path(os.environ["BUILD_HOLD_DIR"])
    holders.mkdir(exist_ok=True)
    from datetime import datetime
    now = datetime.now().astimezone().isoformat()
    (holders / "hana").write_text(json.dumps({"holder": "hana", "since": now, "for": "between steps", "release_eta": "unknown"}))
    release = Path(os.environ["BUILD_HOLD_RELEASE_DIR"])
    cycle_id = "c" * 32
    (release / cycle_id).mkdir(parents=True, exist_ok=True)
    (release / "current").write_text(cycle_id)
    path = release / cycle_id / "cycle.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"id": cycle_id, "opened_at": now, "release_started_at": "", "holders": {"hana": {"since": now, "released_at": ""}}, "recipients": {}, "entries": []}))
    os.replace(temporary, path)
if arguments[:1] == ["metadata"]:''',
        )
        self.fixture.write_executable(cargo, source)
