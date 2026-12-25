"""Shared fixtures for copy order tests."""
from __future__ import annotations

from collections.abc import MutableMapping
from contextlib import ExitStack, suppress
from contextvars import Context
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from typing import ClassVar, NotRequired, TextIO, TypedDict, cast, override
from unittest import mock
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings

from scripts.build_queue import (
    admission_protocol as wire, admission_records, admission_service, first_step, placement,
)
from scripts.build_queue.admission_test_support import AdmissionFixture
from scripts.buildlog import treekey
from scripts.copies import copies
from scripts.copies.copies_test_support import CALLER_RUN_VARIABLES, copies_environment, copy_folders
from scripts.direct.verify_mac_offload_test_support import VerifyMacOffloadFixture, reap
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.lib import build_copies, build_folders, conf, copy_record, nix_env
from scripts.lib.bytecode_test_support import child_bytecode_environment
from scripts.lib.fork_test_support import ForkChild, ForkChildren, STARTUP_WARNING_FILTERS
from scripts.lib.helper_tree_test_support import link_verify_bytecode
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import ADMISSION_CONFIG_FIXTURE
from scripts.mac_test import offload
from scripts.production import staff
from scripts.production.cli_fixture import ImmutableGitSeed
from scripts.production.staff_test_support import build_fixture_sessions, fixture_member, isolated_staff_file


CHECKOUT = Path(__file__).resolve().parents[2]


type Launcher = subprocess.Popen[str] | ForkedLauncher


CHILD_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGALRM, signal.SIGUSR1, signal.SIGUSR2)


def run_forked_launcher(argv: list[str], since_age: float, streams: tuple[int, int, int]) -> int:
    """Run the copies launcher in a fork child as a new interpreter runs it with three pipes."""
    for target, descriptor in enumerate(streams):
        _ = os.dup2(descriptor, target)
    keep = {0, 1, 2, sys.stdout.fileno(), sys.stderr.fileno()}
    for name in os.listdir("/dev/fd"):
        if int(name) not in keep:
            with suppress(OSError):
                os.close(int(name))
    # The admission fixture patches os.environ.clear and update in this process; a new interpreter has neither patch.
    for name in ("clear", "update"):
        if name in vars(os.environ):
            delattr(os.environ, name)
    # A new interpreter starts with the default handlers, not the handlers of the test runner.
    for number in CHILD_SIGNALS:
        if signal.getsignal(number) != signal.SIG_IGN:
            _ = signal.signal(number, signal.SIG_DFL)
    if signal.getsignal(signal.SIGINT) != signal.SIG_IGN:
        _ = signal.signal(signal.SIGINT, signal.default_int_handler)
    sys.stdin = open(0, encoding="utf-8", closefd=False)
    sys.stdout = open(1, "w", encoding="utf-8", closefd=False)
    sys.stderr = open(2, "w", buffering=1, encoding="utf-8", closefd=False)
    tempfile.tempdir = None
    warnings.resetwarnings()
    # The filters are a list at run time; the type stubs give a Sequence.
    cast(list[object], warnings.filters).extend(STARTUP_WARNING_FILTERS)
    os.chdir(CHECKOUT)
    sys.argv = ["copies", *argv]
    code = 1
    try:
        # Closing descriptors does not clear the lock records inherited by fork.
        with (mock.patch.object(build_folders, "_locks", dict[int, Path]()),
              mock.patch.object(build_folders, "_lock_owners", dict[int, threading.Thread]())):
            if since_age:
                clock = SimpleNamespace(time=lambda: time.time() - since_age)
                with mock.patch.object(first_step, "time", clock):
                    code = Context().run(copies.main, argv)
            else:
                code = Context().run(copies.main, argv)
    except SystemExit as stop:
        code = stop.code if isinstance(stop.code, int) else 0 if stop.code is None else 1
        if isinstance(stop.code, str):
            print(stop.code, file=sys.stderr)
    finally:
        for thread in threading.enumerate():
            if thread is not threading.current_thread() and not thread.daemon:
                thread.join()
        with suppress(OSError, ValueError):
            _ = sys.stdout.flush()
            _ = sys.stderr.flush()
    return code


