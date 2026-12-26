"""Shared fixtures for offload."""
from __future__ import annotations
from collections.abc import Generator, Sequence
import fcntl
import json
import os
import select
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Thread
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import cast, override
from unittest import mock
from scripts.mac_test import command_capture
from scripts.direct.wait_for_test_state import wait_for_file
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test import claim_state, eligibility, floor_claims, offload
from scripts.build_queue import admission_protocol as wire, admission_records, placement
from scripts.build_queue.admission_test_support import caller_admission
from scripts.lib import build_folders
from scripts.copies.copies_test_support import activate_fixture_receive
from scripts.lib.build_copies_test_support import (
    FixedRegistrationKillPoint, fixed_registration_snapshot, kill_fixed_registration,
)
from scripts.lib.checkout_test_support import copy_runtime
from scripts.lib.helper_tree_test_support import FIXTURE_OWNER
from scripts.mac_test.offload_test_support import CommandEvent, OffloadCommandFixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


RUN_SUBPROCESS = subprocess.run


START_SUBPROCESS = subprocess.Popen


@contextmanager
def fixture_ssh_process(stdout: bytes, stderr: bytes, status: int) -> Generator[mock.Mock]:
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        _ = output.write(stdout)
        _ = errors.write(stderr)
        _ = output.seek(0)
        _ = errors.seek(0)
        yield mock.Mock(stdout=output, stderr=errors, wait=mock.Mock(return_value=status),
                        poll=mock.Mock(return_value=status))


