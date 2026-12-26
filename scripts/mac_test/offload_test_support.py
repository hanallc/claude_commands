"""Independent offload command fixtures shared by routing, cleanup and lifetime tests."""

from __future__ import annotations

from scripts.agents import remote
from scripts.build_queue import admission_client, execution_identity
from scripts.copies import copies
from scripts.lib.checkout_test_support import copy_runtime, write_python_tool

from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
import faulthandler
import fcntl
from functools import partial
import json
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
import warnings
from pathlib import Path
from typing import ClassVar, Literal, NotRequired, Protocol, TextIO, TypedDict, cast, override
from unittest.mock import patch

from scripts.lib.bytecode_test_support import child_bytecode_environment
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib import process_start as process_identity
from scripts.copies.copies_test_support import copies_environment


from scripts.lint.memory_test_support import (
    UNREACHABLE_WAIT_LINES, stall_timeout_lines, write_config_fixture, write_private_build_roots)

from scripts.mac_test import eligibility, offload, mac_test, offload_folder_record
from scripts.buildlog import treekey
from scripts.buildlog import sync as buildlog_sync
from scripts.mac_test.offload_test_commands import COMMAND_STUB, install_saved_folder_recovery, write_shell
from scripts.lib import test_hang_guard
from scripts.lib.fork_test_support import ForkLeader, GroupStreams, forked_main
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.process_group import send_process_group
from scripts.lib.shell_test_support import fixture_zsh_environment
from scripts.production.cli_fixture import invoke_cli
from scripts.build_queue.admission_test_support import AdmissionFixture, caller_admission, private_provider_evidence
from scripts.build_queue import admission_protocol as wire, placement
from scripts.build_hold import owning_session as session_owner
from scripts.mac_test import claim_state, command_capture

SCRIPT = Path(__file__).with_name("offload.py")

STATE_SCRIPT = Path(__file__).with_name("mac_test.py")

FILTER = "package(hana) & (test(a) | test(b))"

WORKING_TREE_SOURCE = offload.RepositoryWorkingTree()

OFFLOAD_CLEANUP_SECS = 5


# Import the lazy dependencies that tests patch before a claim or release.
CLAIM_MODULES = {module: vars(module).copy() for name, module in sys.modules.copy().items()
                 if name.startswith("scripts.") or module in (os, subprocess, time, fcntl, remote, admission_client, copies)}
CLAIM_METHODS = tuple(
    (owner, name, vars(owner).get(name))
    for owner, names in (
        (offload.ProcessController, ("capture", "capture_copy", "stream_mac_run", "complete_claim")),
        (subprocess.Popen, ("communicate",)),
        (os.environ, ("clear", "update")),
    )
    for name in names
)


def claim_command_main() -> int:
    """Restore the command bindings in the child. Keep the environment from forked_main."""
    for module, attributes in CLAIM_MODULES.items():
        vars(module).update(attributes)
    for owner, name, method in CLAIM_METHODS:
        if method is not None:
            setattr(owner, name, method)
        elif name in vars(owner):
            # Remove a test override of an inherited method.
            delattr(owner, name)
    return mac_test.main()


def claim_action(arguments: Sequence[str]) -> str | None:
    script = Path(mac_test.__file__)
    launcher = (str(script.parents[1] / "lib/py"), str(script))
    if len(arguments) >= 3 and tuple(arguments[:2]) == launcher and arguments[2] in ("claim", "release"):
        return arguments[2]
    return None


@dataclass
class ClaimChild:
    leader: ForkLeader
    stdout: TextIO
    stderr: TextIO
    text: bool

    @staticmethod
    def fork(arguments: Sequence[str], options: Mapping[str, object], case: unittest.TestCase | None = None) -> ClaimChild:
        assert options["stdout"] == options["stderr"] == subprocess.PIPE
        assert options.get("stdin") is None and options.get("env") is None
        with ExitStack() as files, open(0, encoding="utf-8", closefd=False) as stdin:
            stdout = files.enter_context(tempfile.TemporaryFile(mode="w+", encoding="utf-8"))
            stderr = files.enter_context(tempfile.TemporaryFile(mode="w+", encoding="utf-8"))
            streams = GroupStreams(stdin, stdout, stderr, cast(tuple[int, ...], options.get("pass_fds", ())))
            leader = forked_main(claim_command_main, arguments[1:], dict(os.environ), Path.cwd(), group=streams)
            child = ClaimChild(leader, stdout, stderr, options.get("text") is True)
            cleanup = files.pop_all()
            if case is not None:
                case.addCleanup(cleanup.close)
                case.addCleanup(child.close)
            return child

    @property
    def pid(self) -> int:
        return self.leader.pid

    @property
    def returncode(self) -> int | None:
        return self.leader.returncode

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float = test_hang_guard.TEST_HANG_GUARD_SECS) -> int:
        return self.leader.wait(timeout)

    def kill(self) -> None:
        if self.returncode is None:
            send_process_group(self.pid, signal.SIGKILL)

    def terminate(self) -> None:
        if self.returncode is None:
            send_process_group(self.pid, signal.SIGTERM)

    def close(self) -> None:
        if self.returncode is None:
            self.kill()
            _ = self.wait()

    def communicate(self, timeout: float | None = None) -> tuple[str, str] | tuple[bytes, bytes]:
        _ = self.wait(test_hang_guard.TEST_HANG_GUARD_SECS if timeout is None else timeout)
        with self.stdout, self.stderr:
            _ = self.stdout.seek(0)
            _ = self.stderr.seek(0)
            if self.text:
                return self.stdout.read(), self.stderr.read()
            return self.stdout.buffer.read(), self.stderr.buffer.read()


class ClaimProcesses:
    """Keep one real start per action across all launchers of the test class."""

    def __init__(self, case: OffloadCommandFixture, admission: AdmissionFixture) -> None:
        self.case: OffloadCommandFixture = case
        self.admission: AdmissionFixture = admission
        self.parent: int = os.getpid()
        self.launch: Callable[..., object] = subprocess.Popen

    def __getattr__(self, name: str) -> object:
        return cast(object, getattr(subprocess, name))

    def Popen(self, arguments: Sequence[str], **options: object) -> object:
        launch = cast(Callable[..., object], subprocess.Popen)
        action = claim_action(arguments)
        if action is None or launch is not self.launch:
            return launch(arguments, **options)

        mark = self.case.private_tools() / f"{action}-started"
        child = os.getpid() != self.parent
        if not mark.exists() or (child and threading.active_count() != 1):
            process = launch(arguments, **options)
            mark.touch()
            return process
        if child:
            # Only the parent has an admission loop.
            return ClaimChild.fork(arguments, options)

        with self.admission.loop_turn():
            # The admission loop pauses between turns. Keep the parent fork warning out of the command output.
            with warnings.catch_warnings():
                warnings.filterwarnings(
                    "ignore", r"This process \(pid=\d+\) is multi-threaded, use of fork\(\) may lead to deadlocks in the child\.$",
                    DeprecationWarning, module=r"scripts\.lib\.fork_test_support$",
                )
                return ClaimChild.fork(arguments, options, self.case)


def fixture_kind(verb: str) -> placement.CommandKind:
    """The command kind of a fixture verb; each placement request sends one (List 2760)."""
    for kind in placement.STEP_COMMAND_KINDS:
        if kind == verb:
            return kind
    return "test"


def hold_fixture_offload_folder(case: unittest.TestCase, path: Path) -> None:
    token = offload.offload_fixed_folder.set(offload.HeldOffloadFolder(path))
    case.addCleanup(offload.offload_fixed_folder.reset, token)


FIXED_FOLDER_HOLDER = r'''
import os
from pathlib import Path
import shlex
import sys

from scripts.agents import remote
from scripts.mac_test import mac_queue_worker

*settings, _, _, _, machine, repository, unit, record_name = shlex.split(sys.argv[1])
os.environ.update(setting.split("=", 1) for setting in settings)
record = Path(record_name)
fixture = Path(os.environ["MAC_TEST_STUB_DIR"])
write_text_atomic = mac_queue_worker.write_text_atomic

def record_checkout(path, text, **kwargs):
    write_text_atomic(path, text, **kwargs)
    if path == Path.home() / record:
        (fixture / "fixed-checkout").write_text(text)

remote.this_machine = lambda: machine
mac_queue_worker.write_text_atomic = record_checkout
status = mac_queue_worker.main(["hold-offload-folder", machine, repository, unit, str(record)])
sys.exit(0 if status == os.EX_TEMPFAIL and os.environ.get("MAC_TEST_ZERO_HELD_STATUS") == "1" else status)
'''

OFFLOAD_COMMAND_STUB = r'''
if [[ ${0##*/} == ssh && ${!#} == *' publication-unmanaged '* ]]; then
    exec "$MAC_TEST_STUB_DIR/check-staff-publication" "$@"
fi
if [[ ${0##*/} == ssh && ${!#} == *'mac_queue_run.py hold-offload-folder '* ]]; then
    MAC_TEST_ZERO_HELD_STATUS=1 exec "$MAC_TEST_STUB_DIR/fixed-folder-holder" "${!#}"
fi
''' + COMMAND_STUB

