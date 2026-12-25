"""Exercise placement return and SSH routing with executable stand-ins."""
from __future__ import annotations

from scripts.lib.process_supervisor import ManagedProcess, launch as launch_process, run as managed_run
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
import fcntl
import io
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import BinaryIO, TextIO, cast
import unittest
from unittest import mock
from uuid import uuid4

from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import build_copies, build_folders, conf, removal_guard, scratch, folder_publication
from scripts.lib.build_copies_test_support import (FixedRegistrationKillPoint, fixed_registration_snapshot,
                                                   kill_fixed_registration, private_copy_config)
from scripts.lib.checkout_test_support import write_stdlib_tool
from scripts.lib.fork_test_support import ForkChildren, forked_main
from scripts.lib.git_test_support import commit_repository
from scripts.lib.in_process_test_support import call_main
from scripts.lib.process_group import send_process_group, signal_descendant
from scripts.lib.python_startup.sitecustomize import startup_pythonpath
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.build_hold import override_guard
from scripts.build_hold.test_override_guard import installed_script
from scripts.lint import tmp_sweep
from scripts.lint import sweep
from scripts.mac_test import eligibility, floor_claims, mac_queue_run, mac_queue_worker, mac_test, mac_transport
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.production import staff
from scripts.production.staff_test_support import fixture_runtime_id


# A shell start costs about a tenth of a Python start, and most cases start this stand-in two times.
# Each event line holds the arguments, each one ended by a unit separator.
QUEUE = r'''
root=$FAKE_QUEUE_STATE
{ for arg in "$@"; do printf '%s\037' "$arg"; done; printf '\n'; } >> "$root/events"
if [ "$1" = place-step ]; then
    receipt= episode= previous=
    for arg in "$@"; do
        case $previous in
            --assignment-file) [ -n "$receipt" ] || receipt=$arg ;;
            --episode) [ -n "$episode" ] || episode=$arg ;;
        esac
        previous=$arg
    done
    # A test gives its own reply with the shell lines of this file.
    if [ -e "$root/reply.sh" ]; then
        . "$root/reply.sh"
    fi
    if [ "$FAKE_QUEUE_BUSY" = 1 ]; then
        echo "waiting for the Mac"
        exit 78
    fi
    if [ "$FAKE_QUEUE_WAIT" = 1 ]; then
        printf waiting > "$root/waiting"
        sleep 60
    fi
    if [ "$FAKE_QUEUE_REFUSE" = 1 ]; then
        printf 'refused\tclosed\n'
        exit 2
    fi
    if [ -e "$root/block-on-placement.json" ]; then
        mv "$root/block-on-placement.json" "$MAC_TEST_STATE_DIR/block.json"
    fi
    if [ "$FAKE_QUEUE_SIDECARS" = 1 ]; then
        : > "$receipt.wait"
        : > "$receipt.queued"
    fi
    printf '{"episode":"%s","attempt":"attempt"}' "$episode" > "$receipt"
    printf 'mac\tmac\tfake-mac\t0\t%s\tattempt\n' "$episode"
else
    if [ "$FAKE_RETURN_FAIL" = 1 ]; then
        exit 3
    fi
    echo '{"state":"closed"}'
fi
'''

# The stand-in for ssh is a shell script for the same start cost as QUEUE.
# It saves the remote command text, which is the last argument; the host comes before it.
SSH_REMOTE_LINE = 'printf \'%s\' "$last" > "$root/remote"\n'
SSH = r'''#!/bin/sh
root=$FAKE_QUEUE_STATE
host=
last=
for arg; do host=$last; last=$arg; done
case $last in *mac_stopped=*)
    printf '%s' "$last" > "$root/stop"
    [ "$FAKE_STOP_FAIL" = 1 ] && exit 255
    echo mac_stopped=4567
    exit 0;;
esac
''' + SSH_REMOTE_LINE + r'''echo mac_group=4567
if [ "$FAKE_SSH_HOLD" = 1 ]; then
    echo 'Mac command started'
    # The real ssh sends the end of its input to the Mac wrapper, which stops the work.
    cat > /dev/null
    printf closed > "$root/input_closed"
    exit 255
fi
status=${FAKE_MAC_STATUS:-0}
echo 'Mac output'
if [ "$status" = 125 ]; then
    echo 'mac cargo gate refused: placement closed; run it through mac_queue_run.py' >&2
fi
echo "mac_exit=$status"
'''
# This ssh stand-in runs the remote command text on this machine.
SSH_LOCAL = '#!/bin/sh\nfor last; do :; done\nexec /bin/zsh -c "$last"\n'


def python_stub(source: str) -> str:
    return f"#!{sys.executable}\n" + source


def plain_ssh_builds(root: Path) -> list[str]:
    forbidden = re.compile(r"\b(?:ssh|on_mac)\b[^\n]*(?:\bcargo(?:\s|$)|\brustc(?:\s|$)|\bnextest(?:\s|$)|scripts/lint/lint\b|/target/(?:debug|release)/)")
    findings: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.suffix not in (".py", ".sh") or path.name.startswith("test_") or "test_support" in path.name:
            continue
        # Item 11 changes offload.py after the queue merge.
        if path.relative_to(root).as_posix() == "mac_test/offload.py":
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if not line.lstrip().startswith("#") and forbidden.search(line):
                findings.append(f"{path.relative_to(root)}:{number}: {line.strip()}")
    return findings


# The queue releases on process end, so these files set no signal handler (user rule, 2026-11-14).
NO_HANDLER_FILES = ("lint/nextest_tokens.py", "mac_test/mac_queue_run.py", "mac_test/mac_queue_worker.py",
                    "mac_test/mac_transport.py", "mac_test/cargo_gate/gate.zsh")
SIGNAL_HANDLER = re.compile(r"\bsignal\.(?:signal|SIG_IGN|SIG_DFL|pthread_sigmask|setitimer)\b|\bfrom signal import\b"
                            + r"|^\s*trap\b|\bTRAP[A-Z]+\b")


def signal_handlers(root: Path, names: tuple[str, ...]) -> list[str]:
    findings: list[str] = []
    for name in names:
        for number, line in enumerate((root / name).read_text().splitlines(), 1):
            if not line.lstrip().startswith("#") and SIGNAL_HANDLER.search(line):
                findings.append(f"{name}:{number}: {line.strip()}")
    return findings


def queue_fixture(root: Path, ssh_source: str = SSH) -> dict[str, str]:
    queue = root / "queue.sh"
    _ = queue.write_text(QUEUE)
    ssh = root / "ssh"
    _ = ssh.write_text(ssh_source)
    ssh.chmod(0o755)
    # The caller's copy lease descriptors are not open in this test's children.
    environment = {**os.environ, **config_environment(root / "config"), "FAKE_QUEUE_STATE": str(root),
                   "PATH": str(root) + os.pathsep + os.environ["PATH"], "HOME": str(root),
                   "MAC_TEST_STATE_DIR": str(root / "mac-test"), "STAFF_FILE": str(root / "staff.json"),
                   "COPIES_COMMAND_LEASE_FDS": "",
                   # The startup hook gives the fixture Python starts the dataclass code cache, as scripts/lib/py does.
                   "PYTHONPATH": startup_pythonpath(os.environ.get("PYTHONPATH", ""))}
    _ = write_config_fixture(root / "config/mac_gate.conf", "admission_client_command="
                             + shlex.join(["/bin/sh", str(queue)]) + "\n")
    return environment


def queue_with_ready_event(root: Path) -> Path:
    """Run the real queue and wait for the watcher pipe in lifecycle tests."""
    source = Path(__file__).resolve().parents[2]
    script = root / "queue-entry.py"
    _ = script.write_text(f"import sys\nsys.path.insert(0, {str(source)!r})\n" + r"""
import os
import select

from scripts.mac_test import mac_queue_run

def wait_for_ready(output, _timeout):
    expected = b"ready\n"
    received = b""
    while received != expected:
        readable, _, _ = select.select([caller, output], [], [])
        if caller in readable:
            return False
        chunk = os.read(output, len(expected) - len(received))
        received += chunk
        if not chunk or not expected.startswith(received):
            return False
    return True

with os.fdopen(os.dup(int(sys.argv[sys.argv.index("--caller-fd") + 1])), "rb") as pipe:
    caller = pipe.fileno()
    mac_queue_run.watcher_ready = wait_for_ready
    raise SystemExit(mac_queue_run.main())
""")
    return script