class MacCommandFixture(OffloadCommandFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.environment["CLAUDE_SESSION_NAME"] = FIXTURE_OWNER
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n",
                                 template="build_folders")

    @override
    def start_admission(self) -> None:
        # Let the private queue fixture name its caller.
        for name in (*admission_records.OWNER_VARIABLES, "CLAUDE_SESSION_FOLDER", "BUILDLOG_RUN", "BUILDLOG_STEP_PLAN"):
            _ = self.environment.pop(name, None)
        super().start_admission()

    def install_real_fixed_folder_transport(self, *, hold_receiver: bool = False, delay_cleanup: bool = False) -> None:
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n")
        _ = (self.root / "machines.conf").write_text("aliases=mac\nmac.platform=linux\nmac.hosts=fixture\n")
        home = Path(self.environment["HOME"])
        self.use_build_root(self.root / "build_folders.conf", home / "build")
        with mock.patch.dict(os.environ, self.environment):
            _ = activate_fixture_receive(self.root)
        installed = home / ".claude"
        copy_runtime(installed, configuration=False)
        template = Path("config/build_folders.conf")
        (installed / template.parent).mkdir(exist_ok=True)
        _ = shutil.copy2(Path(__file__).resolve().parents[2] / template, installed / template)
        source = self.repository / "source.txt"
        _ = source.write_text("fixture source\n")
        fixture = self.stub_directory
        workload = fixture / "workload.py"
        self.write_executable(workload, rf"""
import os
from pathlib import Path
checkout = Path(Path({str(fixture / "checkout-path")!r}).read_text())
assert Path({str(self.claim_file)!r}).exists()
assert (checkout / 'source.txt').read_text() == 'fixture source\n'
(checkout / 'report').mkdir()
(checkout / 'report/result.txt').write_text('fixture result\n')
(checkout / 'target/debug/deps').mkdir(parents=True)
(checkout / 'target/.rustc_info.json').write_text('{{}}')
old = checkout / 'target/debug/deps/old-build'
old.write_bytes(b'old' * 32768)
os.utime(old, (1, 1))
(checkout / 'target/debug/deps/recent-build').write_text('recent')
""")
        cleanup_bin = fixture / "cleanup-bin"
        cleanup_bin.mkdir()
        self.write_executable(cleanup_bin / "lsof", 'print("p1")\n')
        replacements = self.root / "legacy-bin"
        replacements.mkdir()
        (replacements / "ssh").symlink_to(self.bin_directory / "command-stub")
        ssh = self.bin_directory / "ssh"
        ssh.unlink()
        self.write_executable(ssh, f"""
import os, shlex, sys
from pathlib import Path
command = sys.argv[-1]
shell = "/bin/bash"
if "hold-offload-folder" in command or "fetch_kib=" in command:
    os.execv(shell, [shell, "-c", command])
if "sweep.sweep_workspace" in command and "~/.claude/scripts/lint/lint " not in command:
    Path({str(fixture / "post-fetch-command")!r}).write_text(command)
    if {delay_cleanup!r}:
        sys.exit(255)
    os.environ["PATH"] = {str(cleanup_bin)!r} + os.pathsep + os.environ["PATH"]
    os.execv(shell, [shell, "-c", command])
if "copies.py mirror-use " in command and "\\ndispatch_status=$?\\n" in command:
    prefix, separator, body = command.partition("~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py mirror-use ")
    mirror, end, suffix = body.rpartition("\\n)\\ndispatch_status=$?\\n")
    words = shlex.split(mirror)
    assert words[-3:-1] == ["sh", "-c"], words
    payload = shlex.split(words[-1])
    reporter = payload.index({offload.MAC_VERDICT_REPORTER!r})
    report = shlex.join([sys.executable, "-B", "-c", *payload[reporter:reporter + 3], "0"])
    cleanup = shlex.join(["printf", "%s\\n", "mac_cleanup=0 32715571 59"])
    words[-1] = " && ".join((shlex.join([sys.executable, {str(workload)!r}]), report, cleanup))
    command = prefix + separator + shlex.join(words) + end + suffix
    os.execv(shell, [shell, "-c", command])
fallback = {str(replacements / "ssh")!r}
os.execv(fallback, [fallback, *sys.argv[1:]])
""")
        rsync = self.bin_directory / "rsync"
        rsync.unlink()
        self.write_executable(rsync, f"""
import fcntl, os, shutil, subprocess, sys
from pathlib import Path
fixture = Path({str(fixture)!r})
(fixture / "rsync-started").touch()
claim = Path({str(self.claim_file)!r})
dispatch = Path.home() / ".local/state/mac-test/dispatch-fences"
arguments = sys.argv[1:]
if arguments == ["--server", "--sender"]:
    record, = dispatch.rglob("*.folder")
    assert os.path.samestat(os.fstat(8), record.with_suffix(".lock").stat())
elif arguments == ["--server", "-rlp", ".", "."]:
    record, = dispatch.rglob("*.folder")
    checkout = Path(record.read_text().strip())
    assert checkout.is_relative_to(Path.home()), checkout
    assert Path.cwd() == checkout
    (fixture / "checkout-path").write_text(str(checkout))
    assert claim.exists()
    if {hold_receiver!r}:
        (fixture / "receiver-started").touch()
        with (fixture / "continue-copy").open() as gate:
            assert gate.readline() == "continue\\n"
        (fixture / "receiver-had-claim").write_text(str(claim.exists()))
    else:
        fences = tuple(dispatch.rglob("*.lock"))
        assert len(fences) == 1, fences
        with fences[0].open() as fence:
            try:
                fcntl.flock(fence, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                sys.exit("source receiver did not hold the dispatch fence")
    shutil.copyfile({str(source)!r}, "source.txt")
elif any(argument.startswith("--rsync-path=") and "mirror-receive" in argument for argument in arguments):
    remote = next(argument.removeprefix("--rsync-path=") for argument in arguments
                  if argument.startswith("--rsync-path=") and "mirror-receive" in argument)
    destination = arguments[-1].split(":", 1)[1]
    receiver_command = remote + " --server -rlp . " + destination
    with subprocess.Popen(["/bin/bash", "-c", receiver_command], start_new_session=True) as receiver:
        sys.exit(receiver.wait())
else:
    for argument in arguments:
        if argument.startswith("--rsync-path="):
            remote = argument.removeprefix("--rsync-path=")
            subprocess.run(["/bin/bash", "-c", remote + " --server --sender"], check=True)
    checkout = Path((fixture / "checkout-path").read_text())
    assert claim.exists()
    assert checkout.with_name(checkout.name + ".keep").exists()
    shutil.copyfile(checkout / "report/result.txt", Path(arguments[-1]) / "result.txt")
""")

    def check_mirror_launch_refusal(self, *, open_file: bool) -> None:
        from scripts.build_queue import admission_service

        self.install_real_fixed_folder_transport()
        admission = caller_admission(self, self.root, self.environment)
        handle = admission.server.handle_request
        reports: list[wire.ExecutionReport] = []

        def record(request: wire.Request,
                   connection: admission_service.Connection | admission_service.NoConnection
                   = admission_service.NO_CONNECTION) -> list[wire.Reply]:
            if isinstance(request, wire.ExecutionReport):
                reports.append(request)
            return handle(request, connection)

        _ = self.enterContext(mock.patch.object(admission.server, "handle_request", side_effect=record))
        ssh = self.bin_directory / "ssh"
        log = self.stub_directory / "refusal-cleanup-command"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            address = cast(tuple[str, int], listener.getsockname())
            listener.listen()
            listener.settimeout(TEST_HANG_GUARD_SECS)
            branch = 'if "copies.py mirror-use " in command and "\\ndispatch_status=$?\\n" in command:\n'
            stub = ssh.read_text()
            self.assertIn(branch, stub)
            gate = (
                'if "select_leftovers()" in command:\n'
                + f"    Path({str(log)!r}).write_text(command)\n"
                + branch
                + "    import socket\n"
                + f"    with socket.create_connection({address!r}, timeout={TEST_HANG_GUARD_SECS}) as barrier:\n"
                + "        assert barrier.recv(1) == b'+'\n"
            )
            self.write_executable(ssh, stub.replace(branch, gate, 1))
            run = self.start_command(direct_placement=True)
            readable, _, _ = select.select([listener, run.status_descriptor], [], [], TEST_HANG_GUARD_SECS)
            if listener not in readable:
                output, _ = run.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.fail(f"The runner did not reach mirror-use.\n{output}")
            ready = listener.accept()[0]
            with ready:
                checkout = Path((self.stub_directory / "checkout-path").read_text())
                program = "import sys\n"
                if open_file:
                    program += "held = open('active', 'w')\n"
                program += "print('ready', flush=True)\nsys.stdin.read(1)\n"
                with START_SUBPROCESS([sys.executable, "-c", program], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, cwd=checkout, text=True) as outsider:
                    assert outsider.stdin is not None and outsider.stdout is not None
                    try:
                        self.assertTrue(select.select([outsider.stdout], [], [], TEST_HANG_GUARD_SECS)[0])
                        self.assertEqual(outsider.stdout.readline(), "ready\n")
                        ready.sendall(b"+")
                        output, _ = run.communicate(timeout=TEST_HANG_GUARD_SECS)
                        self.assertIn("mirror process check", output)
                        self.assertEqual(run.returncode, 75, output)
                        self.assert_wire("declined", "busy")
                        self.assertIn(f"pid {outsider.pid} ", self.wire_result().get("holder", ""))
                        self.assertIsNone(outsider.poll())
                        self.assertFalse((checkout / "report").exists())
                        self.assertTrue(self.claim_file.exists(), output)
                        self.assertTrue(build_folders.copy_keep_file(checkout).exists())
                        report, = reports
                        self.assertEqual(report.outcome, placement.AttemptCancelled("busy"))
                        self.assertIsInstance(report.path, placement.DispatchPathSettled)
                        if open_file:
                            self.assertIn("written file", self.wire_result().get("holder", ""))
                        self.assertFalse(log.exists(), log.read_text() if log.exists() else output)
                    finally:
                        outsider.stdin.close()

    def assert_offload_refuses_killed_registration(self, point: FixedRegistrationKillPoint) -> None:
        self.install_real_fixed_folder_transport()
        home = Path(self.environment["HOME"])
        source = self.repository
        folder = self.build_root / "hana/mac"
        revision = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
        kill_fixed_registration(source, folder, revision, {**os.environ, **self.environment}, point)
        records = home / ".local/state/mac-test/dispatch-fences"
        smoke = home / ".local/state/mac-queue/smoke-folders"
        attempt = source / ".git/mac-linux-folder.retry"
        before = fixed_registration_snapshot(self.build_root, source, records, smoke, attempt)

        result = self.command(call_id="fixed-holder-killed", subprocess_cli=True)

        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"  registration start mark: {build_folders.lease_path(folder)}", result.stdout)
        self.assertFalse((self.stub_directory / "rsync-started").exists(), result.stdout)
        self.assertEqual(fixed_registration_snapshot(self.build_root, source, records, smoke, attempt), before)

    def install_fixed_folder_ssh(self, *, drop_clearance: bool, cut_link: bool = False) -> tuple[Path, Path]:
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n",
                                 template="build_folders")
        checkout = self.root / "remote build/hana/mac"
        holder = self.stub_directory / "holder"
        real_ssh = self.root / "legacy-bin/ssh"
        real_ssh.parent.mkdir()
        real_ssh.symlink_to(self.bin_directory / "command-stub")
        ssh = self.bin_directory / "ssh"
        ssh.unlink()
        self.write_executable(ssh, f"""
import json, os, sys
from pathlib import Path
if "hold-offload-folder" not in sys.argv[-1]:
    os.execv({str(real_ssh)!r}, [{str(real_ssh)!r}, *sys.argv[1:]])
print("build_folder=" + json.dumps({str(checkout)!r}), flush=True)
if sys.stdin.read(1) != "+":
    sys.exit(1)
Path({str(holder)!r}).write_text("held")
print("build_folder_confirmed", flush=True)
if sys.stdin.read(1) != "\\n":
    sys.exit(1)
if not Path({str(self.claim_file)!r}).exists():
    sys.exit("the provider claim disappeared before clearance")
Path({str(holder)!r}).write_text("clearance lost" if {drop_clearance!r} else "released")
if {cut_link!r}:
    print("client_loop: send disconnect: Broken pipe", file=sys.stderr, flush=True)
    sys.exit(255)
if not {drop_clearance!r}:
    print("build_folder_cleared", flush=True)
""")
        return checkout, holder

    @contextmanager
    def held_completion_fence(self, *, release_on_check: bool) -> Generator[None]:
        """Run the generated cleanup command while the exact fence is held."""
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n")
        selectors = self.stub_directory / "selectors"
        selectors.mkdir()
        self.write_executable(selectors / "pgrep", "raise SystemExit(1)\n")
        self.write_executable(selectors / "lsof", f'''
from pathlib import Path
Path({str(self.stub_directory / "scan-ran")!r}).touch()
''')
        self.write_executable(selectors / "sleep", "raise SystemExit(0)\n")
        blocked = self.stub_directory / "fence-contended"
        python = shutil.which("python3", path=self.environment["PATH"])
        assert python is not None
        self.write_executable(selectors / "python3", f'''
import fcntl
import os
from pathlib import Path
import sys
if sys.argv[1] != "-c" or "opened = os.fstat(8)" not in sys.argv[2]:
    os.execv({python!r}, [{python!r}, *sys.argv[1:]])
original = fcntl.flock
def flock(fd, operation):
    try:
        original(fd, operation)
    except BlockingIOError:
        Path({str(blocked)!r}).touch()
        raise
fcntl.flock = flock
program = sys.argv[2]
sys.argv = ["-c", *sys.argv[3:]]
exec(compile(program, "<fixture fence>", "exec"))
''')
        self.fixture["selector_shell"] = "sh"
        self.sync_fixture()
        read_leftovers = offload.read_leftovers

        def check(connection: eligibility.SshConnectionSettings, host: str, script: str,
                  target: str) -> offload.LeftoverObservation:
            records = (Path(self.environment["HOME"]) / offload.start_fence_directory(target)).rglob("*.folder")
            record, = records
            with record.with_suffix(".lock").open("r") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not release_on_check:
                    # Let the remote fence deadline expire while the lock is still held.
                    transport = replace(connection, leftover_timeout_s=TEST_HANG_GUARD_SECS)
                    return read_leftovers(transport, host, script, target)

                def release() -> None:
                    wait_for_file(blocked)
                    fcntl.flock(lock, fcntl.LOCK_UN)

                worker = Thread(target=release)
                worker.start()
                try:
                    return read_leftovers(connection, host, script, target)
                finally:
                    worker.join(timeout=TEST_HANG_GUARD_SECS)
                    self.assertFalse(worker.is_alive())

        with mock.patch.object(offload, "read_leftovers", side_effect=check):
            yield

    def check_stalled_script_transfer(
        self, controller: offload.ProcessController, config: eligibility.OffloadConfig, *, stamp: bool,
    ) -> None:
        capture = controller.capture

        def capture_transfer(arguments: Sequence[str],
                             deadline: command_capture.CommandDeadline) -> command_capture.CapturedCommandResult:
            if arguments[0] == "git":
                if "ls-files" in arguments:
                    return offload.CommandOutput(0, "scripts/mac_test/linux_runner.py\0", "")
                if "rev-parse" in arguments:
                    return offload.CommandOutput(0, "fixture-commit\n", "")
                return offload.CommandOutput(0, "", "")
            if stamp and arguments[0] == "rsync":
                return offload.CommandOutput(0, "", "")
            return capture(arguments, deadline)

        parity: offload.PublicToolParity = {"rustc": "fixture", "nextest": "fixture",
                                           "mend": "fixture", "scripts_commit": "fixture-commit"}
        with (mock.patch.object(controller, "capture", side_effect=capture_transfer),
              mock.patch.object(offload, "expected_linux_parity", return_value=parity)):
            self.assertFalse(offload.copy_tracked_scripts(controller, config))
        detail = "copy: ssh: timed out" if stamp else "copy: rsync: I/O timeout"
        self.assertEqual(controller.copy_failure_detail, detail)

    def mac_probe_events(self) -> list[CommandEvent]:
        return [event for event in self.events_for("ssh") if "\nprobe_status=$?\n" in event["args"][-1]]

    def assert_probe_and_settlement_use_the_same_fence(self) -> None:
        probe, settlement = self.events_for("ssh")
        self.assertEqual(self.mac_probe_events(), [probe])
        self.assertIn("dispatch_start_settled=", probe["args"][-1])
        self.assertIn("dispatch_start_settled=", settlement["args"][-1])
        assert "claim" in probe
        claim = probe["claim"]
        identity = claim_state.ClaimIdentity(claim["claim_id"], claim["episode"], claim["attempt"])
        for event in (probe, settlement):
            self.assertIn(offload.pending_start_key(identity), event["args"][-1])

    def copy_refusal_stub(self, status: int, first_line: str, second_line: str) -> None:
        """Make the fixture rsync print two stderr lines and exit with the status."""
        self.fixture["rsync_status"] = status
        self.sync_fixture()
        stub = self.bin_directory / "command-stub"
        _ = stub.write_text(stub.read_text().replace('    exit "$rsync_status"',
            f"    printf '%s\\n' '{first_line}' '{second_line}' >&2\n" + '    exit "$rsync_status"'))

    def add_mirror_refusal_result(self, exit_line: str, command: str, holder: dict[str, str]) -> None:
        stub = self.bin_directory / "command-stub"
        script = stub.read_text()
        self.assertIn(exit_line, script)
        prefix = shlex.quote(floor_claims.MIRROR_REFUSAL_RESULT)
        record = shlex.quote(json.dumps(holder))
        marker = (
            f"    if [[ \"{command}\" =~ {floor_claims.MIRROR_REFUSAL_KEY}=([0-9a-f]{{32}}) ]]; then\n"
            + f"""        printf '%s%s %s\\n' {prefix} "${{BASH_REMATCH[1]}}" {record} >&2\n"""
            + "    fi\n"
        )
        _ = stub.write_text(script.replace(exit_line, marker + exit_line, 1))

    def assert_busy_mirror_copy_names_the_holder(self, check: str) -> None:
        # Each check is a separate test, so no earlier fixture placement holds the Mac scope (List 519).
        self.copy_refusal_stub(12, f"copies: /mirror/hana: busy; held by session reader ({check})",
                               "rsync error: code 12")
        self.add_mirror_refusal_result('    exit "$rsync_status"', "$*", {"session": "reader", "check": check})
        backoff = self.state_directory / "mirror-busy-hana.until"
        before = len(self.events_for("rsync"))
        result = self.command()
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_wire("declined", "busy")
        holder = ("unreadable (mirror process check)" if check == "mirror process check"
                  else f"last recorded mirror session reader ({check})")
        self.assertEqual(self.wire_result().get("holder"), holder)
        self.assertEqual(len(self.events_for("rsync")), before + 1)
        self.assertGreater(float(backoff.read_text()), time.time())
        self.assertFalse(self.claim_file.exists())