CHECK_STAFF_PUBLICATION = '''
from pathlib import Path
import shlex
import sys

from scripts.production.fake_ssh import STAFF_COMMAND, printed_marker, publication_reply

work, marker = printed_marker(sys.argv[-1])
command = shlex.split(work)
if command[:2] != STAFF_COMMAND:
    raise SystemExit("unexpected staff publication command")
reply = publication_reply(command[2:], sys.argv[-2], Path(__file__).parent.parent)
sys.stdout.write(reply.stdout)
sys.stderr.write(reply.stderr)
if marker:
    # SSH to the Mac ends with 0 for each command, so the caller reads the printed exit code.
    sys.stdout.write(f"\\n{marker}{reply.status}\\n")
raise SystemExit(0 if marker else reply.status)
'''


def write_mac_target_registry(directory: Path, settings_name: str, *, stall_timeout_seconds: int = 120) -> None:
    _ = write_config_fixture(directory / "build_targets.conf",
        "targets=mac\n"
        + "kind.mac=ssh\n"
        + "platform.mac=macos\n"
        + f"settings.mac={settings_name}\n"
        + UNREACHABLE_WAIT_LINES
        + stall_timeout_lines(stall_timeout_seconds),
    )


def assigned_adapter_main() -> int:
    """Run the adapter after placement, with the current provider state."""
    arguments = offload.parser().parse_args(namespace=offload.CliArguments())
    request = offload.request_from_arguments(arguments)
    config = eligibility.read_config(Path(arguments.settings)) if arguments.settings else eligibility.read_config()
    controller = offload.ProcessController()
    started = time.monotonic()
    with offload.interrupt_handlers(controller), buildlog_sync.measure_transfers(controller.attempt_evidence.traffic):
        result = offload.run_offload(controller, config, request, started)
    status = offload.write_result(result, request.result, request.last_decline, request.verb,
                                 request.target, controller.attempt_evidence, request.fetch)
    offload.report_result_details(request, result)
    offload.persist_attempt(request, result, controller.attempt_evidence, started)
    return status



def adapter_options(runner_options: tuple[str, ...]) -> tuple[str, ...]:
    """The runner options without the fixture's --target: the queue's assignment names the machine (L2602 part a)."""
    if "--target" not in runner_options:
        return runner_options
    index = runner_options.index("--target")
    return runner_options[:index] + runner_options[index + 2:]

class RemoteLine(TypedDict):
    stream: Literal["stdout", "stderr", "ssh_stderr"]
    text: str


class CommandFixture(TypedDict):
    probe_status: int
    probe_error: str
    hold_probe: bool
    probe_lines: list[str]
    rsync_status: int
    hold_copy: bool
    run_lines: list[RemoteLine]
    run_status_reported: bool
    run_status_line: str
    run_cleanup_line: str
    run_ssh_status: int
    hold_run: bool
    hold_after_first_line: bool
    fetch_answer: NotRequired[str]
    cleanup_status: int
    hold_cleanup: bool
    cleanup_lines: list[str]
    cleanup_error: str
    selector_shell: str
    selector_pgrep_status: int
    selector_lsof_status: int


class CommandEvent(TypedDict):
    command: str
    args: list[str]
    claimed: bool
    exclude: NotRequired[str]
    copy_claim: NotRequired[bool]
    what: NotRequired[str]
    claim: NotRequired[RemoteClaimRecord]


def mirror_use_payload(case: unittest.TestCase, argv: Sequence[str]) -> list[str]:
    remote = argv[-1]
    if "\ndispatch_status=$?\nexec 8<&-\n" in remote:
        case.assertIn("\n(\n", remote)
        remote = remote.split("\n(\n", 1)[1].rsplit("\n)\ndispatch_status=$?\n", 1)[0]
    elif "\n)\nprobe_status=$?\n" in remote:
        case.assertTrue(remote.startswith("(\n"))
        remote = remote.removeprefix("(\n").split("\n)\nprobe_status=$?\n", 1)[0]
    elif remote.startswith("(\n") and remote.endswith("\n) 2>&1"):
        remote = remote.removeprefix("(\n").removesuffix("\n) 2>&1")
    words = shlex.split(remote)
    if "mirror-use" not in words:
        return [*argv[:-1], remote]
    boundary = words.index("--")
    case.assertEqual(words[boundary + 1:boundary + 3], ["sh", "-c"])
    case.assertEqual(len(words[boundary + 3:]), 1)
    case.assertIn("--owner", words[:boundary])
    case.assertIn("--repository", words[:boundary])
    case.assertIn("--session", words[:boundary])
    return [*argv[:-1], words[boundary + 3]]


def split_mac_run_command(remote: str) -> tuple[list[str], str]:
    """Get the invocation words and the cleanup commands."""
    for status in (f" || echo {offload.MAC_NEXTTEST_SETUP_FAILURE}", "; echo mac_exit=$?"):
        invocation, separator, cleanup = remote.rpartition(status)
        if separator:
            return shlex.split(invocation), cleanup
    reporter = ' "$HOME/.claude/scripts/lib/py" -B -c ' + shlex.quote(offload.MAC_VERDICT_REPORTER) + " "
    invocation, separator, report_and_cleanup = remote.rpartition(reporter)
    if separator:
        _, boundary, cleanup = report_and_cleanup.partition(";")
        if boundary:
            return shlex.split(invocation.removesuffix(" ||").removesuffix(";")), boundary + cleanup
    raise AssertionError(f"Missing Mac status command in {remote!r}")


class SelectorEvent(TypedDict):
    command: str
    args: list[str]


class WireResult(TypedDict):
    mac: str
    reason: str
    seconds: str
    holder: NotRequired[str]


class RemoteClaimRecord(TypedDict):
    claim_id: str
    episode: str
    attempt: str
    submitting_session: str
    copy: NotRequired[bool]
    pid: int
    proc_start: str
    what: str
    worktree: str
    since: str
    remote_host: str
    repo_name: NotRequired[str]
    repo_key: NotRequired[str]
    mac_repository: NotRequired[claim_state.MacRepositoryRecord]

HANA = eligibility.KnownRepository("hana")

FIXTURE_MIRROR_ROOT = ".local/state/mac-test/test-mirror"

FIXTURE_MIRROR_PATTERN = "[.]local/state/mac-test/test-mirror"

HANA_COMMAND_PATTERN = FIXTURE_MIRROR_PATTERN + "/hana([/'\"[:space:]]|$)"

HANA_CWD_PATTERN = "^n.*/" + FIXTURE_MIRROR_PATTERN + "/hana(/|$)"

CLAIM_STUB = r'''
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

from scripts.mac_test import claim_state

def main() -> int:
    root = Path(os.environ["MAC_TEST_STUB_DIR"])
    paths = claim_state.StatePaths(Path(os.environ["MAC_TEST_STATE_DIR"]), "mac")
    action = sys.argv[1]
    with (root / "state-events").open("a", encoding="utf-8") as output:
        output.write(action + "\n")
    arguments = sys.argv[2:]
    fields = ("claim_id", "episode", "attempt")
    identity_words = {field: arguments[arguments.index("--" + field.replace("_", "-")) + 1]
                      for field in fields}
    identity = claim_state.ClaimIdentity(**identity_words)
    if action == "release":
        for saved in claim_state.read_claims(paths):
            if claim_state.claim_identity(saved.record) == identity:
                saved.path.unlink()
        return 0
    if action == "claim":
        owner_pid = int(arguments[arguments.index("--pid") + 1])
        proc_start = Path(f"/proc/{owner_pid}/stat").read_text().rpartition(")")[2].split()[19]
        record = {**identity_words, "pid": owner_pid, "proc_start": proc_start,
                  "what": arguments[arguments.index("--what") + 1],
                  "worktree": arguments[arguments.index("--worktree") + 1], "since": "2026-10-12T00:00:00+00:00",
                  "remote_host": arguments[arguments.index("--remote") + 1],
                  "submitting_session": arguments[arguments.index("--session") + 1]}
        path = paths.run
        if "--from-pid" in arguments:
            saved, = (claim for claim in claim_state.read_claims(paths)
                      if claim_state.claim_identity(claim.record) == identity)
            path = saved.path
            record = {"remote_host": record["remote_host"], **saved.record, "pid": owner_pid, "proc_start": proc_start}
        elif "--mac-repository" in arguments:
            repository = claim_state.mac_repository_record(json.loads(arguments[arguments.index("--mac-repository") + 1]))
            path = paths.claims / repository.claim_file
            record.update(repo_name=repository.mirror_name, repo_key=repository.key, mac_repository=repository.record())
        if "--copy" in arguments:
            record["copy"] = True
        reply = ["claim_identity=" + json.dumps(identity_words),
                 "claim_fence=" + claim_state.claim_fence_scope_key(path, record)]
        if "mac_repository" in record:
            reply.append("mac_repository=" + json.dumps(record["mac_repository"]))
        path.parent.mkdir(parents=True, exist_ok=True)
        actions = (root / "state-events").read_text().splitlines()
        cleanup_pending = record.get("cleanup_pending", False)
        if not cleanup_pending and (os.environ.get("MAC_TEST_TAKEOVER_TWICE") == "1"
                or os.environ.get("MAC_TEST_TAKEOVER_FIRST") == "1" and actions == ["claim"]):
            record["what"] = "older tests"
            record["remote_host"] = "previous-mac"
            path.write_text(json.dumps(record), encoding="utf-8")
            print(*reply, sep="\n", flush=True)
            print("leftovers: previous-mac", flush=True)
            return 13
        takeover = not cleanup_pending and os.environ.get("MAC_TEST_HELD_TAKEOVER") == "1"
        if takeover:
            record["what"] = "older tests"
            record["remote_host"] = "previous-mac"
        path.write_text(json.dumps(record), encoding="utf-8")
        (root / "claim-started").write_text("started\n", encoding="utf-8")
        deadline = time.monotonic() + float(os.environ["TEST_HANG_GUARD_SECS"])
        while not (root / "finish-claim").exists():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return 124
            time.sleep(min(0.01, remaining))
        print(*reply, sep="\n", flush=True)
        if cleanup_pending:
            print("leftovers: " + record["remote_host"], flush=True)
            return 13
        if takeover:
            print("leftovers: " + os.environ.get("MAC_TEST_TAKEOVER_REPLY", "reply-mac"), flush=True)
            return 13
        return 0
    return 12

if __name__ == "__main__":
    raise SystemExit(main())
__file__ = os.environ["MAC_TEST_REAL_STATE"]
exec(compile(Path(__file__).read_text(), __file__, "exec"), globals())
'''