class ForkedLauncher:
    """A forked copies launcher with the pipes and Popen calls these tests use."""

    def __init__(self, child: ForkChild, stdin: int, stdout: int, stderr: int) -> None:
        self.child: ForkChild = child
        self.pid: int = child.pid
        self.stdin: TextIO = open(stdin, "w", encoding="utf-8")
        self.stdout: TextIO = open(stdout, encoding="utf-8")
        self.stderr: TextIO = open(stderr, encoding="utf-8")
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self.returncode is None and not self.child.is_alive():
            self.returncode = self.child.result(0).returncode
        return self.returncode

    def kill(self) -> None:
        self.send_signal(signal.SIGKILL)

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def send_signal(self, number: int) -> None:
        if self.poll() is None:
            os.kill(self.pid, number)

    def communicate(self, timeout: float = TEST_HANG_GUARD_SECS) -> tuple[str, str]:
        """Close the input, read both outputs to their end and wait, as Popen.communicate does."""
        if not self.stdin.closed:
            with suppress(BrokenPipeError):
                self.stdin.close()
        read = {stream.fileno(): bytearray() for stream in (self.stdout, self.stderr) if not stream.closed}
        open_streams = set(read)
        deadline = time.monotonic() + timeout
        while open_streams:
            ready = select.select(list(open_streams), [], [], max(0.0, deadline - time.monotonic()))[0]
            if not ready:
                raise subprocess.TimeoutExpired(["copies"], timeout)
            for descriptor in ready:
                block = os.read(descriptor, 65536)
                read[descriptor] += block
                if not block:
                    open_streams.remove(descriptor)
        try:
            self.returncode = self.child.result(max(0.0, deadline - time.monotonic())).returncode
        except TimeoutError:
            raise subprocess.TimeoutExpired(["copies"], timeout) from None
        # Text mode Popen gives universal newlines.
        output, errors = ((read.get(stream.fileno(), bytearray()).decode() if not stream.closed else "")
                          .replace("\r\n", "\n").replace("\r", "\n") for stream in (self.stdout, self.stderr))
        self.stdout.close()
        self.stderr.close()
        return output, errors


GATE_COMMAND = """from pathlib import Path
import json, os, sys, time
sys.path.insert(0, os.environ['COPY_ORDER_CHECKOUT'])
from scripts.build_queue.queue_place import queue_place

for phase in range(2):
    os.environ["BUILDLOG_STEP_PLAN"] = f"{phase + 1}/2"
    with queue_place('gate', Path.cwd()):
        print(json.dumps({'phase': phase, 'cwd': str(Path.cwd()), 'run': os.environ.get('BUILDLOG_RUN', ''), 'at': time.monotonic()}), flush=True)
        if not sys.stdin.buffer.read(1):
            break
"""


# Use the real placement and copy APIs for callers that need no Cargo process.
CAPACITY_CALLER = """from pathlib import Path
import os
from socket import AF_UNIX, SOCK_STREAM, socket
import sys
import time

from scripts.build_queue import admission_client as client
from scripts.lib import build_copies

endpoint, caller, source_key, folder = sys.argv[1:]
source = Path(folder)
os.chdir(source)
assignment = Path(os.environ["TMPDIR"]) / "assignment.json"
status = client.main(["place-step", "--pid", str(os.getpid()), "--episode", f"capacity-{os.getpid()}",
    "--since", str(time.time()), "--repo-root", str(source), "--source-key", source_key,
    "--kind", "test", "--package", "sample", "--needs", "linux-only", "--assignment-file", str(assignment),
    "--", "cargo", "nextest", "run"])
if status:
    raise SystemExit(status)
try:
    with build_copies.take_copy(source, "HEAD", showrunner="builds", unit="copy-order", work="test",
            purpose="competing copy") as copy:
        with socket(AF_UNIX, SOCK_STREAM) as ready:
            ready.connect(endpoint)
            ready.sendall(f"{caller}\\t{copy.path}\\n".encode())
            ready.recv(1)
finally:
    client.finish_step(assignment, 0)
"""


