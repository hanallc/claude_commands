"""A copy run waits for memory before it holds a numbered copy."""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from textwrap import dedent
from unittest import mock
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import unittest

from scripts.build_queue import admission_protocol as wire, placement
from scripts.build_queue.admission_test_support import private_caller_provider
from scripts.buildlog import treekey
from scripts.copies import copies
from scripts.copies.copies_test_support import copy_folders
from scripts.copies.copy_order_test_support import CAPACITY_CALLER, CHECKOUT, CopyOrderFixture, Launcher
from scripts.direct.verify_mac_offload_test_support import reap
from scripts.direct.verify_machine_pin_test_support import machine_pin, pinned_command
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import build_copies, build_folders
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import fake_memory_readings, write_config_fixture, write_pressure_reading
from scripts.production.cli_fixture import locked_environment


class CopyOrderTests(CopyOrderFixture):
    def test_working_changes_leave_no_source_objects_while_waiting_or_after_leaving(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        _ = (tools.root / "src/lib.rs").write_text("pub fn staged() {}\n")
        _ = copies.git(tools.root, "add", "src/lib.rs")
        _ = (tools.root / "src/lib.rs").write_text("pub fn unstaged() {}\n")
        _ = (tools.root / "src/new.rs").write_text("pub fn new() {}\n")
        (tools.root / "src/main.rs").unlink()
        before = copies.git(tools.root, "count-objects", "-v")
        index = (tools.root / ".git/index").read_bytes()
        leave = self.root / "leave"
        _ = write_config_fixture(self.queue.root / "build_admission.conf", "running_pass_seconds=0.05\n")
        self.queue.hold_starts()
        with mock.patch.dict(os.environ, {**environment, "LINT_QUEUE_LEAVE_HOOK": "test -e " + shlex.quote(str(leave))}):
            process = self.start(("bash", str(CHECKOUT / "scripts/direct/verify.sh"), "check", "sample"),
                "--apply-uncommitted", str(tools.root))
        self.assertTrue(self.waiting.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(copies.git(tools.root, "count-objects", "-v"), before)
        request = next(request for request in self.requests if isinstance(request, wire.PlacementRequest))
        snapshot = Path(request.constraints.repository)
        self.assertEqual((snapshot / "src/lib.rs").read_text(), "pub fn unstaged() {}\n")
        self.assertEqual((snapshot / "src/new.rs").read_text(), "pub fn new() {}\n")
        self.assertFalse((snapshot / "src/main.rs").exists())
        self.assertEqual(copy_folders(self.copy_root), [])
        leave.touch()
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 75, output + errors)
        self.assertEqual(copies.git(tools.root, "count-objects", "-v"), before)
        self.assertEqual((tools.root / ".git/index").read_bytes(), index)
        self.assertFalse(snapshot.parent.exists())
        self.assertEqual(copy_folders(self.copy_root), [])
        self.assertNotIn("GIT_OBJECT_DIRECTORY", os.environ)

    def test_next_allocation_removes_a_stopped_verify_waiters_source_copy(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        self.queue.hold_starts()
        with mock.patch.dict(os.environ, environment):
            process = self.start(("bash", str(CHECKOUT / "scripts/direct/verify.sh"), "check", "sample"))
        self.assertTrue(self.waiting.wait(TEST_HANG_GUARD_SECS))
        request = next(request for request in self.requests if isinstance(request, wire.PlacementRequest))
        snapshot = Path(request.constraints.repository)
        leftover = snapshot.parent
        self.assertTrue(snapshot.is_dir())
        self.assertEqual(build_folders.build_folder_state(leftover), "held")
        process.kill()
        _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        with build_folders.tool_folder("copies-source", parent=leftover.parent) as replacement:
            self.assertEqual(replacement, leftover)
            self.assertFalse(snapshot.exists())
        self.assertFalse(leftover.exists())
        self.assertFalse(leftover.with_name(leftover.name + ".lease.json").exists())
        self.assertFalse(leftover.with_name(leftover.name + ".lock").exists())
        self.assertEqual(copy_folders(self.copy_root), [])

    def test_verify_waiter_leaves_without_a_copy_lease_or_folder(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        _ = write_config_fixture(self.queue.root / "build_admission.conf", "running_pass_seconds=0.05\n")
        self.queue.hold_starts()
        with mock.patch.dict(os.environ, {**environment, "LINT_QUEUE_LEAVE_HOOK": "exit 0"}):
            process = self.start(("bash", str(CHECKOUT / "scripts/direct/verify.sh"), "check", "sample"))
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 75, output + errors)
        self.assertEqual(copy_folders(self.copy_root), [])
        self.assertFalse(list(self.copy_root.glob("*/*/*.lease.json")))
        self.assertFalse(list((self.root / "session").rglob("Cargo.toml")))
        with self.queue.loop_turn():
            self.assertFalse(self.queue.server.waiters)
            self.assertFalse(self.queue.caller_reservations())
        self.assertTrue(any(isinstance(request, wire.CancelPlacement) for request in self.requests))

    def test_waiting_steps_take_numbered_copies_after_admission(self) -> None:
        _ = self.enterContext(fsync_skipped())
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        caller_count = 7
        self.queue.configure(recovery_start_seconds=1, waiting_pass_seconds=0.2, running_pass_seconds=1)
        memory = fake_memory_readings(self.queue.root, available_kib=256 * 1024**2, total_kib=256 * 1024**2)
        hold = Path(environment["BUILD_HOLD_DIR"])
        hold.mkdir(exist_ok=True)
        local_hold = hold / "other"
        mac_ready = self.root / "mac-ready"
        environment.update(memory, UNIT_DETACHED_RUN="1", BUILDLOG_RUN="", TEST_RUNNER_MAC="passed",
                           TEST_RUNNER_STATUS="0", TEST_RUNNER_BUSY_UNTIL=str(mac_ready),
                           NUMBERED_COPY_TEST_ROOT=str(self.root))
        _ = self.enterContext(locked_environment({**os.environ, **environment}, self.queue.loop_access))
        self.addCleanup(reap, f"NUMBERED_COPY_TEST_ROOT={self.root}")

        def read_host(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            if key.destination.provider == "local":
                return self.queue.server.read_provider_evidence(key)
            return private_caller_provider(self.queue, environment, key)

        # Keep each Cargo step at the socket until the test releases it.
        endpoint = self.queue.socket_dir / "cargo.sock"
        cargo = tools.bin_directory / "cargo"
        cargo_gate = dedent(f'''
            if arguments[:2] == ["nextest", "run"]:
                from socket import AF_UNIX, SOCK_STREAM, socket
                with socket(AF_UNIX, SOCK_STREAM) as ready:
                    ready.connect({str(endpoint)!r})
                    caller = os.environ["NUMBERED_COPY_TEST_CALLER"]
                    Path("report.txt").write_text("a report from the copy")
                    ready.sendall(f"{{caller}}\\t{{Path.cwd()}}\\n".encode())
                    ready.recv(1)
            ''').strip()
        _ = cargo.write_text(cargo.read_text().replace('if arguments[:2] == ["nextest", "run"]:', cargo_gate))

        condition = threading.Condition()
        memory_waiters: set[str] = set()
        hold_waiters: set[str] = set()
        mac_waiters: set[str] = set()
        reply_filter = self.queue.server.reply_filter

        def observe_wait(reply: wire.Reply) -> wire.Reply:
            if isinstance(reply, wire.PlacementWait):
                with condition:
                    if isinstance(reply.wait, wire.Wait):
                        memory_waiters.add(reply.episode)
                    elif isinstance(reply.wait, wire.PlacementResourceWait):
                        if reply.wait.resource == "natedev":
                            hold_waiters.add(reply.episode)
                        elif reply.wait.resource == "mac":
                            mac_waiters.add(reply.episode)
                    condition.notify_all()
            return reply_filter(reply)

        def wait_for_callers(callers: set[str], count: int) -> None:
            with condition:
                ready = condition.wait_for(lambda: len(callers) >= count, timeout=60)
            if not ready:
                self.fail(f"Only {len(callers)} of {count} callers entered the wait. " + caller_diagnostics())

        verify = str(CHECKOUT / "scripts/direct/verify.sh")
        capacity_caller = self.root / "capacity-caller.py"
        _ = capacity_caller.write_text(CAPACITY_CALLER)
        source_key = treekey.committed_tree_key(copies.git(tools.root, "rev-parse", "HEAD^{tree}").strip())

        def caller_diagnostics() -> str:
            statuses = [process.poll() for process in self.processes]
            errors = {}
            for number, process in enumerate(self.processes):
                if statuses[number] is not None:
                    output, errors[number] = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    errors[number] += output
            return f"Callers: {statuses}. Output: {errors}. Waits: {memory_waiters}, {hold_waiters}, {mac_waiters}."

        def start_caller(variant: str) -> Launcher:
            caller = len(self.processes)
            board = self.root / f"board-{caller}"
            temporary = self.root / f"caller-{caller}-tmp"
            temporary.mkdir()
            capacity_command = ("env", f"PYTHONPATH={CHECKOUT}", sys.executable, str(capacity_caller), str(endpoint), str(caller),
                                source_key, str(tools.root))
            caller_environment = {**os.environ, "NUMBERED_COPY_TEST_CALLER": str(caller), "UNIT_RUN_DIR": str(board),
                                  "VERIFY_SCRIPT": verify, "TMPDIR": str(temporary),
                                  **machine_pin(("--local", "fixture"))[1]}
            if variant == "capacity":
                process = subprocess.Popen(capacity_command,
                    cwd=tools.root, env=caller_environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.processes.append(process)
                return process
            if variant == "mac":
                remote = shlex.join(pinned_command(("--mac", "fixture"))) + ' bash "$VERIFY_SCRIPT" test sample --no-cache'
                local = "exec " + shlex.join(pinned_command(("--local", "fixture"))) + ' bash "$VERIFY_SCRIPT" test sample --no-cache'
                command = ("bash", "-c", remote + " && " + local)
                options = ()
            else:
                command = ("bash", verify, "test", "sample", "--no-cache")
                options = ()
                if variant == "env":
                    command = ("env", "MODE=ci", *command)
                    options = ("--publish", "report.txt")
            with locked_environment(caller_environment, self.queue.loop_access):
                return self.start(command, *options)

        def held_folders() -> set[Path]:
            return {path for path in self.copy_root.glob("*/*/[0-9]*")
                    if path.name.isdecimal() and path.is_dir() and build_folders.build_folder_state(path) == "held"}

        with (mock.patch.object(self.queue.server, "host_probe", new=read_host),
              mock.patch.object(self.queue.server, "reply_filter", new=observe_wait),
              socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener, ExitStack() as steps):
            listener.bind(str(endpoint))
            listener.listen()
            listener.settimeout(60)

            def next_running_step() -> tuple[Path, tuple[socket.socket, Launcher]]:
                try:
                    connection = steps.enter_context(listener.accept()[0])
                except TimeoutError:
                    self.fail("A caller did not reach Cargo. " + caller_diagnostics())
                connection.settimeout(60)
                with connection.makefile("r") as response:
                    caller, folder = response.readline().rstrip("\n").split("\t", 1)
                return Path(folder), (connection, self.processes[int(caller)])

            first_board = self.root / "board-0"
            first_waiters = first_board / "token_waiters"
            first_waiters.mkdir(parents=True)
            board_helper = str(CHECKOUT / "scripts/direct/board.sh")
            peer = [str(first_board), "peer", "cargo", "--pid", str(os.getpid())]
            _ = subprocess.run(["bash", board_helper, "acquire", *peer], env=environment,
                capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
            self.queue.hold_starts()
            env_caller = start_caller("env")
            try:
                wait_for_callers(memory_waiters, 1)
                env_folders = held_folders()
                self.assertEqual(len(env_folders), 1, "the env wrapper needs its copy before its memory wait")
                write_pressure_reading(self.queue.readings.pressure_path)
                self.queue.server.wake_loop()
                wait_until(lambda: any(first_waiters.iterdir()), first_waiters, processes=(env_caller,))
                with self.subTest(wait="Cargo token"):
                    self.assertEqual(held_folders(), env_folders)
                with condition:
                    memory_waiters.clear()
                self.queue.hold_starts()
                verify_caller = start_caller("verify")
                for _ in range(2):
                    _ = start_caller("capacity")
                wait_for_callers(memory_waiters, 3)
                with self.subTest(wait="memory"):
                    self.assertEqual(held_folders(), env_folders, "the plain Verify caller holds a copy during its wait")
                _ = local_hold.write_text(json.dumps({"holder": "other", "for": "fixture",
                    "since": "2026-11-18T00:00:00Z", "release_eta": "unknown"}))
                _ = start_caller("mac")
                wait_for_callers(mac_waiters, 1)
                with self.queue.loop_turn():
                    mac_request = next(request for request in self.requests
                        if isinstance(request, wire.PlacementRequest) and request.episode in mac_waiters)
                wrapper_checkout = Path(mac_request.constraints.repository)
                wrapper_folders = env_folders | {wrapper_checkout}
                with self.subTest(wait="Mac", wrapper="bash -c"):
                    self.assertEqual(len(wrapper_folders), 2)
                    self.assertEqual(held_folders(), wrapper_folders)
                    self.assertEqual(build_copies.source_checkout(wrapper_checkout), tools.root)
                for _ in range(2):
                    _ = start_caller("capacity")
                mac_ready.touch()
                self.queue.server.wake_loop()
                _ = subprocess.run(["bash", board_helper, "release", *peer], env=environment,
                    capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
                wait_for_callers(hold_waiters, caller_count)
                with self.queue.loop_turn():
                    waiting_owners = {self.queue.server.placement_requests[episode].owner.pid
                                      for episode in hold_waiters}
                    self.assertEqual(len(waiting_owners), caller_count)
                    self.assertTrue(hold_waiters.isdisjoint(self.queue.server.current_assignments))
                self.assertEqual(held_folders(), wrapper_folders)
            finally:
                _ = subprocess.run(["bash", board_helper, "release", *peer], env=environment,
                    capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
                local_hold.unlink(missing_ok=True)

            write_pressure_reading(self.queue.readings.pressure_path)
            self.queue.server.wake_loop()
            self.assertEqual(len(self.processes), caller_count)
            running = dict(next_running_step() for _ in range(caller_count))
            self.assertEqual(len(running), caller_count)
            self.assertEqual(set(running), held_folders())
            self.assertIn(wrapper_checkout, running)
            self.assertEqual({folder for folder, (_, process) in running.items() if process is env_caller}, env_folders)
            verify_checkout, = (folder for folder, (_, process) in running.items() if process is verify_caller)
            self.assertNotIn(verify_checkout, wrapper_folders)
            self.assertEqual(build_copies.source_checkout(verify_checkout), tools.root)

            def finish_caller(process: Launcher) -> None:
                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(process.returncode, 0, output + errors)
                if process is env_caller:
                    self.assertIn("published: ", output)
                    self.assertNotIn("report.txt not built", errors)

            folder, (connection, process) = running.popitem()
            connection.sendall(b"x")
            finish_caller(process)
            self.assertEqual(build_folders.build_folder_state(folder), "free")
            self.assertEqual(set(running), held_folders())
            for connection, _process in running.values():
                connection.sendall(b"x")
            for _connection, process in running.values():
                finish_caller(process)
            self.assertTrue(tools.runner_events(), "The Mac runner did not run.")
            self.assertFalse(held_folders())


if __name__ == "__main__":
    _ = unittest.main()