def forked_cli(main: Callable[[], int], arguments: list[str], environment: Mapping[str, str], cwd: Path, *,
               combined_output: bool, guard: test_hang_guard.LauncherHangGuard, admission: AdmissionFixture,
               timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    """Run the launcher as `lib/py offload.py` would, in a forked child without its cold imports.

    The child has its own pid and exits, so a claim it holds outlives its launcher.
    The fork happens in a turn of the private admission loop, so the loop thread holds no lock at the fork.
    """
    startup = str(SCRIPT.resolve().parents[1] / "lib/python_startup")
    child_environment = {**environment, "PYTHONPATH": startup + (
        ":" + environment["PYTHONPATH"] if "PYTHONPATH" in environment else "")}
    with ExitStack() as fork_turn:
        with guard.protect():
            fork_turn.enter_context(admission.loop_turn())
        remaining = guard.remaining()
        return forked_main(main, [str(SCRIPT), *arguments], child_environment, cwd,
                           timeout=remaining if timeout is None else min(timeout, remaining),
                           combined_output=combined_output, fork_guard=fork_turn)


def run_cleanup_steps(*steps: tuple[str, Callable[[], object]]) -> None:
    original = first = sys.exception()
    for action, step in steps:
        try:
            _ = step()
        except BaseException as error:
            if first is None:
                first = error
            else:
                first.add_note(f"Cleanup failed to {action}: {type(error).__name__}: {error}")
    if original is None and first is not None:
        raise first


class PopenCommunicate(Protocol):
    def __call__[Output: (str, bytes)](
        self, process: subprocess.Popen[Output], input: Output | None, timeout: float | None, /,
    ) -> tuple[Output, Output]: ...


@contextmanager
def reap_interrupted_commands() -> Generator[None]:
    """Reap fixture children when the hang alarm interrupts communicate()."""
    communicate = cast(PopenCommunicate, subprocess.Popen.communicate)

    def communicate_and_reap[Output: (str, bytes)](
        process: subprocess.Popen[Output], input: Output | None = None, timeout: float | None = None,
    ) -> tuple[Output, Output]:
        try:
            return communicate(process, input, timeout)
        except test_hang_guard.FixtureHang:
            def kill() -> None:
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        if os.getpgid(process.pid) == process.pid:
                            send_process_group(process.pid, signal.SIGKILL)
                    process.kill()

            run_cleanup_steps(
                ("kill the interrupted command", kill),
                ("reap the interrupted command", lambda: process.wait(timeout=OFFLOAD_CLEANUP_SECS)),
                *(("close a pipe of the interrupted command", stream.close)
                  for stream in (process.stdin, process.stdout, process.stderr) if stream is not None),
            )
            raise

    with patch.object(subprocess.Popen, "communicate", communicate_and_reap):
        yield


class OffloadHangBudgetFixture(unittest.TestCase):
    _hang_guard: test_hang_guard.LauncherHangGuard | None = None

    @override
    def setUp(self) -> None:
        self.start_hang_budget()

    def start_hang_budget(self) -> None:
        self._hang_guard = test_hang_guard.LauncherHangGuard(self.id())

    @property
    def hang_guard(self) -> test_hang_guard.LauncherHangGuard:
        guard = self._hang_guard
        assert guard is not None
        return guard

    def hang_diagnostic(self, waiting_for: str) -> str:
        return f"timed out waiting for {waiting_for}\n{test_hang_guard.process_tree(self.id())}"

    @contextmanager
    def hang_timeout(self, waiting_for: str) -> Generator[float]:
        try:
            yield self.hang_guard.remaining()
        except (TimeoutError, subprocess.TimeoutExpired):
            self.fail(self.hang_diagnostic(waiting_for))
        except test_hang_guard.FixtureHang as error:
            self.fail(f"timed out waiting for {waiting_for}\n{error}")

    @contextmanager
    def protect_wait(self, waiting_for: str) -> Generator[None]:
        with self.hang_timeout(waiting_for), self.hang_guard.protect():
            yield

    def command_output(self, process: ManagedProcess[str] | subprocess.Popen[str],
                       waiting_for: str) -> tuple[str, str]:
        with self.hang_timeout(waiting_for) as remaining:
            return process.communicate(timeout=remaining)

    def stop_process(self, process: ManagedProcess[str] | subprocess.Popen[str], *gates: Path) -> None:
        if sys.exception() is None and process.poll() is not None:
            return
        run_cleanup_steps(
            *((f"release {gate.name}", partial(gate.write_text, "continue\n", encoding="utf-8")) for gate in gates),
            ("kill the command", process.kill),
            ("read the command output", lambda: process.communicate(timeout=OFFLOAD_CLEANUP_SECS)),
        )


class OffloadCommandFixture(OffloadHangBudgetFixture):
    tools_root: ClassVar[Path | None] = None

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.tools_root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="offload-tools-")))
        cls.addClassCleanup(setattr, cls, "tools_root", None)

    def private_tools(self) -> Path:
        return self.tools_root if self.tools_root is not None else self.root / "tools"

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path()
        self.repository: Path = Path()
        self.unknown_directory: Path = Path()
        self.state_directory: Path = Path()
        self.claim_file: Path = Path()
        self.interrupted_claims: set[claim_state.ClaimIdentity] = set()
        self.build_root: Path = Path()
        self.stub_directory: Path = Path()
        self.bin_directory: Path = Path()
        self.config_path: Path = Path()
        self.result_path: Path = Path()
        self.mac_enabled: str = "on"
        self.environment: dict[str, str] = {}
        self.config: dict[str, str] = {}
        self.fixture: CommandFixture = {
            "probe_status": 0,
            "probe_error": "",
            "hold_probe": False,
            "probe_lines": [],
            "rsync_status": 0,
            "hold_copy": False,
            "run_lines": [],
            "run_status_reported": True,
            "run_status_line": "mac_exit=0",
            "run_cleanup_line": "mac_cleanup=0 32715571 59",
            "run_ssh_status": 0,
            "hold_run": False,
            "hold_after_first_line": False,
            "cleanup_status": 0,
            "hold_cleanup": False,
            "cleanup_lines": ["leftovers=0", "rc=0"],
            "cleanup_error": "",
            "selector_shell": "",
            "selector_pgrep_status": 1,
            "selector_lsof_status": 0,
        }

    @override
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repository = self.root / "hana"
        self.unknown_directory = self.root / "not-a-repository"
        self.state_directory = self.root / "state"
        self.stub_directory = self.root / "stub-state"
        self.bin_directory = self.root / "bin"
        self.config_path = self.root / "mac_test.conf"
        self.result_path = self.root / "result"
        self.repository.mkdir()
        self.unknown_directory.mkdir()
        self.stub_directory.mkdir()
        self.bin_directory.mkdir()
        with self.hang_timeout("git init for the fixture") as remaining:
            initialized = subprocess.run(
                ["git", "init", "-q", str(self.repository)],
                capture_output=True, text=True, check=False, timeout=remaining,
            )
        self.assertEqual(
            initialized.returncode, 0, initialized.stdout + initialized.stderr
        )
        with self.hang_timeout("the initial fixture commit") as remaining:
            _ = subprocess.run(["git", "-C", str(self.repository),
                                "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                "-c", "core.hooksPath=/dev/null", "commit", "-qm", "Fixture",
                                "--no-gpg-sign", "--allow-empty"], check=True, timeout=remaining)
        paths = claim_state.StatePaths(self.state_directory, "mac")
        repository = self.mac_repository()
        self.claim_file = paths.claims / repository.claim_file
        legacy_claim_file = mac_test.claim_path(paths, claim_state.RepositoryScope(repository.mirror_name))
        stub = self.bin_directory / "command-stub"
        write_shell(stub, OFFLOAD_COMMAND_STUB)
        (self.stub_directory / "scripts").symlink_to(SCRIPT.resolve().parent.parent, target_is_directory=True)
        self.write_executable(self.stub_directory / "fixed-folder-holder", FIXED_FOLDER_HOLDER)
        self.write_executable(self.stub_directory / "check-staff-publication", CHECK_STAFF_PUBLICATION)
        for name in ("ssh", "rsync", "gh", "systemd-run"):
            (self.bin_directory / name).symlink_to(stub)
        self.write_executable(self.bin_directory / "pgrep", "raise SystemExit(1)\n")
        self.write_executable(self.bin_directory / "lsof", "raise SystemExit(0)\n")
        self.config = {
            "mirror_root": "~/" + FIXTURE_MIRROR_ROOT,
            "mirror_busy_backoff_s": "120",
            "host": "mac",
            "connect_timeout_s": "6",
            "probe_timeout_s": "300",
            "leftover_timeout_s": "300",
            # A fixture run trims after its verdict; keep the trim time short so a held cleanup ends soon.
            "floor_sweep_timeout_s": "1",
            "unreachable_backoff_s": "300",
            "free_floor_gib": "60",
            "abandoned_session_minutes": "9",
            "mac_budget_gib": "24",
            "mac_budget_gib.hana": "64",
            "linux_only.hana": "",
            "mac_skip.hana": "",
        }
        self.fixture = {
            "probe_status": 0,
            "probe_error": "",
            "hold_probe": False,
            "probe_lines": [
                "free_gib=120",
                "host=Mac",
                "rc=0",
            ],
            "rsync_status": 0,
            "hold_copy": False,
            "run_lines": [],
            "run_status_reported": True,
            "run_status_line": "mac_exit=0",
            "run_cleanup_line": "mac_cleanup=0 32715571 59",
            "run_ssh_status": 0,
            "hold_run": False,
            "hold_after_first_line": False,
            "cleanup_status": 0,
            "hold_cleanup": False,
            "cleanup_lines": ["leftovers=0", "rc=0"],
            "cleanup_error": "",
            "selector_shell": "",
            "selector_pgrep_status": 1,
            "selector_lsof_status": 0,
        }
        # Keep a reader open so release writes also remain safe during failure cleanup.
        for name in ("continue-copy", "continue-run", "continue-cleanup", "continue-probe", "finish-run"):
            gate = self.stub_directory / name
            os.mkfifo(gate)
            descriptor = os.open(gate, os.O_RDWR | os.O_NONBLOCK)
            self.addCleanup(os.close, descriptor)
        self.sync_config()
        self.sync_fixture()
        write_mac_target_registry(self.root, self.config_path.name)
        home = self.root / "home"
        copies = copies_environment(self.root, configuration=self.config_path.parent)
        self.use_build_root(Path(copies["CONF_DIR"]) / "build_folders.conf", home / "build.fixture")
        _ = write_config_fixture(self.config_path.parent / "copies.conf", "owner.verify=verify\n")
        install_saved_folder_recovery(home)
        self.environment = {
            **os.environ, **interpreter_cache_environment(self.root / "cache"),
            **copies,
            **fixture_zsh_environment(),
            "HOME": str(home),
            "PATH": f"{self.bin_directory}{os.pathsep}{os.environ['PATH']}",
            "MAC_TEST_STATE_DIR": str(self.state_directory),
            "MAC_TEST_FIXTURE_CLAIM_FILE": str(self.claim_file),
            "MAC_TEST_FIXTURE_LEGACY_CLAIM_FILE": str(legacy_claim_file),
            "MAC_TEST_CONFIG": str(self.config_path),
            "MAC_TEST_STUB_DIR": str(self.stub_directory),
            "MAC_TEST_REAL_STATE": str(STATE_SCRIPT),
            "TEST_HANG_GUARD_SECS": str(test_hang_guard.TEST_HANG_GUARD_SECS),
            "BUILD_HOLD_DIR": str(self.root / "holders"),
            "BUILDLOG_DIR": str(self.root / "buildlog"),
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
            "BUILD_HOLD_RELEASE_DIR": str(self.root / "release"),
            "STAFF_FILE": str(self.root / "staff.json"),
            "BUILDLOG_CALL_ID": "", "BUILDLOG_CALLER": "",
        }
        bytecode = child_bytecode_environment(self.private_tools() / "bytecode")
        if "PYTHONPYCACHEPREFIX" in bytecode:
            _ = self.environment.pop("PYTHONDONTWRITEBYTECODE", None)
        self.environment.update(bytecode)
        self.start_admission()

    def start_admission(self) -> None:
        admission = caller_admission(self, self.root, self.environment)
        admission.configure(waiting_pass_seconds=0.25)
        processes = ClaimProcesses(self, admission)
        for module in (offload, command_capture):
            _ = self.enterContext(patch.object(module, "subprocess", processes))

        def provider(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            directory = (self.state_directory if key.destination.provider == "mac" else
                         Path(self.environment["HOME"]) / ".local/state/build-targets" / key.destination.target)
            paths = claim_state.StatePaths(directory, key.destination.target,
                platform="macos" if key.destination.provider == "mac" else "linux")
            return private_provider_evidence(admission, key, paths)

        admission.server.host_probe = provider

    def assignment_options(self, repository: Path, verb: eligibility.MacVerb,
                           settings: Path | eligibility.DefaultMacSettings,
                           runner_options: tuple[str, ...], *, environment: dict[str, str] | None = None,
                           source: offload.MacSource = WORKING_TREE_SOURCE) -> list[str]:
        """Give command fixtures one real queue assignment before the adapter starts."""
        self.clear_interrupted_claims()
        if "--assignment-file" in runner_options:
            return []
        reply = self.fixture_placement(repository, verb, settings, runner_options, environment=environment, source=source)
        if not isinstance(reply, wire.Assignment):
            faulthandler.dump_traceback(all_threads=True)
            self.fail(f"The command fixture could not obtain its assigned destination: {reply!r}")
        assignment_file = self.root / f"assignment-{reply.assignment.episode}.json"
        _ = assignment_file.write_text(wire.encode_reply(reply))
        return ["--assignment-file", str(assignment_file)]

    def fixture_placement(self, repository: Path, verb: eligibility.MacVerb,
                          settings: Path | eligibility.DefaultMacSettings,
                          runner_options: tuple[str, ...], *, environment: dict[str, str] | None = None,
                          source: offload.MacSource = WORKING_TREE_SOURCE) -> wire.Reply:
        """The queue's reply to the fixture's placement request: an assignment, or the reason it refuses."""
        admission = caller_admission(self, self.root, self.environment)
        with self.protect_wait("the fixture placement"):
            owner_start = process_identity.process_start(os.getpid())
            if not isinstance(owner_start, process_identity.Started):
                self.fail("The command fixture has no checked coordinator identity")
            owner = wire.Owner(os.getpid(), owner_start.start)
            admission.proc.register(owner)
            target = runner_options[runner_options.index("--target") + 1] if "--target" in runner_options else "mac"
            settings_path = settings if isinstance(settings, Path) else self.config_path
            values = dict(line.split("=", 1) for line in settings_path.read_text().splitlines()
                          if "=" in line and not line.lstrip().startswith("#")) if settings_path.is_file() else self.config
            host = values.get("host", self.config["host"])
            provider: Literal["mac", "ssh"] = "mac" if target == "mac" else "ssh"
            scope = (claim_state.target_claim_scope(claim_state.StatePaths(self.state_directory), str(repository))
                     if provider == "mac" else claim_state.RepositoryScope(repository.name))
            destination = placement.PlacementDestination(provider, target, host, scope)
            local = admission.request(owner=owner, episode=uuid.uuid4().hex, step=verb)
            source_path = source.root if isinstance(source, offload.StagedDocSnapshot) else repository
            source_key = treekey.tree_key(str(source_path))
            source_identity = (execution_identity.SourceKeyKnown(source_key) if source_key is not None
                               else execution_identity.SourceKeyUnavailable("the fixture has no tree key"))
            constraints = placement.PlacementConstraints(source_identity, ("cargo", verb), str(repository), "hana",
                session_owner.owning_session(self.environment if environment is None else environment),
                (placement.PlacementCandidate(destination),), placement.PinnedHost(target),
                command_kind=fixture_kind(verb))
            request = wire.PlacementRequest(local.episode, placement.SubmittingOwner(admission.server.host, owner.pid, owner.start_time),
                local.since, local.profile, constraints, identity=local.identity, code_version=local.code_version)
            # An earlier grant can hold the same Mac scope (List 519).
            # Keep the 60-second placement limit and the thread trace (List 737).
            deadline = time.monotonic() + min(60, self.hang_guard.remaining())
            while True:
                self.end_fixture_placements(keep=local.episode)
                with admission.loop_turn():
                    reply, = admission.server.handle_request(request)
                remaining = min(deadline - time.monotonic(), self.hang_guard.remaining())
                if not isinstance(reply, wire.PlacementWait) or remaining <= 0:
                    break
                time.sleep(min(0.01, remaining))
            return reply

    def end_fixture_placements(self, *, keep: str = "") -> None:
        """Cancel waits and unused grants from fixture assignment files.

        The fixture supplies these assignments without a Verify coordinator.
        It must end the retry wait when the adapter command ends.
        """
        admission = caller_admission(self, self.root, self.environment)
        with self.protect_wait("unused fixture placements to end"), admission.loop_turn():
            server = admission.server
            waiting = cast(Callable[[wire.PlacementRequest], bool], getattr(server, "_placement_waiting"))
            for episode, request in tuple(server.placement_requests.items()):
                if (episode == keep or request.owner.pid != os.getpid()
                        or not (self.root / f"assignment-{episode}.json").is_file()):
                    continue
                key = server.current_assignments.get(episode, "")
                saved = server.assignments.get(key)
                unused = (saved is not None and isinstance(saved.state, placement.CurrentAssignment)
                          and isinstance(saved.permission, placement.PermissionAvailable))
                if unused or waiting(request):
                    _ = server.handle_request(wire.CancelPlacement(
                        uuid.uuid4().hex, episode, request.owner, "the command ended"))

    def cancel_interrupted_attempts(self, admission: AdmissionFixture, before: dict[str, placement.LaunchPermission],
                                    prior_claims: set[claim_state.ClaimIdentity]) -> None:
        # The test process owns the grant even when a child runs the adapter.
        server = admission.server
        with admission.loop_turn():
            for key in tuple(server.current_assignments.values()):
                saved = server.assignments[key]
                assignment = saved.assignment
                if (assignment.owner.pid != os.getpid() or assignment.destination.provider != "mac"
                        or before.get(key) == saved.permission):
                    continue
                reason = "the fixture command ended without a result"
                if isinstance(saved.permission, placement.PermissionAvailable):
                    _ = server.handle_request(wire.CancelPlacement(
                        uuid.uuid4().hex, assignment.episode, assignment.owner, reason))
                else:
                    _ = server.handle_request(wire.ExecutionReport(
                        uuid.uuid4().hex, assignment, saved.provider,
                        execution_identity.ExecutionEvidenceUnavailable(reason, server.clock.now()),
                        placement.AttemptCancelled(reason), placement.DispatchPathSettled()))

        # Keep the claim visible until the test asks for another command or assignment.
        self.interrupted_claims = self.fixture_claim_identities() - prior_claims

    def fixture_claim_identities(self) -> set[claim_state.ClaimIdentity]:
        paths = claim_state.StatePaths(self.state_directory)
        with self.protect_wait("the fixture claim lock"), claim_state.locked(paths.lock):
            return {claim_state.claim_identity(claim.record) for claim in claim_state.read_claims(paths)}

    def clear_interrupted_claims(self) -> None:
        if not self.interrupted_claims:
            return
        paths = claim_state.StatePaths(self.state_directory)
        with self.protect_wait("the fixture claim lock"), claim_state.locked(paths.lock):
            for claim in claim_state.read_claims(paths):
                record = claim.record
                identity = claim_state.claim_identity(record)
                if identity not in self.interrupted_claims:
                    continue
                scope = claim_state.claim_fence_scope_key(claim.path, record)
                folder = offload.fixed_folder_record(identity, paths.target, scope)
                saved_folder = offload_folder_record.SavedOffloadFolder(Path(self.environment["HOME"]) / folder.path)
                offload_folder_record.clear_fixed_folder_record(saved_folder)
                claim_state.claim_pending_start(paths, claim.path, record).unlink(missing_ok=True)
                claim.path.unlink()
        self.interrupted_claims.clear()

    def write_executable(self, path: Path, source: str) -> None:
        write_python_tool(path, source)

    def sync_config(self) -> None:
        _ = write_config_fixture(self.config_path.with_name("build_targets.conf"), f"enabled.mac={self.mac_enabled}\n")
        ready = self.config_path.with_suffix(".ready")
        _ = write_config_fixture(ready, "".join(f"{name}={value}\n" for name, value in self.config.items()), template="mac_test")
        lines = ready.read_text().splitlines()
        _ = ready.write_text("\n".join(line for line in lines
            if not line.startswith("linux_only.") or line.partition("=")[0] in self.config) + "\n")
        _ = ready.replace(self.config_path)

    def use_fixture_probe(self) -> None:
        """Supply a successful Mac probe for tests of the later copy or run."""
        result = offload.parse_probe("\n".join(self.fixture["probe_lines"]))
        self.assertIsInstance(result, offload.ProbeSnapshot)
        _ = self.enterContext(patch.object(offload, "probe_mac", return_value=result))

    def sync_fixture(self) -> None:
        assignments = [f"TEST_HANG_GUARD_SECS={test_hang_guard.TEST_HANG_GUARD_SECS}"]
        for name, value in self.fixture.items():
            if name == "run_lines":
                continue
            if isinstance(value, list):
                words = cast(list[str], value)
                assignments.append(f"{name}=(" + shlex.join(words) + ")")
            else:
                scalar = str(int(value)) if isinstance(value, bool) else str(value)
                assignments.append(f"{name}=" + shlex.quote(scalar))
        assignments.append("run_lines=(" + shlex.join([line["text"] for line in self.fixture["run_lines"]]) + ")")
        assignments.append("run_streams=(" + shlex.join([line["stream"] for line in self.fixture["run_lines"]]) + ")")
        _ = (self.stub_directory / "fixture.sh").write_text("\n".join(assignments) + "\n")

    def command(
        self,
        *nextest_arguments: str,
        repository: Path | None = None,
        filter_run: bool = False,
        timeout: float | None = None,
        subprocess_cli: bool = False,
        settings: Path | eligibility.DefaultMacSettings = eligibility.DEFAULT_MAC_SETTINGS,
        last_decline: str = "",
        separate_stderr: bool = False,
        copy: bool = False,
        verb: eligibility.MacVerb = "nextest",
        package: str = "hana",
        source: offload.MacSource = WORKING_TREE_SOURCE,
        runner_options: tuple[str, ...] = (),
        call_id: str = "call-17",
        direct_placement: bool = False,
        assigned_adapter: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        self.clear_interrupted_claims()
        if direct_placement and "--assignment-file" not in runner_options:
            # The command asks the service for its own grant.
            self.end_fixture_placements()
        self.result_path.unlink(missing_ok=True)
        arguments = [
            str(SCRIPT.resolve().parents[1] / "lib/py"),
            str(SCRIPT),
            "run",
            "--repo-root",
            str(self.repository if repository is None else repository),
            "--call-id",
            call_id,
        ]
        if isinstance(source, offload.StagedDocSnapshot):
            arguments.extend(["--source-root", str(source.root)])
        if package:
            arguments.extend(["--package", package])
        arguments.extend(["--verb", verb])
        if filter_run:
            arguments.append("--filter-run")
        if copy:
            arguments.append("--copy")
        if isinstance(settings, Path):
            arguments.extend(["--settings", str(settings)])
        if last_decline:
            arguments.extend(["--last-decline", last_decline])
        assignment_options = ([] if direct_placement or assigned_adapter else self.assignment_options(
            self.repository if repository is None else repository, verb, settings, runner_options, source=source))
        arguments.extend(["--result", str(self.result_path), *adapter_options(runner_options), *assignment_options, "--"])
        arguments.extend(nextest_arguments)
        main = assigned_adapter_main if assigned_adapter else offload.main
        admission = caller_admission(self, self.root, self.environment)
        server = admission.server
        with admission.loop_turn():
            before = {key: server.assignments[key].permission for key in server.current_assignments.values()}
        prior_claims = self.fixture_claim_identities()

        output = ""
        try:
            if subprocess_cli:
                with self.hang_timeout("the forked offload command"):
                    result = forked_cli(main, arguments[2:], self.environment, self.root,
                                        combined_output=not separate_stderr, guard=self.hang_guard, timeout=timeout,
                                        admission=admission)
            else:
                with self.protect_wait("the offload command"), reap_interrupted_commands():
                    result = invoke_cli(offload, main, arguments[2:], self.environment, self.root,
                                        combined_output=not separate_stderr, environment_lock=admission.loop_access)
            output = f"Command exit status {result.returncode}\n{result.stdout}{result.stderr}"
            return result
        finally:
            steps: list[tuple[str, Callable[[], object]]] = []
            if not self.result_path.exists():
                cancel = partial(self.cancel_interrupted_attempts, admission, before, prior_claims)
                steps.append(("cancel interrupted Mac attempts", cancel))
            if not subprocess_cli:
                steps.append(("end fixture placements", self.end_fixture_placements))
            try:
                run_cleanup_steps(*steps)
            except BaseException as error:
                error.add_note(output)
                raise

    def process_command(self, *arguments: str, separate_stderr: bool = False,
                        last_decline: str = "", assigned_adapter: bool = False,
                        runner_options: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
        # These cases inspect a claim owned by an exited launcher. Its lifetime
        # is part of the assertion, so use a child process rather than this process.
        # The child asks for its own placement, so the placement owner ends with it, as a real coordinator does.
        return self.command(*arguments, separate_stderr=separate_stderr,
                            last_decline=last_decline, subprocess_cli=True, assigned_adapter=assigned_adapter,
                            runner_options=runner_options, direct_placement=True)

    def command_with_cleanup_clock(self, *, separate_stderr: bool = False) -> subprocess.CompletedProcess[str]:
        # Keep elapsed_seconds real; advance its underlying clock at work boundaries.
        program = r'''
import subprocess
import sys
from scripts.mac_test import command_capture, eligibility, offload

start = offload.time.monotonic()
clock = [start]
offload.time.monotonic = lambda: clock[0]
real_capture = offload.ProcessController.capture
real_stream = offload.ProcessController.stream_mac_run
real_run = subprocess.run

def capture(self, arguments, *args, **kwargs):
    answer = real_capture(self, arguments, *args, **kwargs)
    if arguments[0] == "ssh":
        clock[0] = start + 1
    elif arguments[0] == "rsync":
        clock[0] = start + 2
    return answer

def stream(self, arguments, cleanup_limit=command_capture.NO_COMMAND_TIME_LIMIT):
    # The launcher hang guard bounds this wait for the fixture SSH stream to close.
    # The leftover check still uses its configured deadline.
    if isinstance(cleanup_limit, offload.CleanupAfterVerdict):
        cleanup_limit = command_capture.NO_COMMAND_TIME_LIMIT
    answer = real_stream(self, arguments, cleanup_limit)
    clock[0] = start + 3
    return answer

def run(arguments, **kwargs):
    if arguments[0] != "ssh" or "select_leftovers()" not in arguments[-1]:
        return real_run(arguments, **kwargs)
    clock[0] = start + 5
    try:
        answer = real_run(arguments, **kwargs)
    except subprocess.TimeoutExpired:
        clock[0] = start + 13
        raise
    clock[0] = start + 8
    return answer

offload.ProcessController.capture = capture
offload.ProcessController.stream_mac_run = stream
subprocess.run = run
raise SystemExit(offload.main())
'''

        def clocked() -> int:
            exec(compile(program, "<string>", "exec"), {"__name__": "__main__"})
            return 0

        with self.hang_timeout("the offload command with a cleanup clock"):
            return forked_cli(clocked, ["run", "--repo-root", str(self.repository), "--package", "hana",
                                        "--call-id", "call-17", "--result", str(self.result_path), "--"],
                              self.environment, Path(__file__).resolve().parents[2],
                              combined_output=not separate_stderr, guard=self.hang_guard,
                              admission=caller_admission(self, self.root, self.environment))

    def start_command(
        self,
        *nextest_arguments: str,
        script: Path = SCRIPT,
        extra: dict[str, str] | None = None,
        ignore_interrupt: bool = False,
        runner_options: tuple[str, ...] = (),
        call_id: str = "call-signal",
        direct_placement: bool = False,
    ) -> ManagedProcess[str]:
        """Start a command; with direct_placement the child asks for its own placement and its owner ends with it."""
        self.result_path.unlink(missing_ok=True)
        arguments = [
            str(SCRIPT.resolve().parents[1] / "lib/py"),
            str(script),
            "run",
            "--repo-root",
            str(self.repository),
            "--package",
            "hana",
            "--call-id",
            call_id,
            "--result",
            str(self.result_path),
            *adapter_options(runner_options),
            *(() if direct_placement else self.assignment_options(
                self.repository, "nextest", eligibility.DEFAULT_MAC_SETTINGS, runner_options,
                environment={**self.environment, **(extra or {})})),
            "--",
            *nextest_arguments,
        ]
        if ignore_interrupt:
            arguments = [
                "/bin/sh",
                "-c",
                'trap "" INT; exec "$@"',
                "offload-with-ignored-interrupt",
                *arguments,
            ]
        return self.enterContext(launch(
            arguments,
            cwd=self.root,
            env={**self.environment, **(extra or {})},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ))

    def stop_command(self, process: ManagedProcess[str], *gates: Path) -> None:
        self.stop_process(process, self.stub_directory / "finish-claim", *gates)

    def claim_stub_runner(self) -> Path:
        tools = self.private_tools()
        checkout = tools / "claim-runner"
        if not checkout.exists():
            tools.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="claim-runner-", dir=tools) as directory:
                staging = Path(directory) / "checkout"
                copy_runtime(staging)
                self.write_executable(staging / "scripts/mac_test/mac_test.py", CLAIM_STUB)
                _ = staging.rename(checkout)
        return checkout / "scripts/mac_test/offload.py"

    def state_command(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        with self.hang_timeout(f"the Mac state command {shlex.join(arguments)}") as remaining:
            return subprocess.run(
                [str(SCRIPT.resolve().parents[1] / "lib/py"), str(STATE_SCRIPT), *arguments],
                cwd=self.root,
                env=self.environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=remaining,
            )

    def events(self) -> list[CommandEvent]:
        path = self.stub_directory / "events.jsonl"
        try:
            stream = path.open(encoding="utf-8")
        except FileNotFoundError:
            return []
        with stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            contents = stream.read()
        events = [cast(CommandEvent, json.loads(line)) for line in contents.splitlines()]
        for event in events:
            if event["command"] == "ssh" and "copies.py mirror-use " in event["args"][-1]:
                event["args"] = mirror_use_payload(self, event["args"])
            if "claim" in event:
                event["copy_claim"] = event["claim"].get("copy", False)
                event["what"] = event["claim"]["what"]
        return events

    def events_for(self, command: str) -> list[CommandEvent]:
        return [event for event in self.events() if event["command"] == command]

    def remote_lint_event(self) -> CommandEvent:
        event, = (event for event in self.events_for("ssh")
                  if "~/.claude/scripts/lint/lint " in event["args"][-1])
        return {**event, "args": mirror_use_payload(self, event["args"])}

    def clear_events(self) -> None:
        (self.stub_directory / "events.jsonl").unlink(missing_ok=True)

    def wire_result(self, *, fix: bool = False) -> WireResult:
        """Read the result file. A run of the `mend-fix` verb also writes its fix."""
        lines = self.result_path.read_text(encoding="utf-8").splitlines()
        values = dict(line.split("=", 1) for line in lines)
        expected = {"mac", "reason", "seconds"}
        if values["mac"] == "declined" and values["reason"] == "busy":
            expected.add("holder")
        if fix:
            expected.add("fix")
        self.assertEqual(set(values), expected)
        self.assertEqual(len(lines), len(expected))
        _ = float(values["seconds"])
        return cast(WireResult, cast(object, values))

    def assert_wire(self, mac: str, reason: str, *, fix: bool = False) -> None:
        values = self.wire_result(fix=fix)
        self.assertEqual(values["mac"], mac)
        self.assertEqual(values["reason"], reason)
        self.assertGreaterEqual(float(values["seconds"]), 0.0)

    def assert_declined(
        self, result: subprocess.CompletedProcess[str], reason: str
    ) -> None:
        self.assertEqual(result.returncode, 75, result.stdout)
        self.assertTrue(result.stdout.endswith(f"mac_test: not running on the Mac ({reason})\n"), result.stdout)
        self.assertNotIn("mac_test: running on the Mac", result.stdout)
        self.assert_wire("declined", reason)
        self.assertFalse(self.claim_file.exists())

    def assert_claimed_commands(self) -> None:
        for event in self.events():
            if event["command"] in {"ssh", "rsync"}:
                self.assertTrue(event["claimed"], event)

    def leftover_events(self) -> list[CommandEvent]:
        return [event for event in self.events_for("ssh") if "select_leftovers()" in event["args"][-1]]

    def fixed_selector_patterns(self, remote: str = "") -> tuple[str, str]:
        path = (self.stub_directory / "fixed-checkout").read_text().strip()
        self.assertTrue(Path(path).is_absolute())
        self.assertEqual(path, str(self.build_root.resolve() / "hana" / "mac"))
        expected = re.escape(path)
        if not remote:
            remote = self.leftover_events()[-1]["args"][-1]
        assignments = {match[1]: match[2] for match in
                       re.finditer(r"^mirror_(command|file)_pattern=(.+)$", remote, re.MULTILINE)}
        command, = shlex.split(assignments["command"])
        cwd, = shlex.split(assignments["file"])
        self.assertIn("build[.]fixture", command)

        def normalize(pattern: str) -> str:
            # Python also escapes a hyphen outside brackets.
            return re.sub(r"\[(.)\]|-", lambda match: re.escape(match[1] or match[0]), pattern)

        ending = "([/'\"[:space:]]|$)"
        self.assertTrue(command.startswith("[/]") and command.endswith(ending), command)
        self.assertEqual(normalize(command.removesuffix(ending)), expected)
        self.assertTrue(cwd.startswith("^n[/]") and cwd.endswith("(/|$)"), cwd)
        self.assertEqual(normalize(cwd.removeprefix("^n").removesuffix("(/|$)")), expected)
        return command, cwd

    def assert_leftover_selectors(self, remote: str) -> None:
        if (self.stub_directory / "fixed-checkout").exists() and "recover_fixed_offload_folder" not in remote:
            command, cwd = self.fixed_selector_patterns(remote)
        else:
            command, cwd = HANA_COMMAND_PATTERN, HANA_CWD_PATTERN
        self.assertIn(f"mirror_command_pattern={shlex.quote(command)}\n", remote)
        self.assertIn(f"mirror_file_pattern={shlex.quote(cwd)}\n", remote)
        self.assertIn('uid=$(id -u) || return 1', remote)
        self.assertIn('pgrep -u "$uid" -f "$mirror_command_pattern"', remote)
        self.assertIn('lsof -n -P -a -u "$uid" -d cwd -Fpn', remote)
        self.assertIn('MAC_FILE_PATTERN="$mirror_file_pattern" awk', remote)
        self.assertIn('/^p/ { pid = substr($0, 2) }', remote)
        self.assertIn('$0 ~ ENVIRON["MAC_FILE_PATTERN"] { print pid }', remote)
        self.assertNotIn("pkill", remote)
        self.assertNotIn("PIPESTATUS", remote)
        self.assertNotIn(FIXTURE_MIRROR_ROOT + "/", remote.replace(FIXTURE_MIRROR_PATTERN + "/", ""))

    def remote_claim(self) -> RemoteClaimRecord:
        return cast(RemoteClaimRecord, json.loads(self.claim_file.read_text()))

    def mac_repository(self) -> claim_state.MacRepositoryIdentity:
        repository = claim_state.mac_repository_identity(str(self.repository))
        if isinstance(repository, claim_state.WholeMacScope):
            self.fail(f"The fixture repository has no Mac identity: {self.repository}")
        saved = repository.claim_repository()
        if not isinstance(saved, claim_state.MacRepositoryIdentity):
            self.fail(f"The fixture repository has no history key: {self.repository}")
        return saved

    def write_kept_claim(self, host: str = "previous-mac", *, legacy: bool = False) -> RemoteClaimRecord:
        self.claim_file = Path(self.environment[
            "MAC_TEST_FIXTURE_LEGACY_CLAIM_FILE" if legacy else "MAC_TEST_FIXTURE_CLAIM_FILE"
        ])
        self.claim_file.parent.mkdir(parents=True, exist_ok=True)
        record: RemoteClaimRecord = {"claim_id": "kept-claim", "episode": "kept-episode", "attempt": "kept-attempt",
                                     "submitting_session": "fixture-session",
                                     "pid": 1073741824, "proc_start": "gone", "what": "older tests",
                                     "worktree": str(self.repository), "since": datetime.now(timezone.utc).isoformat(),
                                     "remote_host": host}
        if not legacy:
            repository = self.mac_repository()
            record.update(repo_name=repository.mirror_name, repo_key=repository.key, mac_repository=repository.record())
        _ = self.claim_file.write_text(json.dumps(record))
        return record

    def assert_claim_is_kept(self, host: str = "mac") -> None:
        path = self.claim_file
        self.assertTrue(path.exists())
        record = self.remote_claim()
        self.assertEqual(record["remote_host"], host)
        self.assertIsInstance(process_identity.process_start(record["pid"]), process_identity.Gone)
        decoded = mac_test.read_run(path)
        self.assertNotIsInstance(decoded, mac_test.NoRun)
        if not isinstance(decoded, mac_test.NoRun):
            self.assertTrue(mac_test.run_is_live(decoded))

    def use_build_root(self, settings: Path, root: Path) -> None:
        """Point every build root at the folder under HOME; its dot proves that the leftover selectors escape it."""
        write_private_build_roots(settings, root)
        self.build_root = root

    def reset_leftover_case(self) -> None:
        """Give each case its own claim state and fixed build folder."""
        # The root cleanup removes the case after the admission service stops; the service can still write its state lock.
        case = Path(tempfile.mkdtemp(prefix="leftovers-", dir=self.root))
        home = case / "home"
        install_saved_folder_recovery(home)
        state = case / "state"
        for key in ("MAC_TEST_FIXTURE_CLAIM_FILE", "MAC_TEST_FIXTURE_LEGACY_CLAIM_FILE"):
            relative = Path(self.environment[key]).relative_to(self.state_directory)
            self.environment[key] = str(state / relative)
        self.state_directory = state
        self.claim_file = Path(self.environment["MAC_TEST_FIXTURE_CLAIM_FILE"])
        self.environment.update(HOME=str(home), MAC_TEST_STATE_DIR=str(state))
        self.use_build_root(Path(self.environment["CONF_DIR"]) / "build_folders.conf", home / "build.fixture")
        self.clear_events()
        for name in ("run-started", "cleanup-called", "selector-events.jsonl", "selector-answer", "fixed-checkout"):
            (self.stub_directory / name).unlink(missing_ok=True)

    def set_leftover_answer(self, outcome: str) -> None:
        # Only deliberate timeout cases use a short deadline; ordinary fixture
        # commands get a hang guard that does not race interpreter startup.
        self.config["leftover_timeout_s"] = "2" if outcome == "timeout" else "300"
        self.sync_config()
        self.fixture["cleanup_lines"] = ["leftovers=0", "rc=0"]
        self.fixture["cleanup_status"] = 0
        self.fixture["cleanup_error"] = ""
        self.fixture["hold_cleanup"] = False
        if outcome == "remaining":
            self.fixture["cleanup_lines"] = ["leftovers=3", "rc=0"]
        elif outcome == "missing_status":
            self.fixture["cleanup_lines"] = ["leftovers=0"]
        elif outcome == "early_status":
            self.fixture["cleanup_lines"] = ["rc=0", "leftovers=0"]
        elif outcome == "duplicate_count":
            self.fixture["cleanup_lines"] = ["leftovers=3", "leftovers=0", "rc=0"]
        elif outcome == "bare_cr":
            self.fixture["cleanup_lines"] = ["leftovers=0", "diagnostic\rrc=0"]
        elif outcome == "timeout":
            # Remain blocked until the cleanup deadline, regardless of machine load.
            self.fixture["hold_cleanup"] = True
        elif outcome == "ssh_error":
            self.fixture["cleanup_lines"] = []
            self.fixture["cleanup_status"] = 255
            self.fixture["cleanup_error"] = "connection\n  refused\tby host"
        self.sync_fixture()

    def assert_leftover_diagnostic(self, output: str, outcome: str) -> None:
        if outcome == "remaining":
            self.assertIn("mac_test: 3 leftover processes of a lost run are still on the Mac; it stays busy until they end\n", output)
        else:
            self.assertRegex(output, r"mac_test: could not confirm that a lost run's leftovers ended: [^\n]+; the Mac stays busy\n")
            if outcome == "timeout":
                self.assertRegex(output, r"timed out after 2(?:\.0)? s")
            if outcome == "ssh_error":
                self.assertIn("connection refused by host", output)

    def wait_for_path(self, path: Path) -> None:
        while True:
            with self.hang_timeout(str(path)) as remaining:
                if path.exists():
                    return
                time.sleep(min(0.01, remaining))

    def read_until_output(
        self, process: ManagedProcess[str], expected: str
    ) -> str:
        output = process.stdout
        if output is None:
            self.fail("runner output is unavailable")
        received = b""
        expected_bytes = expected.encode()
        waiting_for = f"output {expected!r} from runner {process.pid}"
        while expected_bytes not in received:
            with self.hang_timeout(waiting_for) as remaining:
                readable, _, _ = select.select([output], [], [], remaining)
            if not readable:
                self.fail(self.hang_diagnostic(waiting_for))
            chunk = os.read(output.fileno(), 4096)
            if not chunk:
                self.fail(f"runner ended before output {expected!r}")
            received += chunk
        return received.decode(errors="replace")

    def interrupt_held_claim(
        self, *, takeover: bool = False, after_takeover: bool = False,
        signal_group: bool = False, signal_number: int = signal.SIGTERM,
        reply_host: str = "reply-mac", runner_options: tuple[str, ...] = (),
    ) -> str:
        runner = self.claim_stub_runner()
        if after_takeover:
            # Each command places itself, so the first placement ends with its owner (List 519).
            first = self.start_command(script=runner, extra={"MAC_TEST_TAKEOVER_FIRST": "1"},
                                       direct_placement=True)
            try:
                _ = self.command_output(first, "the first claim command to exit")
            finally:
                self.stop_command(first)
        process = self.start_command(
            script=runner,
            extra={"MAC_TEST_HELD_TAKEOVER": "1" if takeover else "0",
                   "MAC_TEST_TAKEOVER_FIRST": "0",
                   "MAC_TEST_TAKEOVER_REPLY": reply_host},
            runner_options=runner_options, direct_placement=after_takeover,
        )
        try:
            self.wait_for_path(self.stub_directory / "claim-started")
            if signal_group:
                send_process_group(process.pid, signal_number)
            else:
                process.send_signal(signal_number)
            self.wait_for_ignored_signals(process)
            _ = (self.stub_directory / "finish-claim").write_text("continue\n")
            output, _ = self.command_output(process, "the interrupted claim command to exit")
        finally:
            self.stop_command(process)
        self.assertEqual(process.returncode, 128 + signal_number, output)
        self.assertFalse(self.result_path.exists())
        self.assertFalse((self.state_directory / "unreachable_until").exists())
        return output

    def wait_for_ignored_signals(self, process: ManagedProcess[str]) -> None:
        expected = sum(1 << (number - 1) for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP))
        waiting_for = f"runner {process.pid} to handle the claim signal"
        while True:
            with self.hang_timeout(waiting_for) as remaining:
                if process.poll() is not None:
                    return
                try:
                    status = Path(f"/proc/{process.pid}/status").read_text()
                except FileNotFoundError:
                    continue
                masks = [line.split()[1] for line in status.splitlines() if line.startswith("SigIgn:")]
                if masks and int(masks[0], 16) & expected == expected:
                    return
                time.sleep(min(0.01, remaining))

    def assert_fresh_claim_signal_releases_without_ssh(self, outcome: str) -> None:
        self.set_leftover_answer(outcome)
        output = self.interrupt_held_claim()
        state_events = (self.stub_directory / "state-events").read_text(
            encoding="utf-8"
        )
        self.assertEqual(state_events.splitlines(), ["claim", "release"], output)
        self.assertFalse(self.claim_file.exists(), output)
        self.assertEqual(self.events_for("ssh"), [])
        self.assertFalse((self.stub_directory / "cleanup-called").exists())

    def assert_takeover_signal_keeps_claim_for_leased_cleanup(self, reply_host: str) -> None:
        # The run holds mirror leases here. A later run checks leftovers under the cleanup lease.
        self.set_leftover_answer("clean")
        output = self.interrupt_held_claim(takeover=True, reply_host=reply_host)
        self.assertEqual((self.stub_directory / "state-events").read_text().splitlines(), ["claim"], output)
        self.assert_claim_is_kept("previous-mac")
        self.assertEqual(self.events_for("ssh"), [], output)
        self.assertFalse((self.stub_directory / "cleanup-called").exists())
        self.assertEqual(output, "", output)

    def use_linux_target(self) -> tuple[str, ...]:
        """Register the trusted Linux target box and return its runner options."""
        settings = self.root / "box.conf"
        _ = write_config_fixture(settings, "".join(f"{name}={value}\n" for name, value in {
            **self.config, "kinds": "test,check,lint,doc,build",
            "parity.rustc": "fixture", "parity.nextest": "fixture", "parity.mend": "fixture",
            "parity.scripts_commit": "fixture"}.items()), template="mac_test")
        registry = self.root / "build_targets.conf"
        _ = registry.write_text(registry.read_text().replace("targets=mac\n", "targets=mac,box\n")
                                + "kind.box=ssh\nplatform.box=linux\nsettings.box=box.conf\n")
        # The Linux runner refuses an untrusted source before it claims.
        _ = write_config_fixture(self.root / "nix_env.conf", f"trusted_home_folders={self.repository.name}\n")
        self.environment["HOME"] = str(self.root)
        # The Linux leftover selector has no lsof; answer it like the Mac selector.
        stub = self.bin_directory / "command-stub"
        _ = stub.write_text(stub.read_text().replace(
            "[[ $remote == *'select_leftovers()'* && $remote == *lsof* ]]", "[[ $remote == *'select_leftovers()'* ]]"))
        self.claim_file = claim_state.StatePaths(self.state_directory, "mac").run
        return ("--target", "box", "--settings", str(settings))

    def assert_linux_takeover_signal_checks_reply_host(self, outcome: str, reply_host: str = "reply-box") -> None:
        options = self.use_linux_target()
        self.set_leftover_answer(outcome)
        output = self.interrupt_held_claim(takeover=True, reply_host=reply_host, runner_options=options)
        state_events = (self.stub_directory / "state-events").read_text().splitlines()
        if not reply_host:
            self.assertEqual(state_events, ["claim"], output)
            self.assert_claim_is_kept("previous-mac")
            self.assertEqual(output, "mac_test: could not confirm that a lost run's leftovers ended: "
                             + "the kept claim's host could not be read; the box stays busy\n")
            self.assertEqual(self.events_for("ssh"), [], output)
            self.assertFalse((self.stub_directory / "cleanup-called").exists())
            return
        ssh = self.events_for("ssh")
        self.assertEqual(len(ssh), 1, output)
        self.assertEqual(ssh[0]["args"][-2], reply_host, output)
        self.assertIn("select_leftovers()", ssh[0]["args"][-1])
        self.assertTrue((self.stub_directory / "cleanup-called").exists())
        if outcome == "clean":
            self.assertEqual(state_events, ["claim", "release"], output)
            self.assertFalse(self.claim_file.exists(), output)
            self.assertEqual(output, "", output)
            return
        self.assertEqual(state_events, ["claim"], output)
        self.assert_claim_is_kept("previous-mac")
        if outcome == "remaining":
            self.assertEqual(output, "mac_test: 3 leftover processes of a lost run are still on the box; "
                             + "it stays busy until they end\n")
        else:
            self.assertRegex(output, r"^mac_test: could not confirm that a lost run's leftovers ended: "
                             + r"[^\n]*connection refused by host[^\n]*; the box stays busy\n$")

    def remove_tree_key(self) -> None:
        # The origin keeps the history key for the Mac claim. A tree key needs HEAD.
        git = ["git", "-C", str(self.repository)]
        with self.hang_timeout("git remote add for the fixture") as remaining:
            _ = subprocess.run([*git, "remote", "add", "origin", "https://example.invalid/fixture/hana.git"],
                               check=True, timeout=remaining)
        with self.hang_timeout("git update-ref for the fixture") as remaining:
            _ = subprocess.run([*git, "update-ref", "-d", "HEAD"], check=True, timeout=remaining)
        self.claim_file = claim_state.StatePaths(self.state_directory, "mac").claims / self.mac_repository().claim_file
        self.environment["MAC_TEST_FIXTURE_CLAIM_FILE"] = str(self.claim_file)

    def commit_sent_tree(self) -> str:
        environment = {
            **self.environment,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "test", "GIT_COMMITTER_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        with self.hang_timeout("the fixture commit for the sent tree") as remaining:
            result = subprocess.run(
                ["git", "commit", "-q", "--allow-empty", "-m", "sent tree"],
                cwd=self.repository, env=environment, capture_output=True, text=True, check=False, timeout=remaining,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        key = treekey.tree_key(str(self.repository))
        self.assertIsInstance(key, str)
        assert isinstance(key, str)
        return key

    def run_with_copy_change(self, change: Callable[[], None], *, source_changed: bool = False) -> str:
        self.fixture["hold_copy"] = True
        self.sync_fixture()
        process = self.start_command()
        try:
            self.wait_for_path(self.stub_directory / "copy-started")
            change()
            _ = (self.stub_directory / "continue-copy").write_text("continue\n")
            output, _ = self.command_output(process, "the command to exit after the copy")
            self.assertEqual(process.returncode, 75 if source_changed else 0, output)
            self.assert_wire("declined" if source_changed else "passed", "source_changed" if source_changed else "")
            if source_changed:
                self.assertFalse(any("mirror-use" in event["args"][-1] for event in self.events_for("ssh")))
        finally:
            self.stop_command(process, self.stub_directory / "continue-copy")
        return output

    def sent_command_words(self) -> list[str]:
        self.assertEqual(len(self.events_for("rsync")), 1)
        launches = [event["args"][-1] for event in self.events_for("ssh") if "lint nextest" in event["args"][-1]]
        self.assertEqual(len(launches), 1, self.events())
        remote, = launches
        words, _ = split_mac_run_command(remote)
        return words

    def assert_stable_copy_sends_key(self) -> None:
        # A later stable copy must send its key after the earlier copy omitted it.
        self.clear_events()
        self.fixture["hold_copy"] = False
        self.sync_fixture()
        key = self.commit_sent_tree()
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"BUILDLOG_SENT_TREE_KEY={key}", self.sent_command_words())

    def write_portable_workspace(self) -> None:
        _ = (self.repository / "Cargo.toml").write_text('[workspace]\nmembers=["portable"]\n')
        member = self.repository / "portable"
        member.mkdir(exist_ok=True)
        _ = (member / "Cargo.toml").write_text('[package]\nname="portable"\nversion="0.1.0"\n')