def run_in_child(command: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Give the queue a separate process so its ownership ends with the command."""
    return forked_main(mac_queue_run.main, [mac_queue_run.__file__, *command[3:]], environment,
                       Path.cwd(), timeout=TEST_HANG_GUARD_SECS)


def run_in_process(command: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the `python -m scripts.mac_test.mac_queue_run` command in this process, with the result of a child run."""
    return call_main(mac_queue_run.main, [mac_queue_run.__file__, *command[3:]], env=environment)


def end_queue_fixture(process: ManagedProcess[str] | ManagedProcess[bytes] | subprocess.Popen[str] | subprocess.Popen[bytes],
                      caller: BinaryIO) -> None:
    """Close the caller pipe so the queue can stop and reap its watcher; a managed queue loses its whole group."""
    caller.close()
    try:
        _ = process.wait(timeout=TEST_HANG_GUARD_SECS)
    except subprocess.TimeoutExpired:
        if isinstance(process, ManagedProcess):
            process.send_group_signal(signal.SIGKILL)
        else:
            process.kill()
        _ = process.wait(timeout=TEST_HANG_GUARD_SECS)
        raise


class QueueRunTests(unittest.TestCase):
    def test_run_directory_holds_the_start_and_final_names_before_the_run_lock(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        env = queue_fixture(root)
        state = root / ".local/state/mac-queue"
        _ = write_config_fixture(root / "config/build_folders.conf",
                                 f"roots.build={state}\nroots.build.natedev={state}\n")
        names = tuple(build_folders.PublicationName(state, root / mac_queue_run.RUNS / name)
                      for name in ("episode", "episode.new"))
        open_file = os.open
        observed: list[Path] = []

        def check_open(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if path == names[1].path / "lock":
                observed.append(Path(path))
                for name in names:
                    with self.assertRaises(build_folders.PublicationNameHeld), build_folders.hold_publication_names(
                            (name,), borrow=False):
                        self.fail(f"{name.path} was available")
            return open_file(path, flags, mode, dir_fd=dir_fd)

        with (mock.patch.dict(os.environ, env, clear=True),
              mock.patch.object(os, "open", check_open),
              mac_queue_run.run_directory("episode") as folder):
            self.assertEqual(folder, names[0].path)
            self.assertTrue(folder.is_dir())
        self.assertEqual(observed, [names[1].path / "lock"])
        self.assertFalse(names[0].path.exists())

    def test_run_directory_keeps_a_folder_that_replaced_the_run(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with (mock.patch.dict(os.environ, queue_fixture(root), clear=True), redirect_stderr(io.StringIO()) as errors,
              mac_queue_run.run_directory("episode") as folder):
            _ = folder.rename(root / "retired")
            folder.mkdir()
            _ = (folder / "work").write_text("kept\n")
        self.assertEqual((folder / "work").read_text(), "kept\n")
        self.assertIn(f"mac queue: kept {folder}: ", errors.getvalue())

    def test_ended_run_cleanup_keeps_a_folder_that_replaced_the_run(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        environment = queue_fixture(root)
        stale = root / mac_queue_run.RUNS / "stale"
        stale.mkdir(parents=True)
        (stale / "lock").touch()
        _ = (stale / "run.json").write_text(json.dumps({"lifecycle_script": str(root / "callback"),
                                                        "arguments": [], "host": "fake-mac"}))

        def replace_run(*_arguments: object, **_options: object) -> int:
            _ = stale.rename(root / "retired")
            stale.mkdir()
            _ = (stale / "work").write_text("kept\n")
            return 0

        with (mock.patch.dict(os.environ, environment, clear=True), redirect_stderr(io.StringIO()) as errors,
              mock.patch.object(mac_queue_run, "run_callback", side_effect=replace_run) as callback):
            mac_queue_run.clean_ended_runs(environment)
        callback.assert_called_once()
        self.assertEqual((stale / "work").read_text(), "kept\n")
        self.assertIn(f"mac queue: kept {stale}: ", errors.getvalue())

    def test_a_removal_error_does_not_stop_the_queue(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        environment = queue_fixture(root)
        runs = root / mac_queue_run.RUNS
        for name in ("first", "second"):
            (runs / name).mkdir(parents=True)
            (runs / name / "lock").touch()
        remove = build_folders.CheckedRemovalTree.remove

        def fail_first(tree: build_folders.CheckedRemovalTree, *, repair_access: bool = False,
                       metadata_last: tuple[str, ...] = ()) -> None:
            if tree.path.name != "second":
                raise RuntimeError("fixture removal error")
            remove(tree, repair_access=repair_access, metadata_last=metadata_last)

        with (mock.patch.dict(os.environ, environment, clear=True), redirect_stderr(io.StringIO()) as errors,
              mock.patch.object(build_folders.CheckedRemovalTree, "remove", fail_first)):
            mac_queue_run.clean_ended_runs(environment)
            with mac_queue_run.run_directory("episode"):
                pass
        self.assertTrue((runs / "first/lock").is_file())
        self.assertFalse((runs / "second").exists())
        for name in ("first", "episode"):
            self.assertIn(f"mac queue: kept {runs / name}: fixture removal error", errors.getvalue())

    def test_a_partial_removal_keeps_the_lock_for_the_next_cleanup(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        environment = queue_fixture(root)
        stale = root / mac_queue_run.RUNS / "stale"
        stale.mkdir(parents=True)
        for name in ("lock", "output"):
            (stale / name).touch()
        list_folder, unlink = os.listdir, os.unlink

        def lock_first(path: int | str | Path = ".") -> list[str]:
            return sorted(list_folder(path), key=lambda name: name != "lock")

        def keep_output(path: str | Path, *, dir_fd: int | None = None) -> None:
            if path == "output":
                raise PermissionError("fixture removal error")
            unlink(path, dir_fd=dir_fd)

        with mock.patch.dict(os.environ, environment, clear=True), redirect_stderr(io.StringIO()) as errors:
            with mock.patch.object(os, "listdir", lock_first), mock.patch.object(os, "unlink", keep_output):
                mac_queue_run.clean_ended_runs(environment)
            self.assertIn(f"mac queue: kept {stale}: fixture removal error", errors.getvalue())
            self.assertTrue((stale / "lock").is_file())
            mac_queue_run.clean_ended_runs(environment)
        self.assertFalse(stale.exists())

    def test_ended_run_cleanup_reads_the_record_of_the_locked_folder(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        environment = queue_fixture(root)
        stale = root / mac_queue_run.RUNS / "stale"

        def make_run(host: str) -> None:
            stale.mkdir(parents=True)
            (stale / "lock").touch()
            _ = (stale / "run.json").write_text(json.dumps({"lifecycle_script": str(root / "callback"),
                                                            "arguments": [], "host": host}))

        make_run("fake-mac")
        lock = fcntl.flock

        def replace_run(descriptor: int, operation: int) -> None:
            lock(descriptor, operation)
            if not (root / "retired").exists() and os.path.samestat(os.fstat(descriptor), (stale / "lock").stat()):
                _ = stale.rename(root / "retired")
                make_run("other-mac")

        with (mock.patch.dict(os.environ, environment, clear=True), redirect_stderr(io.StringIO()),
              mock.patch.object(fcntl, "flock", replace_run),
              mock.patch.object(mac_queue_run, "run_callback", return_value=0) as callback):
            mac_queue_run.clean_ended_runs(environment)
        self.assertEqual(cast(dict[str, str], callback.call_args.args[4])["MAC_QUEUE_HOST"], "fake-mac")
        self.assertTrue((stale / "run.json").is_file())

    def test_smoke_status_holds_its_stage_before_publishing(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        environment = queue_fixture(root)
        scratch_root = root / "scratch"
        environment.update(SCRATCH_ROOT=str(scratch_root), TMPDIR=str(root))
        episode = uuid4().hex
        folder = scratch_root / f"mac-smoke-{episode}"
        folder.mkdir(parents=True)
        _ = (folder / "status").write_text("0\n")
        stage = scratch_root / ".removing-1-0123456789abcdef"
        with (mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.object(build_folders, "removal_stage_path", return_value=stage),
              mock.patch.object(mac_queue_worker, "_publish_smoke_status") as publish):
            def checked_publish(status: bytes) -> None:
                names = build_folders.path_change_names((folder, stage))
                self.assertEqual(len(names), 2)
                for name in names:
                    with self.assertRaises(build_folders.PublicationNameHeld), build_folders.hold_publication_names(
                            (name,), borrow=False):
                        self.fail(f"{name.path} was available")
                self.assertEqual(status, b"0\n")
            publish.side_effect = checked_publish
            self.assertEqual(mac_queue_worker.take_smoke_status(episode), 0)
        publish.assert_called_once()
        self.assertFalse(folder.exists())

    def test_stop_remote_fails_when_ssh_stalls(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            stalled_stop = SSH.replace("    echo mac_stopped=4567\n", "    exec sleep 2\n")
            environment = queue_fixture(root, stalled_stop)
            _ = write_config_fixture(root / "config/mac_gate.conf", "terminate_grace_seconds=0.2\n")
            _ = write_config_fixture(root / "config/mac_test.conf", "probe_timeout_s=0.3\n")
            placement = mac_transport.MacPlacement("fake-mac", "episode", "attempt")
            remote = mac_transport.RemoteRun(mac_transport.RemoteState.LIVE, 4567)
            with mock.patch.dict(os.environ, environment, clear=True):
                self.assertFalse(mac_transport.stop_remote(placement, remote))
            self.assertIn("signal_group TERM", (root / "stop").read_text())

    def test_the_placement_line_reads_with_and_without_the_older_extra_field(self) -> None:
        expected = mac_transport.MacPlacement("fake-mac", "episode", "attempt")
        for line in ("mac\tmac\tfake-mac\t0\tepisode\tattempt", "mac\tmac\tfake-mac\tepisode\tattempt"):
            with self.subTest(line=line):
                self.assertEqual(mac_queue_run.parse_placement(f"waiting\n{line}\n"), expected)

    def test_remote_run_exits_when_the_mac_stops_answering(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lost_link = SSH.replace(SSH_REMOTE_LINE + "echo mac_group=4567\n", SSH_REMOTE_LINE
                + 'case " $* " in *" ServerAliveInterval=15 "*) exit 255;; esac\n' + "echo mac_group=4567\n")
            environment = queue_fixture(root, lost_link)
            result = run_in_child(self.command(root), environment)
            self.assertEqual(result.returncode, 255, result.stdout + result.stderr)
            self.assertIn("the Mac returned no exit status", result.stderr)
            self.assertIn("the queue ends it when this run ends", result.stderr)
            self.assertEqual([event[0] for event in self.events(root)], ["place-step"])

    def command(self, root: Path, kind: str = "shot") -> list[str]:
        return [sys.executable, "-m", "scripts.mac_test.mac_queue_run", "--what", "camera shot", "--kind", kind,
                "--package", "hana", "--worktree", str(root), "--cwd", "/Mac scratch/checkout", "--",
                "/bin/zsh", "-c", "cargo build -p hana; printf '%s' 'quoted value'"]

    def command_with_caller_pipe(self, root: Path) -> list[str]:
        """Move the input pipe to the descriptor the queue passes to its watcher."""
        command = self.command(root)
        command[3:3] = ["--caller-fd", "3"]
        return ["sh", "-c", 'exec 3<&0 0</dev/null; exec "$@"', "queue-fixture", *command]

    @staticmethod
    def episode(event: list[str]) -> str:
        return event[event.index("--episode") + 1]

    def events(self, root: Path) -> list[list[str]]:
        return [line.split("\x1f")[:-1] for line in (root / "events").read_text().splitlines()]

    def test_a_command_with_no_worktree_sends_the_absolute_working_directory(self) -> None:
        # L3116: the class default of Arguments kept argparse from its default, so the queue read the repository ".".
        with mock.patch.object(mac_queue_run, "run", return_value=0) as run:
            self.assertEqual(mac_queue_run.main(["--what", "install", "--kind", "install", "--package", "hana", "--",
                                                 "/bin/zsh", "-c", "true"]), 0)
        args = cast(mac_queue_run.Arguments, run.call_args.args[0])
        self.assertEqual(args.worktree, Path.cwd())
        self.assertTrue(args.worktree.is_absolute())

    def test_clear_smoke_bundle_keeps_a_directory_with_a_nested_mount(self) -> None:
        native_platform = sys.platform
        open_directory_path = build_folders._open_directory_path  # pyright: ignore[reportPrivateUsage]
        rename = build_folders._rename_without_replacing  # pyright: ignore[reportPrivateUsage]

        def check_nested_mount(platform: str) -> None:
            with tempfile.TemporaryDirectory() as temporary, ExitStack() as patches:
                root = Path(temporary).resolve()
                episode = uuid4().hex
                directory = root / f"upload.{episode}"
                mounted = directory / "mounted"
                mounted.mkdir(parents=True)
                bundle = directory / "upload"
                _ = bundle.write_text("bundle")
                canary = mounted / "keep"
                _ = canary.write_text("keep")
                identity = mounted.stat()
                root_status = root.stat()
                home = root / "home"
                home.mkdir()
                mount_id = removal_guard.mount_id
                check_mount = build_folders._check_removal_mount  # pyright: ignore[reportPrivateUsage]
                refused: list[Path] = []

                def mounted_id(descriptor: int) -> str:
                    if os.path.samestat(identity, os.fstat(descriptor)):
                        return "nested mount"
                    # Read the guest mount ID on the native platform.
                    with mock.patch.object(sys, "platform", native_platform):
                        return mount_id(descriptor)

                def rename_fixture(parent: int, source: str, destination: str) -> None:
                    with mock.patch.object(sys, "platform", native_platform):
                        rename(parent, source, destination)

                def open_directory_path_fixture(descriptor: int, requested: Path) -> Path:
                    with mock.patch.object(sys, "platform", native_platform):
                        return open_directory_path(descriptor, requested)

                def record_refusal(path: Path, descriptor: int, mount: str,
                                   snapshot: build_folders.RemovalMountSnapshot | None = None) -> None:
                    try:
                        check_mount(path, descriptor, mount, snapshot)
                    except build_folders.RemovalTreeChanged:
                        if os.path.samestat(identity, os.fstat(descriptor)):
                            refused.append(mounted)
                        raise

                _ = cast(object, patches.enter_context(mock.patch.dict(os.environ, {
                    **private_copy_config(root).environment, "HOME": str(home),
                })))
                _ = patches.enter_context(build_folders.verified_guest_removal_root(
                    root, (root_status.st_dev, root_status.st_ino)))
                _ = patches.enter_context(mock.patch.object(sys, "platform", platform))
                _ = patches.enter_context(mock.patch.object(removal_guard, "mount_id", side_effect=mounted_id))
                _ = patches.enter_context(mock.patch.object(build_folders, "_check_removal_mount", record_refusal))
                if platform == "darwin":
                    _ = patches.enter_context(mock.patch.object(folder_publication, "mac_mount_points",
                                                                return_value=(Path("/"), mounted)))
                if platform != native_platform:
                    _ = patches.enter_context(mock.patch.object(build_folders, "_open_directory_path",
                                                                open_directory_path_fixture))
                    _ = patches.enter_context(mock.patch.object(build_folders, "_rename_without_replacing", rename_fixture))
                with self.assertRaisesRegex(OSError, "removal crosses a mount|guarded smoke bundle removal refused"):
                    mac_queue_worker.clear_smoke_bundle(bundle, episode)
                self.assertIn(mounted, refused)
                self.assertEqual(canary.read_text(), "keep")
                self.assertEqual(bundle.read_text(), "bundle")

        for platform in (("linux", "darwin") if native_platform == "linux" else ("darwin",)):
            with self.subTest(platform=platform):
                check_nested_mount(platform)

    def test_clear_smoke_bundle_recovers_an_upload_after_sigkill(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            uploads = root / "scratch"
            episode = uuid4().hex
            directory = uploads / f"upload.{episode}"
            directory.mkdir(parents=True)
            bundle = directory / "upload"
            _ = bundle.write_text("bundle")

            def kill_before_delete(*, repair_access: bool) -> None:
                self.assertFalse(repair_access)
                os.kill(os.getpid(), signal.SIGKILL)

            def interrupted_cleanup() -> int:
                with mock.patch.object(build_folders.CheckedRemovalTree, "remove", side_effect=kill_before_delete):
                    mac_queue_worker.clear_smoke_bundle(bundle, episode)
                return 0

            with mock.patch.dict(os.environ, private_copy_config(root).environment):
                with ForkChildren() as children:
                    result = children.start(interrupted_cleanup).result()
                self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
                self.assertFalse(directory.exists())
                lock = directory.with_name(directory.name + ".lock")
                self.assertTrue(lock.is_file())
                [staged] = [path for path in uploads.glob(".removing-*") if path.is_dir()]
                self.assertEqual((staged / bundle.name).read_text(), "bundle")
                mac_queue_worker.clear_smoke_bundle(bundle, episode)
            self.assertFalse(staged.exists())
            self.assertFalse(lock.exists())
            self.assertFalse(any(uploads.glob(".removing-*")))
            self.assertFalse(any(uploads.glob("*.smoke-removal.json")))

    def test_smoke_status_recovers_a_result_after_sigkill(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        environment = {**private_copy_config(root).environment, "SCRATCH_ROOT": str(root / "scratch")}

        def check_recovery(unlinked_status: bool) -> None:
            episode = uuid4().hex
            status = mac_queue_worker.smoke_status_path(episode)
            status.parent.mkdir(parents=True)
            _ = status.write_text("4\nretained\n")

            def stop_during_removal(tree: build_folders.CheckedRemovalTree, *, repair_access: bool = False) -> None:
                self.assertFalse(repair_access)
                if unlinked_status:
                    with tree.authority.open_child(tree.path.name, tree.info) as staged:
                        staged.unlink(status.name)
                os.kill(os.getpid(), signal.SIGKILL)

            def interrupted_status() -> int:
                with mock.patch.object(build_folders.CheckedRemovalTree, "remove", stop_during_removal):
                    return mac_queue_worker.take_smoke_status(episode)

            with ForkChildren() as children:
                result = children.start(interrupted_status).result()
                self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
                self.assertFalse(status.parent.exists())
                [staged] = [path for path in status.parent.parent.glob(".removing-*") if path.is_dir()]
                self.assertEqual((staged / status.name).exists(), not unlinked_status)
                recovered = children.start(lambda: mac_queue_worker.take_smoke_status(episode)).result()
                self.assertEqual((recovered.returncode, recovered.stdout), (0, "mac_smoke_status=4\nretained\n"),
                                 recovered.stderr)

            self.assertEqual(list(status.parent.parent.iterdir()), [])
            self.assertEqual(mac_queue_worker.take_smoke_status(episode), 1)

        for unlinked_status in (False, True):
            with self.subTest(unlinked_status=unlinked_status), mock.patch.dict(os.environ, environment):
                check_recovery(unlinked_status)

    def test_smoke_status_flushes_the_result_before_removing_its_intent(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        environment = {**private_copy_config(root).environment, "SCRATCH_ROOT": str(root / "scratch")}
        unlink = build_folders.AuthorizedRemovalParent.unlink

        def check_output(recovery: bool) -> None:
            episode = uuid4().hex
            status = mac_queue_worker.smoke_status_path(episode)
            status.parent.mkdir(parents=True)
            _ = status.write_text("4\nretained\n")
            intent = f".{status.parent.name}.smoke-status-removal.json"

            def stop_after_staging(*, repair_access: bool) -> None:
                self.assertFalse(repair_access)
                os.kill(os.getpid(), signal.SIGKILL)

            def stop_after_unlink(parent: build_folders.AuthorizedRemovalParent, name: str) -> None:
                unlink(parent, name)
                if name == intent:
                    os.kill(os.getpid(), signal.SIGKILL)

            def start_recovery() -> int:
                with mock.patch.object(build_folders.CheckedRemovalTree, "remove", side_effect=stop_after_staging):
                    return mac_queue_worker.take_smoke_status(episode)

            def remove_intent() -> int:
                with mock.patch.object(build_folders.AuthorizedRemovalParent, "unlink", stop_after_unlink):
                    return mac_queue_worker.take_smoke_status(episode)

            with ForkChildren() as children:
                if recovery:
                    staged = children.start(start_recovery).result()
                    self.assertEqual(staged.returncode, -signal.SIGKILL, staged.stderr)
                    self.assertTrue((status.parent.parent / intent).is_file())
                stopped = children.start(remove_intent).result()

            self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)
            self.assertEqual(list(status.parent.parent.iterdir()), [])
            self.assertEqual(stopped.stdout, "mac_smoke_status=4\nretained\n")

        for recovery in (False, True):
            with self.subTest(recovery=recovery), mock.patch.dict(os.environ, environment):
                check_output(recovery)

    def test_smoke_uses_a_fixed_registration_staging_name(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        private = private_copy_config(root)
        source = root / "source"
        source.mkdir()
        placement = f"{uuid4().hex}/{uuid4().hex}"
        with mock.patch.dict(os.environ, {**private.environment, "HOME": str(root), "MAC_PLACEMENT": placement}):
            _ = subprocess.run(["git", "init", "-q", str(source)], check=True, capture_output=True)
            _ = subprocess.run(["git", "-C", str(source), "remote", "add", "origin", "https://example.test/widget.git"],
                               check=True, capture_output=True)
            _ = (source / "tracked").write_text("source")
            revision = commit_repository(source, "source")
            with build_folders.fixed_repository_build_folder("widget", machine="mac", unit="verify") as folder:
                (folder / "target").mkdir()
                _ = (folder / "target/cache").write_text("Cargo output")
            with (mock.patch("scripts.agents.remote.this_machine", return_value="mac"),
                  mock.patch.object(sys, "stdin", io.StringIO("+")),
                  mock.patch.object(build_folders, "linked_build_checkout",
                                    wraps=build_folders.linked_build_checkout) as verify,
                  redirect_stdout(io.StringIO())):
                command = [sys.executable, "-c", "pass"]
                result = mac_queue_worker.run_smoke_folder(source, "verify", revision, "", "", "fixture", command)
            self.assertEqual(result, 4)
            stage = source / ".git/mac-smoke-worktree"
            verify.assert_any_call(stage / "checkout", source)
            self.assertFalse(stage.exists())
            self.assertEqual((folder / "target/cache").read_text(), "Cargo output")

    def test_smoke_refuses_current_and_legacy_staging_before_writing_records(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        private = private_copy_config(root)
        source = root / "source"
        source.mkdir()
        episode = uuid4().hex
        placement = f"{episode}/{uuid4().hex}"
        with mock.patch.dict(os.environ, {**private.environment, "HOME": str(root), "MAC_PLACEMENT": placement}):
            _ = subprocess.run(["git", "init", "-q", str(source)], check=True, capture_output=True)
            _ = subprocess.run(["git", "-C", str(source), "remote", "add", "origin", "https://example.test/widget.git"],
                               check=True, capture_output=True)
            _ = (source / "tracked").write_text("source")
            revision = commit_repository(source, "source")
            folder = root / "build/widget/mac"
            (folder / "target").mkdir(parents=True)
            _ = (folder / "target/cache").write_text("Cargo output")
            _ = (folder / "local-work").write_text("fixed folder work")
            stage = source / ".git/mac-smoke-worktree"
            legacy = folder.parent / ".smoke-git-previous"
            for path in (stage, legacy):
                path.mkdir()
                _ = (path / "data").write_bytes(b"saved work")
            record_dir = mac_queue_worker.smoke_folder_record(episode).parent
            record_dir.mkdir(parents=True)
            _ = (record_dir / f"{uuid4().hex}.json").write_bytes(b"previous run")
            before = fixed_registration_snapshot(root / "build", source, record_dir)
            output = io.StringIO()
            with (mock.patch("scripts.agents.remote.this_machine", return_value="mac"),
                  mock.patch.object(sys, "stdin", io.StringIO("+")),
                  redirect_stdout(output),
                  self.assertRaises(build_folders.IncompleteFixedRegistration) as refused):
                _ = mac_queue_worker.run_smoke_folder(source, "retry", revision, "", "", "fixture", [])
            message = str(refused.exception)
            self.assertIn(f"  staging folder: {stage}", message)
            self.assertIn(f"  staging folder: {legacy}", message)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(fixed_registration_snapshot(root / "build", source, record_dir), before)

    def test_smoke_refuses_a_registration_killed_after_the_start_mark(self) -> None:
        self.assert_smoke_refuses_killed_registration(FixedRegistrationKillPoint.BEFORE_GIT)

    def test_smoke_refuses_a_registration_killed_during_rescue(self) -> None:
        self.assert_smoke_refuses_killed_registration(FixedRegistrationKillPoint.DURING_RESCUE)

    def assert_smoke_refuses_killed_registration(self, point: FixedRegistrationKillPoint) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        private = private_copy_config(root)
        source = root / "source"
        source.mkdir()
        episode = uuid4().hex
        placement = f"{episode}/{uuid4().hex}"
        with mock.patch.dict(os.environ, {**private.environment, "HOME": str(root), "MAC_PLACEMENT": placement}):
            _ = subprocess.run(["git", "init", "-q", str(source)], check=True, capture_output=True)
            _ = subprocess.run(["git", "-C", str(source), "remote", "add", "origin", "https://example.test/widget.git"],
                               check=True, capture_output=True)
            _ = (source / "tracked").write_bytes(b"source")
            revision = commit_repository(source, "source")
            folder = root / "build/widget/mac"
            kill_fixed_registration(source, folder, revision, os.environ, point)
            record = mac_queue_worker.smoke_folder_record(episode)
            attempt = source / ".git/mac-linux-folder.retry"
            before = fixed_registration_snapshot(root / "build", source, record.parent, attempt)
            output = io.StringIO()
            with (mock.patch("scripts.agents.remote.this_machine", return_value="mac"), redirect_stdout(output),
                  self.assertRaises(build_folders.IncompleteFixedRegistration) as refused):
                _ = mac_queue_worker.run_smoke_folder(source, "retry", revision, "", "", "fixture", [])
            self.assertIn(f"  registration start mark: {build_folders.lease_path(folder)}", str(refused.exception))
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(fixed_registration_snapshot(root / "build", source, record.parent, attempt), before)

    def test_rows_81_82_smoke_refuses_untracked_directories_before_checkout(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        private = private_copy_config(root)
        source = root / "source"
        source.mkdir()
        placement = f"{uuid4().hex}/{uuid4().hex}"
        with mock.patch.dict(os.environ, {**private.environment, "HOME": str(root), "MAC_PLACEMENT": placement}):
            _ = subprocess.run(["git", "init", "-q", str(source)], check=True, capture_output=True)
            _ = subprocess.run(["git", "-C", str(source), "remote", "add", "origin", "https://example.test/widget.git"],
                               check=True, capture_output=True)
            _ = (source / "tracked").write_text("source")
            revision = commit_repository(source, "source")
            with build_folders.fixed_repository_build_folder("widget", machine="mac", unit="verify") as folder:
                build_copies.prepare_fixed_checkout(source, folder, revision, reserved=("target",))
                tracked = folder / "tracked"
                _ = tracked.write_text("local edits")
                notes = folder / "notes"
                notes.mkdir()
                _ = (notes / "proof").write_text("working data")
            with (mock.patch("scripts.agents.remote.this_machine", return_value="mac"),
                  mock.patch.object(sys, "stdin", io.StringIO("+")),
                  redirect_stdout(io.StringIO()),
                  self.assertRaisesRegex(ValueError, "untracked folders")):
                _ = mac_queue_worker.run_smoke_folder(source, "verify", revision, "", "", "fixture", ["/usr/bin/true"])
            self.assertEqual(tracked.read_text(), "local edits")
            self.assertEqual((notes / "proof").read_text(), "working data")

    def write_block(self, path: Path, *, expired: bool = False, ci: mac_test.CiSwitch = "not_configured",
                    session: str = "holder-session") -> None:
        now = datetime.now(UTC)
        since = now - timedelta(hours=2) if expired else now
        mac_test.write_block(path, mac_test.ActiveMacBlock(
            "fixture-holder", "fixture work\nneeds the Mac", since, since + timedelta(hours=1),
            mac_test.RecordedSession(session, "fixture-holder"),
            mac_test.NO_SHOWRUNNER, ci, mac_test.FREE_MESSAGE_NOT_NEEDED))

    def test_run_waits_once_for_another_sessions_block(self) -> None:
        for block_after_request in (False, True):
            with self.subTest(block_after_request=block_after_request), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment = {**queue_fixture(root), "CODEX_THREAD_ID": "other-session"}
                block = Path(environment["MAC_TEST_STATE_DIR"]) / "block.json"
                block.parent.mkdir()
                self.write_block(root / "block-on-placement.json" if block_after_request else block)
                previous = ["place-step", "claim-failed"] if block_after_request else []
                waits = 0

                def release_after_two_waits(_step: str, _record: int) -> None:
                    nonlocal waits
                    waits += 1
                    self.assertTrue(block.is_file())
                    self.assertFalse((root / "remote").exists())
                    events = self.events(root) if (root / "events").exists() else []
                    self.assertEqual([event[0] for event in events], previous)
                    if waits == 2:
                        block.unlink()

                with (mock.patch.dict(os.environ, environment, clear=True),
                      mock.patch.object(mac_queue_run, "wait_for_change", side_effect=release_after_two_waits),
                      redirect_stdout(io.StringIO()) as output):
                    self.assertEqual(mac_queue_run.main(self.command(root, "run")[3:]), 0)
                self.assertEqual(waits, 2)
                self.assertEqual(output.getvalue().splitlines(), [
                    "waiting for mac: the Mac is blocked",
                    "Mac output", "mac_exit=0",
                ])
                self.assertTrue((root / "remote").is_file())
                self.assertEqual([event[0] for event in self.events(root)],
                                 [*previous, "place-step", "cancel-placement"])

    def test_run_starts_for_the_block_holder(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = {**queue_fixture(root), "CLAUDE_CODE_SESSION_ID": "holder-session"}
            block = Path(environment["MAC_TEST_STATE_DIR"]) / "block.json"
            block.parent.mkdir()
            self.write_block(block)
            result = run_in_process(self.command(root, "run"), environment)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["Mac output", "mac_exit=0"])
            self.assertTrue(block.is_file())
            self.assertTrue((root / "remote").is_file())

    def test_run_uses_the_block_holding_units_session_for_placement(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            named_run = root / "unit-run"
            holder = fixture_runtime_id("queue-run-holder")
            environment = {**queue_fixture(root), "UNIT_RUN_DIR": str(named_run),
                           "CLAUDE_CODE_SESSION_ID": "worker-session", "CODEX_THREAD_ID": "worker-thread"}
            director = staff.StaffId(fixture_runtime_id("queue-run-director"))
            parent = staff.StaffRow(director, "showrunner", "fixture-director", staff.StaffRoot(),
                                    current_session=director)
            row = staff.StaffRow(staff.StaffId(fixture_runtime_id("queue-run-unit")), "unit", "fixture-holder",
                                 staff.ReportsTo(director), current_session=staff.StaffId(holder),
                                 run=staff.OpenRun(named_run), unit_type=staff.UnitDetails("direct"))
            _ = Path(environment["STAFF_FILE"]).write_text(staff.StaffSnapshot((parent, row)).encode())
            block = Path(environment["MAC_TEST_STATE_DIR"]) / "block.json"
            block.parent.mkdir()
            self.write_block(block, session=holder)
            with mock.patch.dict(os.environ, environment, clear=True), redirect_stdout(io.StringIO()) as output:
                self.assertIn(row, staff.local_snapshot().rows)
                self.assertEqual(mac_queue_run.main(["--no-wait", *self.command(root, "run")[3:]]), 0)
            placed = self.events(root)[0]
            self.assertEqual(placed[placed.index("--session-id") + 1], holder)
            self.assertEqual(output.getvalue().splitlines(), ["Mac output", "mac_exit=0"])
            self.assertTrue(block.is_file())

    def test_shot_of_the_block_holding_units_worker_starts_with_its_own_placement_session(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            named_run = root / "unit-run"
            holder = fixture_runtime_id("queue-shot-holder")
            environment = {**queue_fixture(root), "UNIT_RUN_DIR": str(named_run),
                           "CLAUDE_CODE_SESSION_ID": "worker-session", "CODEX_THREAD_ID": "worker-thread"}
            director = staff.StaffId(fixture_runtime_id("queue-shot-director"))
            parent = staff.StaffRow(director, "showrunner", "fixture-director", staff.StaffRoot(),
                                    current_session=director)
            row = staff.StaffRow(staff.StaffId(fixture_runtime_id("queue-shot-unit")), "unit", "fixture-holder",
                                 staff.ReportsTo(director), current_session=staff.StaffId(holder),
                                 run=staff.OpenRun(named_run), unit_type=staff.UnitDetails("direct"))
            _ = Path(environment["STAFF_FILE"]).write_text(staff.StaffSnapshot((parent, row)).encode())
            block = Path(environment["MAC_TEST_STATE_DIR"]) / "block.json"
            block.parent.mkdir()
            self.write_block(block, session=holder)
            with mock.patch.dict(os.environ, environment, clear=True), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(mac_queue_run.main(["--no-wait", *self.command(root, "shot")[3:]]), 0)
            placed = self.events(root)[0]
            self.assertEqual(placed[placed.index("--session-id") + 1], "worker-thread")
            self.assertEqual(output.getvalue().splitlines(), ["Mac output", "mac_exit=0"])
            self.assertTrue(block.is_file())

    def test_block_during_recovery_prevents_prepare_and_removes_retry_receipts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = {**queue_fixture(root), "FAKE_QUEUE_SIDECARS": "1"}
            block = Path(environment["MAC_TEST_STATE_DIR"]) / "block.json"
            block.parent.mkdir()
            callback = root / "callback"
            write_stdlib_tool(callback, """
import json, sys
from pathlib import Path
if sys.argv[1] == "prepare":
    Path(__file__).with_name("prepared").touch()
    Path(sys.argv[2]).write_text(json.dumps(sys.argv[3:]))
""")
            receipts = root / mac_queue_run.RECEIPTS

            def block_after_placement(_environment: dict[str, str]) -> None:
                if len(self.events(root)) == 1:
                    self.assertEqual(sorted(path.suffix for path in receipts.iterdir()), [".json", ".queued", ".wait"])
                    self.write_block(block)
                else:
                    for suffix in (".wait", ".queued"):
                        for path in receipts.glob("*" + suffix):
                            path.unlink()

            def release_block(_step: str, _record: int) -> None:
                self.assertFalse((root / "prepared").exists())
                self.assertFalse((root / "remote").exists())
                self.assertEqual([event[0] for event in self.events(root)], ["place-step", "claim-failed"])
                self.assertEqual(list(receipts.iterdir()), [])
                block.unlink()

            with (mock.patch.dict(os.environ, environment, clear=True),
                  mock.patch.object(mac_queue_run, "clean_ended_runs", side_effect=block_after_placement),
                  mock.patch.object(mac_queue_run, "wait_for_change", side_effect=release_block) as wait,
                  redirect_stdout(io.StringIO()) as output):
                status = mac_queue_run.main(["--lifecycle-script", str(callback), *self.command(root, "run")[3:]])
            self.assertEqual(status, 0)
            wait.assert_called_once()
            self.assertTrue((root / "prepared").is_file())
            self.assertTrue((root / "remote").is_file())
            self.assertEqual(output.getvalue().splitlines(), [
                "waiting for mac: the Mac is blocked",
                "Mac output", "mac_exit=0",
            ])

    def test_mac_run_refuses_blocked_or_unreadable_state_after_placement(self) -> None:
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment = {**queue_fixture(root), "CODEX_THREAD_ID": "other-session",
                               "FAKE_QUEUE_SIDECARS": "1"}
                block = Path(environment["MAC_TEST_STATE_DIR"]) / "block.json"
                block.parent.mkdir()
                pending = root / "block-on-placement.json"
                if unreadable:
                    _ = pending.write_text("damaged\n")
                    expected = f"state unreadable: {block}\n"
                else:
                    self.write_block(pending)
                    expected = "blocked by fixture-holder: fixture work\nneeds the Mac\n"

                callback = root / mac_queue_run.MAC_RUN_SCRIPT.name
                with (mock.patch.dict(os.environ, environment, clear=True),
                      mock.patch.object(mac_queue_run, "run_callback") as lifecycle,
                      mock.patch.object(mac_queue_run, "wait_to_retry") as wait,
                      mock.patch.object(mac_queue_run, "wait_for_change") as change_wait,
                      redirect_stdout(io.StringIO()) as output):
                    status = mac_queue_run.main(["--lifecycle-script", str(callback), *self.command(root, "run")[3:]])

                self.assertEqual(status, 9)
                self.assertEqual(output.getvalue(), expected)
                lifecycle.assert_not_called()
                wait.assert_not_called()
                change_wait.assert_not_called()
                self.assertTrue(block.is_file())
                self.assertFalse((root / "remote").exists())
                self.assertEqual([event[0] for event in self.events(root)], ["place-step", "cancel-placement"])
                self.assertEqual(list((root / mac_queue_run.RECEIPTS).iterdir()), [])

    def check_kind_waits_for_a_block_after_its_placement(self, kind: str) -> None:
        """A block or an unreadable block record that appears at placement keeps the kind waiting."""
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment = {**queue_fixture(root), "CODEX_THREAD_ID": "other-session"}
                block = Path(environment["MAC_TEST_STATE_DIR"]) / "block.json"
                block.parent.mkdir()
                pending = root / "block-on-placement.json"
                if unreadable:
                    _ = pending.write_text("damaged\n")
                    expected = f"Waiting for a readable Mac block record: {block}"
                else:
                    self.write_block(pending)
                    expected = "waiting for mac: the Mac is blocked"
                waits = 0

                def release_block(*_wait: str | int) -> None:
                    nonlocal waits
                    waits += 1
                    self.assertTrue(block.is_file())
                    self.assertFalse((root / "remote").exists())
                    self.assertEqual([event[0] for event in self.events(root)], ["place-step", "claim-failed"])
                    block.unlink()

                with (mock.patch.dict(os.environ, environment, clear=True),
                      mock.patch.object(mac_queue_run, "wait_to_retry" if unreadable else "wait_for_change",
                                        side_effect=release_block),
                      redirect_stdout(io.StringIO()) as output):
                    self.assertEqual(mac_queue_run.main(self.command(root, kind)[3:]), 0)
                self.assertEqual(waits, 1)
                self.assertEqual(output.getvalue().splitlines(), [expected, "Mac output", "mac_exit=0"])
                self.assertTrue((root / "remote").is_file())
                self.assertEqual([event[0] for event in self.events(root)],
                                 ["place-step", "claim-failed", "place-step", "cancel-placement"])
                placed, failed, placed_again, _ = self.events(root)
                self.assertEqual(failed[1:], ["--assignment-file", placed[placed.index("--assignment-file") + 1],
                                              "--reason", "blocked"])
                self.assertEqual(self.episode(placed), self.episode(placed_again))

    def test_shot_waits_for_a_block_after_its_placement(self) -> None:
        self.check_kind_waits_for_a_block_after_its_placement("shot")

    def test_install_waits_for_a_block_after_its_placement(self) -> None:
        self.check_kind_waits_for_a_block_after_its_placement("install")

    def test_probe_waits_for_a_block_after_its_placement(self) -> None:
        self.check_kind_waits_for_a_block_after_its_placement("probe")

    def check_kind_keeps_one_episode_while_the_mac_is_busy(self, kind: str) -> None:
        """The wait asks the queue only when its episode line changes. A refusal of the queue ends the call."""
        for refused in (False, True):
            with self.subTest(refused=refused), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment = {**queue_fixture(root), "CODEX_THREAD_ID": "other-session", "BUILDLOG_DIR": str(root / "buildlog")}
                check_seconds = 0.05
                _ = write_config_fixture(root / "config/build_admission.conf", f"waiting_pass_seconds={check_seconds}\n")
                block = Path(environment["MAC_TEST_STATE_DIR"]) / "block.json"
                block.parent.mkdir()
                episodes = root / "buildlog/admission/episodes"
                episodes.mkdir(parents=True)
                reply = root / "reply.sh"
                _ = reply.write_text('echo "waiting mac" > "$BUILDLOG_DIR/admission/episodes/$episode"\n'
                                     + 'echo "resource mac busy"\nexit 78\n')

                def change_the_answer() -> list[str]:
                    wait_until(lambda: (root / "events").exists() and self.events(root) != [], root, watch_writes=True)
                    time.sleep(check_seconds * 10)
                    busy = [event[0] for event in self.events(root)]
                    if refused:
                        self.write_block(block)
                        _ = reply.write_text("printf 'refused\\tblocked\\n'\nexit 2\n")
                    else:
                        reply.unlink()
                    line, = episodes.iterdir()
                    _ = line.write_text("waiting\n")
                    return busy

                with (mock.patch.dict(os.environ, environment, clear=True), ThreadPoolExecutor(1) as pool,
                      redirect_stdout(io.StringIO()) as output):
                    changes = pool.submit(change_the_answer)
                    self.assertEqual(mac_queue_run.main(self.command(root, kind)[3:]), 2 if refused else 0)
                self.assertEqual(changes.result(), ["place-step"])
                self.assertEqual(output.getvalue().splitlines(), [
                    "resource mac busy", *(["refused\tblocked"] if refused else ["Mac output", "mac_exit=0"])])
                events = self.events(root)
                self.assertEqual([event[0] for event in events], ["place-step"] * 2 + ["cancel-placement"])
                self.assertEqual(len({self.episode(event) for event in events}), 1)

    def test_shot_keeps_one_episode_while_the_mac_is_busy(self) -> None:
        self.check_kind_keeps_one_episode_while_the_mac_is_busy("shot")

    def test_install_keeps_one_episode_while_the_mac_is_busy(self) -> None:
        self.check_kind_keeps_one_episode_while_the_mac_is_busy("install")

    def test_probe_keeps_one_episode_while_the_mac_is_busy(self) -> None:
        self.check_kind_keeps_one_episode_while_the_mac_is_busy("probe")

    def test_expired_block_allows_immediate_work_even_when_ci_restore_fails(self) -> None:
        for restore_fails in (False, True):
            with self.subTest(restore_fails=restore_fails), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment = queue_fixture(root)
                block = Path(environment["MAC_TEST_STATE_DIR"]) / "block.json"
                block.parent.mkdir()
                self.write_block(block, expired=True, ci="off_by_this_block" if restore_fails else "not_configured")
                _ = write_config_fixture(root / "config/mac_test.conf", "ci_repo=fixture/project\n")
                with (mock.patch.dict(os.environ, environment, clear=True),
                      mock.patch.object(mac_test, "switch_ci_back", return_value=mac_test.GhFailure("fixture CI error")) as restore,
                      mock.patch.object(mac_test, "send_to_block_recipients") as send,
                      mock.patch.object(mac_test, "record_hold_event") as hold,
                      mock.patch.object(mac_test, "start_watcher") as watcher,
                      mock.patch.object(mac_queue_run, "wait_for_change") as wait,
                      redirect_stdout(io.StringIO()) as output):
                    status = mac_queue_run.main(["--no-wait", *self.command(root, "run")[3:]])
                wait.assert_not_called()
                self.assertFalse(block.exists())
                self.assertTrue((root / "remote").exists())
                self.assertEqual(status, 0)
                self.assertEqual(output.getvalue().splitlines(), ["Mac output", "mac_exit=0"])
                hold.assert_called_once()
                send.assert_called_once()
                due = mac_test.read_ci_restore(mac_test.StatePaths(block.parent))
                if restore_fails:
                    restore.assert_called_once()
                    watcher.assert_called_once()
                    self.assertIsInstance(due, mac_test.CiRestoreDue)
                else:
                    restore.assert_not_called()
                    watcher.assert_not_called()
                    self.assertIsInstance(due, mac_test.NoCiRestoreDue)

    def test_two_sessions_run_without_waiting_or_repeating_a_failed_ci_restore(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = queue_fixture(root)
            block = Path(environment["MAC_TEST_STATE_DIR"]) / "block.json"
            block.parent.mkdir()
            self.write_block(block, expired=True, ci="off_by_this_block")
            _ = write_config_fixture(root / "config/mac_test.conf", "ci_repo=fixture/project\n")
            with (mock.patch.dict(os.environ, environment, clear=True),
                  mock.patch.object(mac_test, "switch_ci_back", return_value=mac_test.GhFailure("fixture CI error")) as restore,
                  mock.patch.object(mac_test, "send_to_block_recipients") as send,
                  mock.patch.object(mac_test, "record_hold_event") as hold,
                  mock.patch.object(mac_test, "start_watcher") as watcher,
                  mock.patch.object(mac_queue_run, "wait_to_retry", side_effect=AssertionError("unexpected wait"))):
                for session in ("first-waiter", "second-waiter"):
                    with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": session}),
                          redirect_stdout(io.StringIO()) as output):
                        self.assertEqual(mac_queue_run.main(self.command(root, "run")[3:]), 0)
                    self.assertEqual(output.getvalue().splitlines(), ["Mac output", "mac_exit=0"])
                    self.assertFalse(block.exists())
                    self.assertIsInstance(mac_test.read_ci_restore(mac_test.StatePaths(block.parent)), mac_test.CiRestoreDue)
            restore.assert_called_once()
            send.assert_called_once()
            watcher.assert_called_once()
            hold.assert_called_once()

    def test_installed_run_refuses_a_mac_state_override_before_placement(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            installed = installed_script(root, "mac_test/mac_queue_run.py")
            override = str(root / "private-mac-state")
            with (mock.patch.object(mac_queue_run, "__file__", str(installed.script)),
                  mock.patch.object(override_guard, "user_home", return_value=installed.home),
                  mock.patch.dict(os.environ, {"MAC_TEST_STATE_DIR": override}, clear=True),
                  mock.patch.object(mac_queue_run, "run") as run, redirect_stderr(io.StringIO()) as error,
                  self.assertRaises(SystemExit) as stopped):
                _ = mac_queue_run.main(self.command(root, "run")[3:])
            self.assertEqual(stopped.exception.code, override_guard.REFUSED_STATUS)
            self.assertIn(f"MAC_TEST_STATE_DIR is set to '{override}'", error.getvalue())
            run.assert_not_called()

    def test_run_starts_without_a_mac_block(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result = run_in_process(self.command(root, "run"), queue_fixture(root))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["Mac output", "mac_exit=0"])
            self.assertTrue((root / "remote").is_file())

    def test_queued_mirror_command_waits_for_the_floor_and_holds_the_lease(self) -> None:
        self.check_queued_mirror_lease("hana", "hana", git=True)

    def test_queue_leases_the_resolved_cwd_even_for_a_different_or_non_git_worktree(self) -> None:
        for git in (True, False):
            with self.subTest(git=git):
                self.check_queued_mirror_lease("source", "other", git=git)

    def check_queued_mirror_lease(self, worktree: str, mirror_name: str, *, git: bool) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checkout = root / worktree
        checkout.mkdir()
        if git:
            _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)
            _ = subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin",
                                f"https://example.test/{worktree}"], check=True, capture_output=True)
        environment = queue_fixture(root, ssh_source=SSH_LOCAL)
        _ = write_config_fixture(root / "config/mac_test.conf", "mirror_root=~/mirrors\nfloor_sweep_timeout_s=5\n")
        mirror = root / "mirrors" / mirror_name
        workdir = mirror / "subdir"
        workdir.mkdir(parents=True)
        alias = root / "alias"
        alias.symlink_to(workdir, target_is_directory=True)
        shim = root / ".claude/scripts/lib/py"
        shim.parent.mkdir(parents=True)
        _ = shim.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
        shim.chmod(0o755)
        # The real /proc scan reads every process on the machine, so this test reads only its own process.
        # RemoteCopiesTests.test_open_file_below_mirror_keeps_the_mirror_busy keeps the real scan covered.
        own_proc = root / "proc"
        own_proc.mkdir()
        (own_proc / str(os.getpid())).symlink_to(f"/proc/{os.getpid()}")
        real_scan = tmp_sweep.process_paths

        def own_process_paths(_proc: str, prefix: str | tuple[str, ...]
                              ) -> tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable:
            return real_scan(str(own_proc), prefix)

        _ = self.enterContext(mock.patch.object(tmp_sweep, "process_paths", own_process_paths))
        started = root / "started"
        lease = floor_claims.mirror_lock_path(mirror)
        group = lease.with_name(lease.name + build_folders.MacFloorLeaseFile.GROUP.value)
        work = """import fcntl, sys
from pathlib import Path

assert Path.cwd() == Path(sys.argv[3]).resolve()
with Path(sys.argv[2]).open() as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        Path(sys.argv[1]).touch()
    else:
        raise SystemExit("queued command has no shared lease")
"""
        command = self.command(checkout, "run")[:-3]
        command[command.index("--cwd") + 1] = str(alias)
        command.extend((sys.executable, "-c", work, str(started), str(group), str(workdir)))
        with ExitStack() as floor:
            self.assertTrue(floor.enter_context(sweep.mac_floor_mirror_leases({mirror})))
            with launch_process(command, env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                bufsize=0) as process:
                try:
                    assert process.stdout is not None
                    stdout = cast(BinaryIO, process.stdout)
                    self.assertTrue(select.select([stdout], [], [], 8)[0])
                    self.assertEqual(stdout.readline(), b"Mac queue: camera shot\n")
                    self.assertTrue(select.select([stdout], [], [], 8)[0])
                    self.assertIn(b"waiting for the Mac floor sweep", stdout.readline())
                    self.assertFalse(started.exists())
                    floor.close()
                    output, _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(process.returncode, 0, output.decode())
                finally:
                    if process.poll() is None:
                        process.send_group_signal(signal.SIGKILL)
        self.assertTrue(started.is_file())

    def test_a_cwd_outside_the_mirror_does_not_wait_for_the_worktrees_lease(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checkout = root / "source"
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)
        _ = subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin",
                            "https://example.test/source"], check=True, capture_output=True)
        environment = queue_fixture(root, ssh_source=SSH_LOCAL)
        _ = write_config_fixture(root / "config/mac_test.conf", "mirror_root=~/mirrors\nfloor_sweep_timeout_s=0.2\n")
        shim = root / ".claude/scripts/lib/py"
        shim.parent.mkdir(parents=True)
        _ = shim.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
        shim.chmod(0o755)
        command = self.command(checkout, "run")[:-3]
        command[command.index("--cwd") + 1] = str(checkout)
        command.append("pwd")
        with sweep.mac_floor_mirror_leases({root / "mirrors/source"}) as acquired:
            self.assertTrue(acquired)
            # A fork would inherit the publication hold for the mirror.
            result = subprocess.run(command, env=environment, capture_output=True, text=True,
                                    timeout=TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(str(checkout.resolve()), result.stdout.splitlines())
        self.assertNotIn("the Mac floor sweep", result.stderr)

    def test_every_run_returns_the_placement_and_keeps_the_mac_status(self) -> None:
        cases = ((0, False, False), (23, False, False), (125, False, False), (2, True, False), (0, False, True), (2, True, True))
        for kind in ("shot", "install", "probe", "run"):
            for status, queue_refuses, return_fails in cases:
                with (self.subTest(kind=kind, status=status, queue_refuses=queue_refuses, return_fails=return_fails),
                      tempfile.TemporaryDirectory() as temporary):
                    # One child run keeps the command line path; the other cases run the same main in this process.
                    child = (kind, status, queue_refuses, return_fails) == ("shot", 0, False, False)
                    self.check_returned_placement(Path(temporary), kind, status, queue_refuses, return_fails, child=child)

    def check_returned_placement(self, root: Path, kind: str, status: int, queue_refuses: bool, return_fails: bool,
                                 *, child: bool) -> None:
        environment = {**queue_fixture(root), "FAKE_MAC_STATUS": str(status),
                       "FAKE_QUEUE_REFUSE": "1" if queue_refuses else "0", "FAKE_RETURN_FAIL": "1" if return_fails else "0"}
        command = self.command(root, kind)
        result = (subprocess.run(command, capture_output=True, text=True, env=environment, timeout=TEST_HANG_GUARD_SECS)
                  if child else run_in_process(command, environment))
        self.assertEqual(result.returncode, status or (1 if return_fails else 0), result.stdout + result.stderr)
        events = self.events(root)
        # A Mac placement has no local grant, so each run returns it with a cancel.
        self.assertEqual([event[0] for event in events], ["place-step", "cancel-placement"])
        placed, released = events
        self.assertIn("--once", placed)
        self.assertIn("--wait-events", placed)
        # The step needs macOS and names no machine; the queue picks the macOS target (List 2602).
        self.assertEqual(placed[placed.index("--needs") + 1], "macos")
        self.assertNotIn("--target", placed)
        self.assertEqual(placed[placed.index("--kind") + 1], kind)
        self.assertEqual(released[released.index("--episode") + 1], placed[placed.index("--episode") + 1])
        self.assertEqual(released[released.index("--pid") + 1], placed[placed.index("--pid") + 1])
        # No receipt outlives its run, a refused return included.
        self.assertEqual(list((root / mac_queue_run.RECEIPTS).iterdir()), [])
        if return_fails:
            self.assertIn("the placement was not returned", result.stderr)
        if queue_refuses:
            self.assertEqual(released[released.index("--reason") + 1], "the Mac run did not start")
            self.assertFalse((root / "remote").exists())
        else:
            self.assertEqual(released[released.index("--reason") + 1], f"the Mac run ended with status {status}")
            remote = shlex.split((root / "remote").read_text())
            wrapper = shlex.split(remote[2])
            work = shlex.split(wrapper[0].removeprefix("work="))
            self.assertEqual(work[0], "MAC_PLACEMENT=" + placed[placed.index("--episode") + 1] + "/attempt")
            self.assertEqual(work[1:3], ["/bin/zsh", "-c"])
            self.assertEqual(shlex.split(work[3])[-4:], ["/Mac scratch/checkout", *self.command(root)[-3:]])
            self.assertEqual(result.stdout.splitlines()[-1], f"mac_exit={status}")

    def test_no_wait_returns_the_busy_status_after_one_queue_call(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = {**queue_fixture(root), "FAKE_QUEUE_BUSY": "1"}
            command = self.command(root, "run")
            command.insert(command.index("--"), "--no-wait")
            result = run_in_process(command, environment)
            self.assertEqual(result.returncode, mac_queue_run.MAC_BUSY_STATUS, result.stdout + result.stderr)
            self.assertEqual([event[0] for event in self.events(root)], ["place-step", "cancel-placement"])
            self.assertFalse((root / "remote").exists())

    def test_run_retries_the_busy_status_when_it_can_wait(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = {**queue_fixture(root), "FAKE_QUEUE_BUSY": "1"}

            def allow_placement(_step: str) -> None:
                self.assertEqual([event[0] for event in self.events(root)], ["place-step"])
                self.assertFalse((root / "remote").exists())
                del os.environ["FAKE_QUEUE_BUSY"]

            with (mock.patch.dict(os.environ, environment, clear=True),
                  mock.patch.object(mac_queue_run, "wait_for_change", side_effect=allow_placement) as wait,
                  redirect_stdout(io.StringIO()) as output):
                self.assertEqual(mac_queue_run.main(self.command(root, "run")[3:]), 0)

            wait.assert_called_once()
            self.assertEqual(output.getvalue().splitlines(), ["waiting for the Mac", "Mac output", "mac_exit=0"])
            self.assertEqual([event[0] for event in self.events(root)],
                             ["place-step", "place-step", "cancel-placement"])
            self.assertTrue((root / "remote").is_file())

    def test_caller_watch_must_be_ready_before_placement(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = queue_fixture(root)
            reader, writer = os.pipe()
            os.close(writer)
            try:
                with launch_process(self.command_with_caller_pipe(root), env=environment, stdin=reader, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True) as queue:
                    output, errors = queue.communicate(timeout=TEST_HANG_GUARD_SECS)
            finally:
                os.close(reader)
            self.assertEqual(queue.returncode, 2, output + errors)
            self.assertIn("caller watch did not start", errors)
            self.assertFalse((root / "events").exists())

    def test_caller_watch_ends_a_watcher_without_a_complete_ready_line(self) -> None:
        for output in (b"", b"rea"):
            with self.subTest(output=output), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment = queue_fixture(root)
                _ = write_config_fixture(root / "config/mac_gate.conf", "placement_check_timeout_seconds=1\n")
                watcher = root / "watcher.py"
                _ = watcher.write_text(f"import os, sys\nos.write(1, {output!r})\nos.read(int(sys.argv[2]), 1)\n")
                queue_program = """\
import sys
from scripts.mac_test import mac_queue_run
mac_queue_run.__file__ = sys.argv[1]
raise SystemExit(mac_queue_run.main(sys.argv[2:]))
"""
                reader, writer = os.pipe()
                try:
                    command = [sys.executable, "-c", queue_program, str(watcher), "--caller-fd", str(reader),
                               *self.command(root)[3:]]
                    # The watcher holds stderr open until it ends. Keep its caller pipe open.
                    result = managed_run(command, env=environment, pass_fds=(reader,), timeout=TEST_HANG_GUARD_SECS)
                finally:
                    os.close(reader)
                    os.close(writer)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(result.stderr, "mac queue: the Mac queue caller watch did not start\n")
                self.assertFalse((root / "events").exists())

    def test_a_caller_watch_failure_after_ready_stops_the_queue_group(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = {**queue_fixture(root), "FAKE_SSH_HOLD": "1"}
            reader, writer = os.pipe()
            try:
                with os.fdopen(writer, "wb") as caller:
                    command = [sys.executable, str(queue_with_ready_event(root)), "--caller-fd", str(reader),
                               *self.command(root)[3:]]
                    queue = self.enterContext(launch_process(command, env=environment, pass_fds=(reader,),
                                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
                    assert queue.stdout is not None and queue.stderr is not None
                    queue_output = cast(TextIO, queue.stdout)
                    try:
                        with queue_output, queue.stderr:
                            self.assertTrue(select.select([queue_output], [], [], TEST_HANG_GUARD_SECS)[0])
                            self.assertEqual(queue_output.readline().strip(), "Mac command started")
                            processes = subprocess.check_output(["ps", "-axo", "pid=,ppid=,args="], text=True,
                                                                timeout=TEST_HANG_GUARD_SECS)
                            watchers: list[int] = []
                            for line in processes.splitlines():
                                fields = line.split(maxsplit=2)
                                if len(fields) == 3 and fields[1] == str(queue.pid) and " watch-caller " in fields[2]:
                                    watchers.append(int(fields[0]))
                            self.assertEqual(len(watchers), 1)
                            if sys.platform == "linux":
                                signal_descendant(watchers[0], signal.SIGKILL)
                            else:
                                os.kill(watchers[0], signal.SIGKILL)
                            output, errors = queue.communicate(timeout=10)
                    finally:
                        end_queue_fixture(queue, caller)
                self.assertEqual(queue.returncode, -signal.SIGTERM, output + errors)
                self.assertIn("caller watch ended unexpectedly", errors)
                self.assertEqual([event[0] for event in self.events(root)], ["place-step", "cancel-placement"])
                self.assertIn("signal_group TERM", (root / "stop").read_text())
            finally:
                os.close(reader)

    def test_caller_watch_accepts_ready_after_the_termination_grace(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = queue_fixture(root)
            grace = conf.read(root / "config/mac_gate.conf").number("terminate_grace_seconds")
            watcher = root / "watcher.py"
            _ = watcher.write_text(
                """\
import os, sys
print('watcher started', file=sys.stderr, flush=True)
assert os.read(int(sys.argv[2]), 1) == b'x'
print('ready', flush=True)
assert os.read(int(sys.argv[3]), 1) == b''
""")
            queue_program = """\
import sys
from scripts.mac_test import mac_queue_run
mac_queue_run.__file__ = sys.argv[1]
with mac_queue_run.caller_watch(int(sys.argv[2])):
    print('queue ready', flush=True)
"""
            reader, writer = os.pipe()
            try:
                with launch_process([sys.executable, "-c", queue_program, str(watcher), str(reader)],
                                    env=environment, pass_fds=(reader,),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as queue:
                    try:
                        assert queue.stderr is not None
                        self.assertTrue(select.select([queue.stderr], [], [], TEST_HANG_GUARD_SECS)[0])
                        self.assertEqual(queue.stderr.readline(), "watcher started\n")
                        with self.assertRaises(subprocess.TimeoutExpired):
                            _ = queue.wait(timeout=2 * grace)
                        self.assertEqual(os.write(writer, b"x"), 1)
                        output, errors = queue.communicate(timeout=TEST_HANG_GUARD_SECS)
                        self.assertEqual(queue.returncode, 0, errors)
                        self.assertEqual(output, "queue ready\n")
                    finally:
                        if queue.poll() is None:
                            queue.kill()
            finally:
                os.close(reader)
                os.close(writer)

    def test_ended_run_uses_the_installed_script_with_an_old_or_missing_callback(self) -> None:
        for old_exists in (False, True):
            with self.subTest(old_exists=old_exists), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment = queue_fixture(root)
                stale = root / mac_queue_run.RUNS / "stale"
                stale.mkdir(parents=True)
                (stale / "lock").touch()
                receipt = root / mac_queue_run.RECEIPTS / "stale.json"
                receipt.parent.mkdir(parents=True)
                _ = receipt.write_text("{}")
                old = root / "old worktree/mac_run.sh"
                if old_exists:
                    old.parent.mkdir()
                    write_stdlib_tool(old, "raise SystemExit('The queue used the old callback')\n")
                installed = root / ".claude" / mac_queue_run.MAC_RUN_SCRIPT
                installed.parent.mkdir(parents=True)
                write_stdlib_tool(installed, "import os, sys\nprint(os.environ['MAC_QUEUE_HOST'], *sys.argv[1:])\n")
                attempt = root / "mac-run-fixture"
                _ = (stale / "run.json").write_text(json.dumps({"lifecycle_script": str(old),
                    "arguments": [str(attempt), "1"], "host": "saved-mac"}))
                result = run_in_child(self.command(root, "run"), environment)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"saved-mac cleanup {stale / 'argv.json'} {attempt} 1", result.stdout)
                self.assertNotIn("cleanup of an ended run failed", result.stderr)
                self.assertFalse(stale.exists())
                self.assertFalse(receipt.exists())
                self.assertEqual([event[0] for event in self.events(root)], ["place-step", "cancel-placement"])

    def test_failed_cleanup_leaves_the_record_for_the_next_run(self) -> None:
        lifecycle = """
import json, os, sys
from pathlib import Path
phase, argv_file, *command = sys.argv[1:]
if phase == 'prepare':
    Path(argv_file).write_text(json.dumps(command))
else:
    with (Path(os.environ['FAKE_QUEUE_STATE']) / 'cleanup_calls').open('a') as out:
        print(sys.argv[0], phase, argv_file, file=out)
    raise SystemExit(int(os.environ.get('FAKE_CLEANUP_STATUS', '0')))
"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = queue_fixture(root)
            callback = root / "lifecycle_callback"
            write_stdlib_tool(callback, lifecycle)
            command = self.command(root, "run")
            command[command.index("--"):command.index("--")] = ["--lifecycle-script", str(callback)]
            result = run_in_child(command, {**environment, "FAKE_CLEANUP_STATUS": "19"})
            self.assertEqual(result.returncode, 19, result.stdout + result.stderr)
            (saved,) = (root / mac_queue_run.RUNS).glob("*/run.json")
            recovered = run_in_child(self.command(root, "run"), environment)
            self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
            called = str(saved.with_name("argv.json"))
            self.assertEqual((root / "cleanup_calls").read_text().splitlines(),
                             [f"{callback} cleanup {called}", f"{callback} cleanup {called}"])
            self.assertFalse(saved.exists())

    def test_each_worker_action_starts_through_the_script_without_the_queue_client(self) -> None:
        """Each worker keeps its mac_queue_run.py command line and loads no queue client module."""
        start = [sys.executable, "-X", "importtime", str(Path(mac_queue_run.__file__).resolve())]
        client = re.compile(r"\| +scripts\.(?:mac_test\.mac_test|mac_test\.claim_state|build_queue\.admission_wire)$",
                            re.MULTILINE)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "checkout").mkdir()
            episode = "0" * 31 + "1"
            environment = {**os.environ, **private_copy_config(root).environment,
                           "SCRATCH_ROOT": str(root / "scratch"), "HOME": str(root),
                           "MAC_PLACEMENT": f"{episode}/fixture", build_folders.COPY_KEEP_ENV: str(root / "copy.keep"),
                           "COPIES_COMMAND_LEASE_FDS": ""}
            imports: dict[str, str] = {}

            copied = subprocess.run([*start, "smoke-copy", sys.executable, "-c", "raise SystemExit(3)"],
                                    env=environment, capture_output=True, text=True, check=False)
            self.assertEqual(copied.returncode, 0, copied.stderr)
            self.assertEqual((root / "scratch" / f"mac-smoke-{episode}" / "status").read_text(), "3\n")
            imports["smoke-copy"] = copied.stderr

            status = subprocess.run([*start, "smoke-status", episode], env=environment, capture_output=True,
                                    text=True, check=False)
            self.assertEqual((status.returncode, status.stdout), (0, "mac_smoke_status=3\n"), status.stderr)
            self.assertFalse((root / "scratch" / f"mac-smoke-{episode}").exists())
            imports["smoke-status"] = status.stderr

            with tempfile.TemporaryFile("w+") as errors, subprocess.Popen(
                    [*start, "smoke-work", "print work-output", "true"], cwd=root / "checkout", env=environment,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, text=True) as worker:
                assert worker.stdin is not None and worker.stdout is not None
                lines: list[str] = []
                for line in cast(TextIO, worker.stdout):
                    lines.append(line)
                    if line == f"mac_smoke_ready={episode}\n":
                        # The newline releases the copy, as the SSH caller does.
                        _ = worker.stdin.write("\n")
                        worker.stdin.close()
                self.assertEqual(worker.wait(timeout=TEST_HANG_GUARD_SECS), 0)
                self.assertIn("work-output\n", lines)
                _ = errors.seek(0)
                imports["smoke-work"] = errors.read()

            caller, caller_end = os.pipe()
            queue, queue_end = os.pipe()
            with subprocess.Popen([*start, "watch-caller", str(caller), str(queue)], pass_fds=(caller, queue),
                                  env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True) as watcher:
                os.close(caller)
                os.close(queue)
                assert watcher.stdout is not None
                self.assertEqual(watcher.stdout.readline(), "ready\n")
                os.close(queue_end)
                _, watched = watcher.communicate(timeout=TEST_HANG_GUARD_SECS)
                os.close(caller_end)
                self.assertEqual(watcher.returncode, 0, watched)
                imports["watch-caller"] = watched

        for action, loaded in imports.items():
            with self.subTest(action=action):
                self.assertIn("scripts.mac_test.mac_queue_worker", loaded)
                self.assertEqual(client.findall(loaded), [])

    def smoke_fixture(self, root: Path, work: str) -> tuple[dict[str, str], list[str]]:
        environment = queue_fixture(root, python_stub("""
import json, os, shlex, signal, subprocess, sys
from pathlib import Path
root = Path(os.environ["FAKE_QUEUE_STATE"])
command = shlex.split(sys.argv[-1])
if " smoke-status " in command[-1]:
    assert (root / "input_closed").exists(), "Status read before the first SSH call ended"
    (root / "status-read").touch()
    if os.environ.get("FAKE_STATUS_STALL") == "1":
        signal.alarm(3)
        with (root / "status-gate").open("rb"):
            raise AssertionError("The status gate opened")
    _, _, _, action, episode = shlex.split(command[-1])
    subprocess.run([sys.executable, os.environ["SMOKE_WORKER"], action, episode], check=False)
    raise SystemExit(0)
(root / "smoke-ssh.json").write_text(json.dumps(sys.argv[1:]))
drop = os.environ.get("FAKE_SMOKE_DROP")
if drop:
    with subprocess.Popen(command, cwd=root / "checkout", stdin=subprocess.PIPE, stdout=subprocess.PIPE) as worker:
        if drop == "ready":
            for line in worker.stdout:
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
                if line.startswith(b"mac_smoke_ready="):
                    break
            else:
                raise AssertionError("The worker did not report readiness")
        else:
            assert worker.stdout.readline() == b"work-ready" + bytes([10])
        worker.stdin.close()
        worker.stdin = None
        worker.communicate()
    if drop == "ready":
        (root / "input_closed").touch()
        raise SystemExit(255)
else:
    subprocess.run(command, cwd=root / "checkout", check=False)
    for status in Path(os.environ["SCRATCH_ROOT"]).glob("mac-smoke-*/status"):
        if os.environ.get("FAKE_SMOKE_FILE") == "missing":
            status.unlink()
        elif os.environ.get("FAKE_SMOKE_FILE") == "malformed":
            status.write_text("256" + chr(10))
(root / "input_closed").touch()
raise SystemExit(0)
"""))
        (root / "checkout").mkdir()
        write_stdlib_tool(root / "copies.py", """
import os, subprocess, sys
from pathlib import Path
root = Path(os.environ["FAKE_QUEUE_STATE"])
status = subprocess.run(sys.argv[1:], check=False).returncode
(root / "worker-exit").write_text(str(status))
episode = os.environ["MAC_PLACEMENT"].split("/")[0]
path = Path(os.environ["SCRATCH_ROOT"]) / f"mac-smoke-{episode}" / "status"
if path.exists():
    (root / "early-status").write_text(path.read_text())
raise SystemExit(int(os.environ.get("FAKE_SMOKE_LEASE_STATUS", status)))
""")
        environment.update(COPIES_KEEP_FILE=str(root / "copy.keep"), SCRATCH_ROOT=str(root / "scratch"),
                           SMOKE_WORKER=str(Path(mac_queue_run.__file__).resolve()), FAKE_SMOKE_WORK=work)
        callback = root / "mac_run.sh"
        write_stdlib_tool(callback, """
import json, os, sys
from pathlib import Path
root = Path(os.environ["FAKE_QUEUE_STATE"])
phase, argv_file = sys.argv[1:3]
if phase == "prepare":
    cleanup = 'touch "$FAKE_QUEUE_STATE/remote_cleanup"; exit "${FAKE_MAC_STATUS:-0}"'
    runner = [sys.executable, os.environ["SMOKE_WORKER"]]
    Path(argv_file).write_text(json.dumps([
        *runner, "smoke-copy", str(root / "copies.py"),
        *runner, "smoke-work", os.environ["FAKE_SMOKE_WORK"], cleanup,
    ]))
else:
    assert (root / "remote_cleanup").exists(), "Local cleanup started before remote cleanup"
    if not os.environ.get("FAKE_SMOKE_DROP"):
        assert not (root / "input_closed").exists(), "SSH closed before local cleanup"
    (root / "cleanup").touch()
""")
        command = self.command(root, "run")
        command[command.index("--"):command.index("--")] = ["--lifecycle-script", str(callback)]
        return environment, command

    def test_smoke_cleanup_runs_before_ssh_input_closes(self) -> None:
        for status in (0, 4):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment, command = self.smoke_fixture(root, "true")
                result = run_in_process(command, {**environment, "FAKE_MAC_STATUS": str(status)})
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertTrue((root / "cleanup").exists())
                self.assertTrue((root / "input_closed").exists())
                self.assertEqual(list((root / "scratch").iterdir()), [])

    def test_smoke_uses_the_remote_status_when_tailscale_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment, command = self.smoke_fixture(root, "print mac_exit=0; exit 7")
            result = run_in_process(command, environment)
            self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
            self.assertIn("mac_exit=0", result.stdout.splitlines())
            self.assertTrue((root / "status-read").exists())
            ssh_arguments = cast(list[str], json.loads((root / "smoke-ssh.json").read_text()))
            with mock.patch.dict(os.environ, environment, clear=True):
                options = eligibility.mac_ssh_options()
            self.assertEqual(ssh_arguments[:-1], [*options, "fake-mac"])
            remote_command = shlex.split(ssh_arguments[-1])
            self.assertEqual(remote_command[:-1], ["/bin/zsh", "-f", "-c"])
            self.assertIn("smoke-copy", shlex.split(remote_command[-1]))
            self.assertIn("smoke-work", shlex.split(remote_command[-1]))
            self.assertTrue(all("MAC_SMOKE_COOKIE" not in argument for argument in ssh_arguments))
            self.assertEqual([event[0] for event in self.events(root)], ["place-step", "cancel-placement"])

    def test_smoke_rejects_missing_or_malformed_status(self) -> None:
        for status in ("missing", "malformed"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment, command = self.smoke_fixture(root, "true")
                result = run_in_process(command, {**environment, "FAKE_SMOKE_FILE": status})
                self.assertEqual(result.returncode, 255, result.stdout + result.stderr)
                self.assertIn("no valid final status", result.stderr)
                self.assertTrue((root / "status-read").exists())
                self.assertEqual([event[0] for event in self.events(root)], ["place-step"])
                self.assertEqual(len(list((root / mac_queue_run.RUNS).glob("*/run.json"))), 1)

    def test_smoke_rejects_a_disconnect_before_status(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gate = root / "gate"
            os.mkfifo(gate)
            environment, command = self.smoke_fixture(root, "print work-ready; cat " + shlex.quote(str(gate)))
            result = run_in_process(command, {**environment, "FAKE_SMOKE_DROP": "1"})
            self.assertEqual(result.returncode, 255, result.stdout + result.stderr)
            self.assertIn("the ready line is missing", result.stderr)
            self.assertTrue((root / "remote_cleanup").exists())
            self.assertFalse((root / "cleanup").exists())
            self.assertFalse((root / "status-read").exists())
            placed, = self.events(root)
            self.assertEqual(placed[0], "place-step")
            self.assertEqual(len(list((root / mac_queue_run.RUNS).glob("*/run.json"))), 1)
            episode = placed[placed.index("--episode") + 1]
            scratch_root = Path(environment["SCRATCH_ROOT"])
            folder = scratch_root / f"mac-smoke-{episode}"
            status_file = folder / "status"
            self.assertTrue(status_file.is_file(), "The status is missing from the scratch folder")
            self.assertEqual(status_file.read_text(), "1\n")
            proc = root / "proc"
            proc.mkdir()
            sessions = root / "sessions"
            sessions.mkdir()
            environment["NOTIFIER_SESSIONS_DIR"] = str(sessions)
            _ = Path(environment["STAFF_FILE"]).write_text(staff.StaffSnapshot(()).encode())
            plan = removal_guard.RemovalList(removal_guard.Tool.TEMPORARY)
            with mock.patch.dict(os.environ, environment, clear=True):
                now = time.time()
                self.assertIsInstance(scratch.record_lifetime(folder, now), scratch.Live)
                self.assertTrue(scratch.is_throwaway(folder))
                expiry = now + conf.read("scratch").whole("default_life_seconds")
                roots = tmp_sweep.Roots((), (), (), scratch=(str(scratch_root),))
                sweep = tmp_sweep.sweep(False, roots, expiry, str(proc), plan=plan)
            self.assertIn(folder, plan.rows, sweep)
            self.assertEqual(plan.rows[folder].fingerprint, "")
            self.assertEqual(status_file.read_text(), "1\n")

    def test_smoke_disconnect_after_ready_does_not_publish_success(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment, command = self.smoke_fixture(root, "true")
            result = run_in_process(command, {**environment, "FAKE_SMOKE_DROP": "ready"})
            self.assertEqual(result.returncode, 255, result.stdout + result.stderr)
            self.assertTrue((root / "remote_cleanup").exists())
            self.assertFalse((root / "status-read").exists())
            self.assertEqual((root / "worker-exit").read_text(), "1")
            placed, = self.events(root)
            self.assertEqual(placed[0], "place-step")
            episode = placed[placed.index("--episode") + 1]
            status_file = root / "scratch" / f"mac-smoke-{episode}" / "status"
            self.assertTrue(not status_file.exists() or status_file.read_text() != "0\n")

    def test_smoke_reports_a_failed_copy_lease_close(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment, command = self.smoke_fixture(root, "true")
            result = run_in_process(command, {**environment, "FAKE_SMOKE_LEASE_STATUS": "19"})
            self.assertEqual(result.returncode, 19, result.stdout + result.stderr)
            self.assertEqual((root / "worker-exit").read_text(), "0")
            self.assertFalse((root / "early-status").exists())
            self.assertTrue((root / "status-read").exists())
            self.assertEqual([event[0] for event in self.events(root)], ["place-step", "cancel-placement"])

    def test_smoke_status_read_uses_the_probe_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment, command = self.smoke_fixture(root, "true")
            _ = write_config_fixture(root / "config/mac_test.conf", "probe_timeout_s=0.5\n")
            os.mkfifo(root / "status-gate")
            result = run_in_process(command, {**environment, "FAKE_STATUS_STALL": "1"})
            self.assertEqual(result.returncode, 255, result.stdout + result.stderr)
            self.assertIn("status read timed out after 0.5 seconds", result.stderr)
            self.assertTrue((root / "status-read").exists())
            self.assertEqual([event[0] for event in self.events(root)], ["place-step"])

    def test_smoke_release_timeout_closes_the_lease_with_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment, _ = self.smoke_fixture(root, "true")
            _ = write_config_fixture(root / "config/production.conf", "mac_run_status_grace_seconds=1\n")
            episode = "73b79143c2c846a18d3bdb66b5dd15a0"
            environment["MAC_PLACEMENT"] = episode + "/attempt"
            runner = [sys.executable, environment["SMOKE_WORKER"]]
            with subprocess.Popen(
                [*runner, "smoke-copy", str(root / "copies.py"), *runner, "smoke-work", "true", "true"],
                cwd=root / "checkout", env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            ) as process:
                assert process.stdin is not None and process.stdout is not None
                output = cast(BinaryIO, process.stdout)
                try:
                    self.assertTrue(select.select([output], [], [], TEST_HANG_GUARD_SECS)[0])
                    self.assertEqual(output.readline(), b"\n")
                    self.assertEqual(output.readline(), f"mac_smoke_ready={episode}\n".encode())
                    try:
                        self.assertEqual(process.wait(timeout=5), 0)
                    except subprocess.TimeoutExpired:
                        self.fail("The copy lease stayed open after the release deadline")
                    self.assertIn(b"copy release timed out after 1s", output.read())
                    self.assertEqual((root / "worker-exit").read_text(), "1")
                    self.assertEqual((root / "scratch" / f"mac-smoke-{episode}" / "status").read_text(), "1\n")
                finally:
                    process.stdin.close()

    def test_ended_smoke_retires_the_legacy_scratch_record_after_cleanup(self) -> None:
        self.check_legacy_scratch_cleanup(clear=True)

    def test_ended_smoke_keeps_the_legacy_scratch_record_when_cleanup_fails(self) -> None:
        self.check_legacy_scratch_cleanup(clear=False)

    def test_ended_smoke_lists_the_legacy_task_without_a_checkout(self) -> None:
        self.check_legacy_scratch_cleanup(clear=False, checkout_known=False)

    def check_legacy_scratch_cleanup(self, *, clear: bool, checkout_known: bool = True) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = queue_fixture(root, SSH.replace(SSH_REMOTE_LINE, """case $last in *stop-checkout*)
    printf '%s' "$host" > "$root/legacy-host"
    /bin/zsh -c "$last"
    exit 0;;
esac
""" + SSH_REMOTE_LINE))
            directory = root / mac_queue_run.RUNS / "legacy"
            directory.mkdir(parents=True)
            (directory / "lock").touch()
            state = directory / "argv.json.state"
            bundle = root / "legacy bundle"
            bundle.touch()
            checkout = str(root / "old checkout") if checkout_known else ""
            task = "gate:mac-run-fixture"
            old_state = f"clone={shlex.quote(str(checkout))}\nclone_task={task}\nbundle={shlex.quote(str(bundle))}\n"
            _ = state.write_text(old_state)
            receipt = root / mac_queue_run.RECEIPTS / "legacy.json"
            receipt.parent.mkdir(parents=True)
            receipt.touch()
            record = directory / "run.json"
            _ = record.write_text(json.dumps({"lifecycle_script": "missing/mac_run.sh",
                                             "arguments": [], "host": "saved-mac"}))
            installed = root / ".claude" / mac_queue_run.MAC_RUN_SCRIPT
            installed.parent.mkdir(parents=True)
            _ = shutil.copy2(Path(__file__).resolve().parents[2] / mac_queue_run.MAC_RUN_SCRIPT, installed)
            py = installed.parents[1] / "lib/py"
            py.parent.mkdir()
            write_stdlib_tool(py, """
import json, os, sys
from pathlib import Path
if sys.argv[1] == "-c":
    # The SSH option loader of mac_run.sh.
    print("-o\\nBatchMode=yes")
    sys.exit(0)
root = Path(os.environ["FAKE_QUEUE_STATE"])
with (root / "legacy-actions").open("a") as stream:
    print(json.dumps([Path(sys.argv[1]).name, *sys.argv[2:]]), file=stream)
if sys.argv[2] == "stop-checkout":
    print("hana-instances: checkout clear")
    sys.exit(int(os.environ["FAKE_STOP_CHECKOUT_STATUS"]))
""")
            result = run_in_child(self.command(root), {**environment, "FAKE_STOP_CHECKOUT_STATUS": str(int(not clear))})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(record.exists(), not clear, result.stdout + result.stderr)
            self.assertEqual(receipt.exists(), not clear)
            self.assertEqual(bundle.exists(), not clear)
            if not checkout_known:
                self.assertEqual(state.read_text(), old_state)
                self.assertIn(f"kept for a manual removal list: {state} (scratch, task {task} has no checkout path)",
                              result.stderr)
                self.assertFalse((root / "legacy-host").exists())
                self.assertFalse((root / "legacy-actions").exists())
                return
            self.assertTrue((root / "legacy-host").exists(), result.stdout + result.stderr)
            self.assertEqual((root / "legacy-host").read_text(), "saved-mac")
            actions = [cast(list[str], json.loads(line)) for line in (root / "legacy-actions").read_text().splitlines()]
            expected = [["hana_instances.py", "stop-checkout", str(checkout)]]
            if clear:
                expected.extend([
                    ["scratch.py", "end", "--task", task],
                    ["copies.py", "unregister-remote", "--host", "localhost", "--path", str(checkout)],
                    ["copies.py", "unregister-remote", "--host", "saved-mac", "--path", str(checkout)],
                ])
            else:
                self.assertEqual(state.read_text(), old_state)
                self.assertIn("scratch cleanup unconfirmed", result.stderr)
            self.assertEqual(actions, expected)

    def test_smoke_worker_checks_outside_the_copy_and_requires_explicit_release(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout = root / "checkout"
            checkout.mkdir()
            keep = root / "1.keep"
            cleanup_record = root / "cleanup"
            source = Path(mac_queue_run.__file__).resolve()
            episode = "73b79143c2c846a18d3bdb66b5dd15a0"
            status_file = root / "scratch" / f"mac-smoke-{episode}" / "status"
            status_file.parent.mkdir(parents=True)
            check_stdin = shlex.join([sys.executable, "-c",
                "import os; assert os.path.samestat(os.fstat(0), os.stat(os.devnull))"])
            for disconnected in (False, True):
                with self.subTest(disconnected=disconnected):
                    cleanup_record.unlink(missing_ok=True)
                    _ = status_file.write_text("1\n")
                    fifo = root / "gate"
                    fifo.unlink(missing_ok=True)
                    if disconnected:
                        os.mkfifo(fifo)
                    work = check_stdin + " && print -r -- work-ready"
                    if disconnected:
                        work += "; cat " + shlex.quote(str(fifo))
                    cleanup = (check_stdin + ' && print -rl -- "$PWD" "$1" > "$CLEANUP_RECORD"'
                               + ' && rm -- "$COPIES_KEEP_FILE" "$MAC_SMOKE_LAUNCH_TOKEN"')
                    runner = [sys.executable, str(source)]
                    with subprocess.Popen(
                        [*runner, "smoke-copy", *runner, "smoke-work", work, cleanup],
                        cwd=checkout, env={**os.environ, **config_environment(root / "config"),
                                           "HOME": str(root), "SCRATCH_ROOT": str(root / "scratch"),
                                           "COPIES_COMMAND_LEASE_FDS": "",
                                           "MAC_PLACEMENT": episode + "/attempt",
                                           "COPIES_KEEP_FILE": str(keep), "CLEANUP_RECORD": str(cleanup_record)},
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    ) as process:
                        assert process.stdin is not None and process.stdout is not None
                        try:
                            self.assertTrue(select.select([process.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                            self.assertEqual(process.stdout.readline(), b"work-ready\n")
                            self.assertFalse(status_file.exists())
                            if not disconnected:
                                self.assertEqual(process.stdout.readline(), b"\n")
                                self.assertEqual(process.stdout.readline(), f"mac_smoke_ready={episode}\n".encode())
                                self.assertIsNone(process.poll())
                                self.assertTrue(cleanup_record.exists())
                                self.assertFalse(status_file.exists())
                                _ = process.stdin.write(b"\n")
                            else:
                                self.assertTrue(keep.exists())
                                self.assertFalse(cleanup_record.exists())
                            process.stdin.close()
                            self.assertEqual(process.wait(timeout=TEST_HANG_GUARD_SECS), 0)
                        finally:
                            if process.poll() is None:
                                process.kill()
                                _ = process.wait(timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(cleanup_record.read_text().splitlines(), [str(root), str(checkout)])
                    self.assertFalse(keep.exists())
                    self.assertEqual(status_file.read_text(), f"{int(disconnected)}\n")

    def test_ended_run_recovery_waits_for_slow_cleanup_and_retains_stalled_records(self) -> None:
        for link_lost in (True, False):
            with self.subTest(link_lost=link_lost), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment = {**queue_fixture(root), "MAC_LINK_LOST": str(int(link_lost))}
                _ = write_config_fixture(root / "config/mac_gate.conf", "terminate_grace_seconds=0.2\n")
                _ = write_config_fixture(root / "config/mac_test.conf", "probe_timeout_s=0.25\n")
                stale = root / mac_queue_run.RUNS / "stale"
                stale.mkdir(parents=True)
                (stale / "lock").touch()
                record = stale / "run.json"
                _ = record.write_text(json.dumps({"lifecycle_script": "mac_run.sh", "host": "fake-mac",
                                                  "arguments": [str(root / 'mac-run-fixture'), '1']}))
                installed = root / ".claude" / mac_queue_run.MAC_RUN_SCRIPT
                installed.parent.mkdir(parents=True)
                write_stdlib_tool(installed, """\
import os, select

if os.environ['MAC_LINK_LOST'] == '1':
    select.select([], [], [], 0.1)
    raise SystemExit(1)
select.select([], [], [], 0.9)
""")
                with (mock.patch.dict(os.environ, environment, clear=True),
                      redirect_stderr(io.StringIO()) as errors):
                    mac_queue_run.clean_ended_runs(environment)
                self.assertEqual(record.exists(), link_lost)
                if link_lost:
                    self.assertIn("cleanup of an ended run failed (1)", errors.getvalue())

    def test_ended_custom_callback_uses_its_saved_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = queue_fixture(root)
            directory = root / mac_queue_run.RUNS / "ended"
            directory.mkdir(parents=True)
            (directory / "lock").touch()
            callback = root / "custom_callback"
            write_stdlib_tool(callback, "import sys\nprint(*sys.argv[1:])\n")
            _ = (directory / "run.json").write_text(json.dumps({"lifecycle_script": str(callback),
                "arguments": ["fixture-argument"], "host": "fake-mac"}))
            result = run_in_child(self.command(root, "run"), environment)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(f"cleanup {directory / 'argv.json'} fixture-argument", result.stdout)
            self.assertFalse(directory.exists())

    def test_a_signal_ends_the_run_with_its_default_action(self) -> None:
        for waiting, signum in ((False, signal.SIGTERM), (False, signal.SIGHUP), (True, signal.SIGTERM),
                                (False, signal.SIGINT)):
            with self.subTest(waiting=waiting, signum=signum), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment = {**queue_fixture(root), "FAKE_QUEUE_WAIT": "1" if waiting else "0", "FAKE_SSH_HOLD": "1"}
                with launch_process(self.command(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, env=environment) as process:
                    try:
                        if waiting:
                            wait_until((root / "waiting").exists, root, processes=(process,))
                        else:
                            # Wait for the queue to forward SSH's last line before sending the signal.
                            assert process.stdout is not None
                            queue_output = cast(TextIO, process.stdout)
                            self.assertTrue(select.select([queue_output], [], [], TEST_HANG_GUARD_SECS)[0])
                            self.assertEqual(queue_output.readline().strip(), "Mac command started")
                        if waiting:
                            # A signal to the group also ends the queue call that waits.
                            send_process_group(process.pid, signum)
                        else:
                            process.send_signal(signum)
                        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    finally:
                        if process.poll() is None:
                            process.send_group_signal(signal.SIGKILL)
                            _ = process.communicate()
                self.assertEqual(process.returncode, -signum, output + errors)
                events = [event[0] for event in self.events(root)]
                if signum == signal.SIGINT:
                    # Python's own KeyboardInterrupt runs the finally path, which returns the placement.
                    self.assertEqual(events, ["place-step", "cancel-placement"])
                    self.assertEqual(self.events(root)[-1][-1], "the Mac run ended with status 1")
                    self.assertIn("signal_group TERM", (root / "stop").read_text())
                else:
                    # The queue ends the placement when this process ends.
                    self.assertEqual(events, ["place-step"])
                    if not waiting:
                        # The SSH fixture keeps the captured stderr open until it exits.
                        self.assertTrue((root / "input_closed").exists(), errors)
                    # The run's state folder stays until the next run cleans it.
                    runs = root / mac_queue_run.RUNS
                    self.assertEqual(len(list(runs.iterdir())), 1)
                    self.assertEqual(len(list((root / mac_queue_run.RECEIPTS).iterdir())), 1)
                    after = run_in_child(self.command(root), {**environment, "FAKE_SSH_HOLD": "0", "FAKE_QUEUE_WAIT": "0"})
                    self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
                    self.assertEqual(list(runs.iterdir()), [])
                    self.assertEqual(list((root / mac_queue_run.RECEIPTS).iterdir()), [])

    def test_the_mac_work_ends_when_the_ssh_input_closes(self) -> None:
        zsh, setsid = shutil.which("zsh"), shutil.which("setsid")
        if zsh is None or setsid is None:
            self.skipTest("zsh or setsid is not installed")
        for closes in (True, False):
            with self.subTest(closes=closes), tempfile.TemporaryDirectory() as temporary, ExitStack() as cleanup:
                root = Path(temporary)
                lifeline = root / "app-lifeline"
                os.mkfifo(lifeline)
                _ = cleanup.enter_context(lifeline.open("r+b", buffering=0))
                _ = cleanup.callback(lifeline.unlink)
                # The app starts outside the group, as Terminal starts hana on the Mac.
                work = (f"{setsid} -f sh -c 'echo $$ > {root}/app.new; mv {root}/app.new {root}/app; exec cat {lifeline}' </dev/null >/dev/null 2>&1; "
                        + f"while [[ ! -s {root}/app ]]; do sleep 0.05; done; echo started $$; "
                        + ("exec sleep 60" if closes else "exit 7"))
                on_close = (f"kill -0 $(<{root}/work) 2>/dev/null && print alive > {root}/order"
                            + f" || print ended > {root}/order; kill -TERM $(<{root}/app)")
                wrapper = mac_transport.remote_wrapper(work, on_close, 20).replace("/bin/zsh", zsh)
                # Its own session stands in for the SSH session on the Mac.
                with launch_process([zsh, "-c", wrapper], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      text=True) as process:
                    try:
                        assert process.stdout is not None and process.stdin is not None
                        self.assertEqual(process.stdout.readline(), f"mac_group={process.pid}\n")
                        started = cast(str, process.stdout.readline())
                        self.assertRegex(started, r"\Astarted \d+\n\Z")
                        _ = (root / "work").write_text(started.split()[1])
                        app_end = os.pidfd_open(int((root / "app").read_text()))
                        self.addCleanup(os.close, app_end)
                        if closes:
                            work_end = os.pidfd_open(int(started.split()[1]))
                            self.addCleanup(os.close, work_end)
                            process.stdin.close()
                            for end in (work_end, app_end):
                                self.assertEqual(select.select([end], [], [], TEST_HANG_GUARD_SECS)[0], [end])
                            self.assertEqual(process.wait(timeout=TEST_HANG_GUARD_SECS), -signal.SIGTERM)
                            # The group ends first; then the close step stops the app.
                            self.assertEqual((root / "order").read_text(), "ended\n")
                        else:
                            output = cast(str, process.stdout.read())
                            self.assertEqual(process.wait(timeout=TEST_HANG_GUARD_SECS), 0)
                            self.assertEqual(output.splitlines()[-1], "mac_exit=7")
                            # A run that ends by itself leaves the close step to its own cleanup.
                            self.assertFalse((root / "order").exists())
                            self.assertFalse(select.select([app_end], [], [], 0)[0])
                    finally:
                        if process.poll() is None:
                            process.send_group_signal(signal.SIGKILL)
                            _ = process.wait()

    def test_callers_have_no_plain_ssh_build_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _ = (root / "caller.sh").write_text("ssh mac cargo build\n")
            self.assertEqual(len(plain_ssh_builds(root)), 1)
        self.assertEqual(plain_ssh_builds(Path(__file__).resolve().parents[1]), [])

    def test_the_queue_files_set_no_signal_handler(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lines = ("signal.signal(signal.SIGTERM, stop)", "trap cleanup EXIT", "  trap - INT",
                     "TRAPINT() { exit }", "for each in (signal.SIG_IGN,): pass")
            for number, line in enumerate(lines):
                _ = (root / f"case{number}").write_text("# trap is fine in a comment\n" + line + "\n")
            self.assertEqual(len(signal_handlers(root, tuple(f"case{number}" for number in range(len(lines))))), len(lines))
        self.assertEqual(signal_handlers(Path(__file__).resolve().parents[1], NO_HANDLER_FILES), [])


if __name__ == "__main__":
    _ = unittest.main()