def memory_pressure_wait(reply: wire.Reply) -> bool:
    """Accept only a wait caused by memory pressure, as the queue head or behind it."""
    wait = reply.wait if isinstance(reply, wire.PlacementWait) else reply
    if not isinstance(wait, wire.Wait):
        return False
    reason = wait.reason
    cause = reason.cause if isinstance(reason, admission_records.HeadAdmissionStatus) else reason
    return isinstance(cause, admission_records.MemoryPressure)


class StartedStep(TypedDict):
    phase: int
    cwd: str
    run: str
    at: float
    assignment: NotRequired[str]


class CopyOrderFixture(unittest.TestCase):
    repository_seed: ClassVar[ImmutableGitSeed]
    child_bytecode: ClassVar[dict[str, str]]
    root: Path = Path()
    source: Path = Path()
    copy_root: Path = Path()
    owner: str = ""
    build_sessions: dict[str, str] = {}
    queue: AdmissionFixture = cast(AdmissionFixture, cast(object, None))
    processes: list[Launcher] = []
    children: ForkChildren = ForkChildren()
    requests: list[wire.Request] = []
    request_times: list[tuple[wire.Request, float]] = []
    replies: list[wire.Reply] = []
    waiting: threading.Event = threading.Event()

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        seed = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="copy-order-seed-")))
        cls.child_bytecode = child_bytecode_environment(seed / "bytecode")
        cls.repository_seed = ImmutableGitSeed.create(seed / "git", "main", "Copy Tests", "copies@example.invalid",
            {"Cargo.toml": "[workspace]\n", "tracked.txt": "committed\n", "gate.py": GATE_COMMAND,
             ".gitignore": "target/\n"})

    def configure_bytecode(self, environment: MutableMapping[str, str]) -> None:
        for key in ("PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE"):
            _ = environment.pop(key, None)
        # Children can write: verify.sh runs a new copy of the scripts, and only its first start compiles them.
        if "PYTHONPYCACHEPREFIX" in self.child_bytecode:
            environment["PYTHONPYCACHEPREFIX"] = self.child_bytecode["PYTHONPYCACHEPREFIX"]

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="copy-order-"))).resolve()
        environment = {**copies_environment(self.root, repository="origin"), **build_fixture_sessions("")}
        _ = shutil.copyfile(ADMISSION_CONFIG_FIXTURE, Path(environment["CONF_DIR"]) / "build_admission.conf")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment)))
        self.configure_bytecode(os.environ)
        # Clear the run variables of an outer run, so that each launcher asks for its own admission.
        for key in CALLER_RUN_VARIABLES:
            _ = os.environ.pop(key, None)
        self.queue = self.enterContext(AdmissionFixture(root=Path(environment["CONF_DIR"])))
        server = self.queue.server
        provider_probe = server.host_probe

        def probe(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            return server.read_provider_evidence(key) if key.destination.provider == "local" else provider_probe(key)

        server.host_probe = probe
        self.queue.clock.epoch = time.time()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {**environment,
            "PYTHONPATH": str(CHECKOUT), "COPY_ORDER_CHECKOUT": str(CHECKOUT),
            "HERDR_BIN": MISSING_HERDR_BIN, "BUILDLOG_RUN": ""})))
        for key in ("CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR"):
            _ = os.environ.pop(key, None)
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        parent = fixture_member("showrunner", name="builds")
        member = fixture_member("unit", name="copy-order", parent=parent.id, runtime_id=staff.caller_identity())
        self.owner = str(member.id)
        self.build_sessions = build_fixture_sessions(member.current_session)
        os.environ.update(self.build_sessions)
        self.source = self.root / "repository" / "checkout"
        self.repository_seed.copy_to(self.source, self.source.parent / "origin.git")
        self.copy_root = self.root / "build"
        self.processes = []
        self.requests = []
        self.request_times = []
        self.replies = []
        self.waiting = threading.Event()
        handle_request = self.queue.server.handle_request

        def observe_request(request: wire.Request, connection: admission_service.Connection | admission_service.NoConnection
                            = admission_service.NO_CONNECTION) -> list[wire.Reply]:
            self.requests.append(request)
            self.request_times.append((request, time.monotonic()))
            return handle_request(request, connection)

        def observe_reply(reply: wire.Reply) -> wire.Reply:
            self.replies.append(reply)
            if isinstance(reply, (wire.Wait, wire.PlacementWait)):
                self.waiting.set()
            if isinstance(reply, (wire.Wait, wire.PlacementWait, wire.LocalPlacementGranted)):
                # Wake a file waiter that also ends when its process exits.
                _ = (self.root / "queue-wait").write_text("")
            return reply

        _ = self.enterContext(mock.patch.object(self.queue.server, "handle_request", new=observe_request))
        _ = self.enterContext(mock.patch.object(self.queue.server, "reply_filter", new=observe_reply))
        _ = self.enterContext(self.queue.serving())
        self.children = self.enterContext(ForkChildren())
        self.addCleanup(self.stop_processes)

    def stop_processes(self) -> None:
        for process in self.processes:
            if process.poll() is None:
                process.kill()
            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    def start(self, command: tuple[str, ...], *options: str, since_age: float = 0,
              separate_command: bool = True, real: bool = False, exec_gap: str = "") -> Launcher:
        """Fork the copies launcher from this process; it needs no new Python with its imports.

        real=True starts the real command line `python3 -m scripts.copies.copies` with its three pipes.
        """
        separator = ["--"] if separate_command else []
        argv = ["run", "--repo", str(self.source), "--commit", "HEAD", *options, *separator, *command]
        if real:
            assert not since_age, "the real launcher has no clock patch"
            entry = ["-c", exec_gap] if exec_gap else ["-m", "scripts.copies.copies"]
            launched = subprocess.Popen([sys.executable, *entry, *argv], cwd=CHECKOUT,
                env=dict(os.environ), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.processes.append(launched)
            return launched
        (stdin_read, stdin_write), (stdout_read, stdout_write), (stderr_read, stderr_write) = (
            os.pipe(), os.pipe(), os.pipe())
        child_ends = (stdin_read, stdout_write, stderr_write)
        try:
            # The private admission loop waits at its turn, so it holds no lock at the fork, and the
            # warning about a fork with threads names no risk here.
            with self.queue.loop_turn(), warnings.catch_warnings():
                warnings.filterwarnings("ignore", "This process .* is multi-threaded", DeprecationWarning)
                child = self.children.start(lambda: run_forked_launcher(argv, since_age, child_ends),
                                            close_fds=(stdin_write, stdout_read, stderr_read))
        finally:
            for descriptor in child_ends:
                os.close(descriptor)
        process = ForkedLauncher(child, stdin_write, stdout_read, stderr_read)
        self.processes.append(process)
        return process

    def next_step(self, process: Launcher) -> StartedStep:
        assert process.stdout is not None
        self.assertTrue(select.select([process.stdout], [], [], TEST_HANG_GUARD_SECS)[0],
            "the command did not reach its admitted step")
        line = cast(str, process.stdout.readline())
        if not line:
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.fail("the command exited before its admitted step: " + output + errors)
        return cast(StartedStep, json.loads(line))

    def finish_step(self, process: Launcher) -> None:
        assert process.stdin is not None
        _ = process.stdin.write("x")
        process.stdin.flush()

    def finish(self, process: Launcher) -> None:
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)

    def start_shell_cargo(self, runtime: Path, *, shell: bool = True) -> Launcher:
        config = Path(os.environ["CONF_DIR"]) / "build_folders.conf"
        _ = config.write_text(config.read_text().replace("folders.check=report", "folders.check=enforce"))
        self.assertEqual(conf.read("build_folders").text("folders.check"), "enforce")
        front, tools = self.root / "front", self.root / "tools"
        front.mkdir()
        tools.mkdir()
        (front / "cargo").symlink_to(CHECKOUT / "scripts/build_hold/cargo")
        systemd = tools / "systemd-run"
        _ = systemd.write_text("#!/bin/sh\nexit 99\n")
        systemd.chmod(0o700)
        cargo = tools / "cargo"
        _ = cargo.write_text(f"#!{sys.executable}\n" + dedent(r"""
            import json, os, sys
            from pathlib import Path

            assert sys.argv[1:] == ["build", "--manifest-path", str(Path.cwd() / "Cargo.toml")]
            assert Path(sys.argv[-1]).is_file()
            assert os.environ.get("MOLD_JOBS") == "1", os.environ.get("MOLD_JOBS")
            assert os.environ["CARGO_FOLDER_CHECKED"] == "1"
            target = Path(os.environ["CARGO_TARGET_DIR"])
            assert target == Path.cwd() / "target"
            print(json.dumps({"cwd": str(Path.cwd())}), flush=True)
            assert sys.stdin.buffer.read(1) == b"x"
            app = target / "debug/app"
            app.parent.mkdir(parents=True, exist_ok=True)
            app.write_text("#!/bin/sh\necho app-ran\n")
            app.chmod(0o700)
            """).lstrip("\n"))
        cargo.chmod(0o700)
        environment = {
            "PATH": os.pathsep.join((str(front), str(tools), os.environ["PATH"])),
            "BUILD_HOLD_DIR": str(self.root / "holds"),
            "CARGO_WRAPPER_CGROUP_FILE": str(self.root / "unscoped-cgroup"),
            "CARGO_MAKEFLAGS": f"--jobserver-auth=fifo:{self.root}/pool",
            "MOLD_JOBS": "4",
            "BUILDLOG_SCOPE": "0",
            "BUILDLOG_STEP_SCOPE": "",
            "CARGO_FOLDER_CHECKED": "",
            "XDG_RUNTIME_DIR": str(runtime),
        }
        with mock.patch.dict(os.environ, environment):
            if not shell:
                return self.start(("cargo", "build", "--manifest-path", "{tree}/Cargo.toml"))
            return self.start(("bash", "-c", 'cargo build --manifest-path "$PWD/Cargo.toml" && ./target/debug/app'),
                              "--publish", "target/debug/app")

    def assert_shell_cargo_finishes(self, process: Launcher, checkout: Path) -> None:
        self.finish_step(process)
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertIn("app-ran", output.splitlines())
        publication, = [line.removeprefix("published: ").rsplit(" ", 1)[0]
                        for line in output.splitlines() if line.startswith("published: ")]
        self.assertEqual(Path(publication).read_bytes(), (checkout / "target/debug/app").read_bytes())
        self.assertEqual(build_folders.build_folder_state(checkout), "free")
        self.assertTrue(self.queue.callers_released())
        self.assertFalse((self.source / "target/debug/app").exists())

    def busy_copy_race(self, since_age: float) -> None:
        self.queue.allow_next_start()
        request_offset = len(self.requests)
        granted, deliver = threading.Event(), threading.Event()
        observe_reply = self.queue.server.reply_filter

        def pause_grant(reply: wire.Reply) -> wire.Reply:
            if isinstance(reply, wire.Admitted) and not granted.is_set():
                granted.set()
                if not deliver.wait(TEST_HANG_GUARD_SECS):
                    raise AssertionError("the test did not release the admission reply")
            return observe_reply(reply)

        # A failure before the release must not leave the admission loop in pause_grant: the next
        # subtest waits for a loop turn, and a held loop hangs it to the hang guard.
        with ExitStack() as release, mock.patch.object(self.queue.server, "reply_filter", side_effect=pause_grant):
            _ = release.callback(deliver.set)
            started_at = time.time()
            process = self.start((sys.executable, str(self.source / "gate.py"), "--tests-only"), since_age=since_age)
            self.assertTrue(granted.wait(TEST_HANG_GUARD_SECS))
            with build_copies.take_copy(self.source, "HEAD", showrunner="builds", unit="copy-order",
                    work="race", purpose="competing run") as peer:
                self.assertEqual(peer.path, self.copy_root / "origin/copy-order/1")
                deliver.set()
                started = self.next_step(process)
                copy = Path(started["cwd"])
                self.assertEqual(copy, self.copy_root / "origin/copy-order/2")
                self.assertEqual(build_folders.build_folder_state(peer.path), "held")
                self.assertEqual(build_folders.build_folder_state(copy), "held")
                self.finish(process)

            requests = self.requests[request_offset:]
            memory = [request for request in requests if isinstance(request, wire.AdmitRequest)]
            self.assertGreaterEqual(len(memory), 2)
            first = memory[0]
            self.assertEqual(first.owner.pid, process.pid)
            self.assertEqual({request.run for request in memory}, {first.run})
            preparation = [request for request in memory if request.episode == first.episode]
            self.assertEqual({request.since for request in preparation}, {first.since})
            if since_age:
                self.assertLess(first.since, started_at - since_age / 2)

    def private_verify_source(self) -> VerifyMacOffloadFixture:
        from scripts.direct.verify_doc_test_support import install_verify_answers

        tools = self.verify_source()
        install_verify_answers(tools.home)
        return tools

    def verify_source(self) -> VerifyMacOffloadFixture:
        tools = VerifyMacOffloadFixture()
        tools.root = self.root / "verify"
        tools.root.mkdir()
        tools.build_fixture()
        _ = shutil.copyfile(ADMISSION_CONFIG_FIXTURE, tools.root / "build_admission.conf")
        _ = shutil.copyfile(ADMISSION_CONFIG_FIXTURE, tools.home / ".claude/config/build_admission.conf")
        tools.environment.update(self.build_sessions)
        self.configure_bytecode(tools.environment)
        if "PYTHONPYCACHEPREFIX" not in self.child_bytecode:
            link_verify_bytecode(tools.home)
        real_git = shutil.which("git")
        assert real_git is not None
        shutil.rmtree(tools.root / ".git")
        (tools.bin_directory / "git").unlink()
        (tools.bin_directory / "git").symlink_to(real_git)
        _ = (tools.root / ".gitignore").write_text("/*\n!/Cargo.toml\n!/src/\n")
        _ = (tools.root / "src/main.rs").write_text("fn main() {}\n")
        origin = self.root / "remotes" / "verify.git"
        for arguments in (("init", "-q", "--bare", str(origin)), ("init", "-q", "-b", "main"),
                ("remote", "add", "origin", str(origin)), ("add", "Cargo.toml", "src"),
                ("-c", "user.name=Test", "-c", "user.email=copies@example.invalid", "commit", "-qm", "fixture")):
            _ = subprocess.run([real_git, *arguments], cwd=tools.root, env=tools.environment,
                capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        tools.environment["TEST_METADATA"] = json.dumps({"workspace_root": str(tools.root),
            "workspace_members": ["sample-id"], "target_directory": str(tools.root / "target"), "packages": [{
                "name": "sample", "id": "sample-id", "manifest_path": str(tools.root / "Cargo.toml"),
                "features": {"default": []}, "dependencies": [], "targets": [
                    {"name": "sample", "kind": ["lib"], "test": True, "src_path": str(tools.root / "src/lib.rs")},
                    {"name": "sample-cli", "kind": ["bin"], "test": False, "src_path": str(tools.root / "src/main.rs")},
                ]}]})
        _ = (tools.root / "lint-config.sh").write_text(
            "lint_config_enabled() { return 0; }\nlint_config_skip_notice() { :; }\n")
        cargo = tools.bin_directory / "cargo"
        _ = cargo.write_text(cargo.read_text().replace('print(os.environ["TEST_METADATA"])',
            'metadata = json.loads(os.environ["TEST_METADATA"])\n'
            + '    metadata["workspace_root"] = str(Path.cwd())\n'
            + '    if \'name = "sample"\' not in Path("Cargo.toml").read_text():\n'
            + '        metadata["workspace_members"] = []; metadata["packages"] = []\n'
            + '    print(json.dumps(metadata))'))
        return tools

    def verify_run_environment(self, tools: VerifyMacOffloadFixture) -> dict[str, str]:
        environment = {**tools.environment, **{key: os.environ[key] for key in (
            "CONF_DIR", "SESSION_TEMP_ROOT", "SESSION_FORMER_ROOT",
            "SCRATCH_ROOT", "SCRATCH_COPIES_ROOT", "SCRATCH_HOLDS", "STAFF_FILE")},
            "ADMISSION_SOCKET": str(self.queue.socket_path), "UNIT_RUN_DIR": "", "UNIT_SESSION_DIR": "",
            "LINT_SKIP_SWEEP": "1", "BUILD_TARGETS_POLL_S": "5",
            "BUILDLOG_ITEM": "L2467", "BUILDLOG_ITEM_SOURCE": "STANDING"}
        _ = shutil.copy2(tools.root / "build_targets.conf", Path(environment["CONF_DIR"]) / "build_targets.conf")
        _ = shutil.copy2(tools.root / "mac settings.conf", Path(environment["CONF_DIR"]) / "mac settings.conf")
        def provider(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            if key.destination.provider == "local":
                return placement.FreshHostEvidence(key, self.queue.clock.now(), "", placement.AllowedHost())
            return placement.HostEvidenceUnavailable(key, self.queue.clock.now(), "The fixture has no remote provider.")
        _ = self.enterContext(mock.patch.object(self.queue.server, "host_probe", new=provider))
        self.source = tools.root
        return environment

    def pause_cargo_check(self, tools: VerifyMacOffloadFixture) -> tuple[Path, Path]:
        started, release = self.root / "check-pid", self.root / "check-release"
        marker = f"COPY_ORDER_CHECK={started}"
        self.addCleanup(reap, marker)
        cargo = tools.bin_directory / "cargo"
        pause = dedent(f'''
            if arguments[:1] == ["check"]:
                sys.path.insert(0, {str(CHECKOUT)!r})
                from scripts.direct.wait_for_test_state import wait_for_file
                Path({str(started)!r}).write_text(str(os.getpid()))
                wait_for_file(Path({str(release)!r}))
            ''')
        heading = 'if arguments[:1] == ["metadata"]:'
        _ = cargo.write_text(cargo.read_text().replace(heading, pause + heading))
        return started, release

    def assert_ssh_source(self, source: Path, caller: Path, revision: str, scenario: str) -> None:
        with copies.requested_source(source, copies.WorktreeSource("HEAD", str(source)),
                                     copies.MergeRevision(revision)) as snapshot:
            self.assertEqual((snapshot / "src/lib.rs").read_text(), "pub fn changed() {}\n")
            self.assertEqual((snapshot / "src/merged.rs").read_text(), "pub fn merged() {}\n")
            self.assertFalse((source / "src/merged.rs").exists())
            if scenario != "clean-linux":
                _ = (snapshot / "src/main.rs").write_text("fn main() { let _ = 1; }\n")
            tree = copies.staged_tree(snapshot, include_worktree=True)
            trust = copies.SshSourceTrust(offload.trusted_linux_source, nix_env.trusted_root, nix_env.registered_worktree)
            trusted = scenario in ("clean-linux", "trusted-linux", "trusted-envrc")
            self.assertEqual(offload.trusted_linux_source(caller), trusted or scenario == "mismatched-linux")
            with copies.remote_step_source(snapshot, tree, caller, trust) as checkout:
                self.assertEqual(checkout.parent, copy_record.root().resolve())
                record = copy_record.read_record(checkout / copy_record.RECORD)
                self.assertIsInstance(record, copy_record.Registered)
                assert isinstance(record, copy_record.Registered)
                self.assertEqual("generated_source" in record.fields, trusted)
                self.assertEqual(offload.trusted_linux_source(checkout), trusted)
                if scenario in ("trusted-envrc", "untrusted-envrc"):
                    self.assertIsNotNone(copy_record.record_path(checkout))
                    self.assertEqual(record.fields.get("source_commit"), copies.commit_at(source, "HEAD") if trusted else None)
                self.assertEqual((checkout / "src/lib.rs").read_text(), "pub fn changed() {}\n")
                self.assertEqual((checkout / "src/merged.rs").read_text(), "pub fn merged() {}\n")
                self.assertEqual(treekey.tree_key(str(checkout)), treekey.committed_tree_key(tree.encode("ascii")))
            self.assertEqual(copy_folders(self.copy_root), [])
