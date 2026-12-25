"""A copy run waits for memory before it holds a numbered copy."""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo
import os
import select
import shlex
import shutil
import socket
import subprocess
import sys
import time
import unittest

from scripts.build_queue import admission_client as client, admission_protocol as wire, first_step, queue_place
from scripts.build_queue.admission_jobs import StepJob
from scripts.copies import copies
from scripts.copies.copies_test_support import AdmissionWaitReached, copy_folders, snapshot_folder, stop_before_copy
from scripts.copies.copy_order_test_support import CHECKOUT, CopyOrderFixture
from scripts.lib import build_folders
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_pressure_reading
from scripts.production import after_merge_gate, checkpoint_gate, waiting
from scripts.production.production_doc import Production
from scripts.production.staff_test_support import fixture_member


class CopyOrderTests(CopyOrderFixture):
    def test_cargo_in_a_copy_uses_one_link_in_a_fifo_pool(self) -> None:
        process = self.start_shell_cargo(self.root / "no-bus", shell=False)
        self.assertEqual(Path(self.next_step(process)["cwd"]), self.copy_root / "origin/copy-order/1")
        self.finish_step(process)
        self.finish(process)

    def test_shell_cargo_admits_in_its_leased_copy_and_runs_the_app(self) -> None:
        self.queue.hold_starts()
        runtime = self.queue.socket_dir
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as bus:
            bus.bind(str(runtime / "bus"))
            process = self.start_shell_cargo(runtime)
        self.assertTrue(self.waiting.wait(TEST_HANG_GUARD_SECS), "Cargo did not enter admission")
        checkout = self.copy_root / "origin/copy-order/1"
        self.assertEqual(build_folders.build_folder_state(checkout), "held")
        self.assertFalse((checkout / "target/debug/app").exists())
        write_pressure_reading(self.queue.readings.pressure_path)
        self.queue.server.wake_loop()
        self.assertEqual(Path(self.next_step(process)["cwd"]), checkout)
        self.assertEqual(build_folders.build_folder_state(checkout), "held")
        self.assertEqual(len(self.queue.caller_reservations()), 1)
        self.assert_shell_cargo_finishes(process, checkout)

    def test_shell_cargo_direct_uses_its_leased_copy_and_runs_the_app(self) -> None:
        self.queue.hold_starts()
        process = self.start_shell_cargo(self.root / "no-bus")
        checkout = self.copy_root / "origin/copy-order/1"
        self.assertEqual(Path(self.next_step(process)["cwd"]), checkout)
        self.assertEqual(build_folders.build_folder_state(checkout), "held")
        self.assert_shell_cargo_finishes(process, checkout)
        self.assertEqual(self.requests, [])

    def test_scratch_queue_command_waits_before_it_creates_a_copy(self) -> None:
        self.queue.hold_starts()
        owner = fixture_member("showrunner", name="scratch-owner")
        production = Production(self.root / "production.md", owner.name, "main", self.source,
                                self.root / "production.log", ZoneInfo("UTC"), owner)
        unit = waiting.Unit("scratch-unit", "", "main", self.source, None, owner.id)
        command = shlex.join((sys.executable, str(self.source / "gate.py"), "--tests-only"))
        execute = mock.Mock(side_effect=AssertionError("the scratch command started before admission"))
        with (mock.patch.object(waiting, "named_unit", return_value=unit),
              mock.patch.object(waiting, "subprocess", SimpleNamespace(run=execute, STDOUT=subprocess.STDOUT)),
              self.assertRaises(AdmissionWaitReached), stop_before_copy(self, self.copy_root)):
            waiting.scratch_test(production, unit.name, command, self.root / "scratch-state")

    def test_scratch_gate_keeps_the_program_grant_without_placement(self) -> None:
        owner = fixture_member("showrunner", name="scratch-owner")
        production = Production(self.root / "production.md", owner.name, "main", self.source,
                                self.root / "production.log", ZoneInfo("UTC"), owner)
        unit = waiting.Unit("scratch-unit", "", "main", self.source, None, owner.id)
        command = shlex.join((sys.executable, str(self.source / "gate.py"), "--tests-only"))

        def run(_command: object, **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertNotIn("BUILDLOG_PLACEMENT_FILE", os.environ)
            return subprocess.CompletedProcess(command, 0)

        with (mock.patch.object(waiting, "named_unit", return_value=unit),
              mock.patch.object(waiting, "subprocess", SimpleNamespace(run=run, STDOUT=subprocess.STDOUT)),
              mock.patch.object(copies, "standing", return_value=nullcontext(self.source)),
              mock.patch.object(build_folders, "repo_word", return_value="claude"),
              mock.patch.object(first_step, "_program_grant", return_value=wire.Admitted("program", 1, "test", "", "", {})) as admit,
              mock.patch.object(queue_place, "release_place", return_value=wire.Ok()),
              mock.patch.object(first_step, "_placement_grant", side_effect=AssertionError("scratch gate placement"))):
            waiting.scratch_test(production, unit.name, command, self.root / "scratch-state")
        admit.assert_called_once()

    def test_after_merge_queue_command_waits_before_it_creates_a_copy(self) -> None:
        self.queue.hold_starts()
        tip = subprocess.run(["git", "-C", str(self.source), "rev-parse", "HEAD"], check=True,
            capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS).stdout.strip()
        command = [sys.executable, str(self.source / "gate.py"), "--tests-only"]
        record: checkpoint_gate.AfterMergeGateRecord = {
            "tip": tip, "checkpoint": tip, "production_doc": str(self.root / "production.md"),
            "owner_id": self.owner, "unit_id": self.owner, "name": "fixture", "merge_branch": "main",
            "checkout": str(self.source), "production_log": "production.log", "zone": "UTC", "unit": "fixture",
            "delivered_to": [], "paths": [], "merge_tests": [command], "flakes": [], "flaky_tests": [],
            "started": "2026-11-17T00:00:00Z", "pid": 0, "proc_start": "", "result": "pending",
            "detail": "", "log": str(self.root / "after-merge.log")}
        path = self.root / "after-merge.json"
        checkpoint_gate.save_record(path, record)
        with (mock.patch.object(after_merge_gate, "run_checkpoint_test_steps",
                  side_effect=AssertionError("the command after the merge started before admission")),
              mock.patch.object(after_merge_gate, "complete_gate",
                  side_effect=AssertionError("the pending gate after the merge sent a result")),
              self.assertRaises(AdmissionWaitReached), stop_before_copy(self, self.copy_root)):
            _ = after_merge_gate.run_gate(path)
        request = next(request for request in self.requests if isinstance(request, wire.AdmitRequest))
        self.assertEqual(request.identity.job, StepJob("test-all"))

    def test_after_merge_admission_selects_the_package_from_its_tip(self) -> None:
        tools = self.verify_source()
        environment = self.verify_run_environment(tools)
        _ = (Path(environment["CONF_DIR"]) / "build_targets.conf").write_text(
            "targets=natedev\nkind.natedev=local\nplatform.natedev=linux\nenabled.natedev=on\n"
            + f"lanes.natedev.{tools.root.name.lower()}=99\n"
            + "# whole: 1..2147483647\nstall_timeout_seconds=120\n")
        tip = copies.commit_at(self.source, "HEAD")
        manifest = self.source / "Cargo.toml"
        _ = manifest.write_text(manifest.read_text().replace('name = "sample"', 'name = "renamed"'))
        _ = copies.git(self.source, "add", "Cargo.toml")
        _ = copies.git(self.source, "-c", "user.name=Test", "-c", "user.email=copies@example.invalid",
                       "commit", "-qm", "rename the current package")
        record: checkpoint_gate.AfterMergeGateRecord = {
            "tip": tip, "checkpoint": tip, "production_doc": str(self.root / "production.md"),
            "owner_id": self.owner, "unit_id": self.owner, "name": "fixture", "merge_branch": "main",
            "checkout": str(self.source), "production_log": "production.log", "zone": "UTC", "unit": "fixture",
            "delivered_to": [], "paths": ["src/lib.rs"], "merge_tests": [], "flakes": [], "flaky_tests": [],
            "started": "2026-11-17T00:00:00Z", "pid": 0, "proc_start": "", "result": "pending",
            "detail": "", "log": str(self.root / "after-merge.log")}
        path = self.root / "after-merge.json"
        checkpoint_gate.save_record(path, record)
        self.queue.hold_starts()

        def observe(reply: wire.Wait, *, since: float | None = None) -> None:
            self.assertIsNotNone(since)
            self.assertGreater(reply.snapshot.peak.bytes, 0)
            self.assertEqual(copy_folders(self.copy_root), [], "the waiting caller created a copy")
            raise AdmissionWaitReached("the private admission wait has no copy")

        with (mock.patch.dict(os.environ, {**environment, "MERGE_CHECKPOINT_VERIFY": str(CHECKOUT / "scripts/direct/verify.sh")}),
              mock.patch.object(after_merge_gate, "run_checkpoint_test_steps",
                  side_effect=AssertionError("the command after the merge started before admission")),
              mock.patch.object(after_merge_gate, "complete_gate",
                  side_effect=AssertionError("the pending gate after the merge sent a result")),
              self.assertRaises(AdmissionWaitReached),
              mock.patch.object(client.WaitOutput, "__call__", new=staticmethod(observe))):
            _ = after_merge_gate.run_gate(path)
        request = next(request for request in self.requests if isinstance(request, wire.PlacementRequest))
        self.assertEqual(request.constraints.package, "sample")

    def test_admitted_command_restores_its_detached_environment_after_success_and_error(self) -> None:
        for previous in ("", "caller-value"):
            for fails in (False, True):
                with self.subTest(previous=previous, fails=fails), mock.patch.dict(os.environ):
                    if previous:
                        os.environ["UNIT_DETACHED_RUN"] = previous
                    else:
                        _ = os.environ.pop("UNIT_DETACHED_RUN", None)
                    self.queue.allow_next_start()
                    command = (sys.executable, str(self.source / "gate.py"), "--tests-only")
                    with self.assertRaisesRegex(ValueError, "private command failed") if fails else nullcontext():
                        with first_step.admitted_run(command, self.source) as admitted:
                            self.assertEqual(os.environ["UNIT_DETACHED_RUN"], "1")
                            admitted.handoff(self.source)
                            self.assertEqual(os.environ["BUILDLOG_PREPARED_COPY"], str(self.source))
                            self.assertEqual(os.environ["UNIT_DETACHED_RUN"], "1")
                            if fails:
                                raise ValueError("private command failed")
                    if previous:
                        self.assertEqual(os.environ["UNIT_DETACHED_RUN"], previous)
                    else:
                        self.assertNotIn("UNIT_DETACHED_RUN", os.environ)

    def test_affected_commands_reserve_memory_for_the_affected_gate(self) -> None:
        gate = str(self.source / "gate.py")
        for command, expected in (
            ((sys.executable, gate, "--affected", "--full"), "test-affected"),
            ((sys.executable, gate, "--affected"), "test-affected"),
            ((sys.executable, "-X", "--affected", gate, "--tests-only"), "gate"),
        ):
            with self.subTest(command=command):
                self.queue.allow_next_start()
                offset = len(self.requests)
                with first_step.admitted_run(command, self.source) as admitted:
                    admitted.handoff(self.source)
                requests = [request for request in self.requests[offset:] if isinstance(request, wire.AdmitRequest)]
                self.assertTrue(requests)
                self.assertEqual({request.profile.step for request in requests}, {expected})

    def test_remote_adoption_replays_with_the_parent_owner_and_original_queue_time(self) -> None:
        arguments_file = self.root / "placement-arguments"
        functions = shell_functions(CHECKOUT / "scripts/direct/verify.sh", "placement_once")
        script = functions + r'''
set -eu
verify_helper() {
    if [[ "$2" == assigned-info ]]; then
        printf 'settings\tmacos\tsession\n'
    else
        printf '%s\0' "$@" >> "$TEST_PLACEMENT_ARGUMENTS"
        printf 'ssh\tmac\tmac\t1\tparent-episode\tattempt\n'
    fi
}
placement_failed() { exit "$1"; }
BUILDLOG_FIRST_STEP_ASSIGNMENT="$HOLD_WAIT_DIR/parent-assignment.json"
BUILDLOG_FIRST_STEP_ROUTE=$'ssh\tmac\tmac\t1\tparent-episode\tattempt'
BUILDLOG_FIRST_STEP_SINCE=123.25
BUILDLOG_RUN=4242:parent-start
BUILDLOG_MEM_ADMIT_SCRIPT=admission-client
BUILD_TARGETS_SCRIPT=build-targets
DOC_REPO_TOP=$PWD
PKG=sample CMD=check PLACEMENT_SOURCE_KEY=source PLACEMENT_SESSION=session
PLACEMENT_OWNER_PID=$$ PLACEMENT_EPISODE=child-episode PLACEMENT_SINCE=999
PLACEMENT_ASSIGNMENT_FILE="$HOLD_WAIT_DIR/child-assignment.json"
PLACEMENT_GRANT_FILE="$HOLD_WAIT_DIR/grant.sh"
PLACEMENT_COMMAND=(cargo check --package sample)
placement_once
printf '%s\n' "$PLACEMENT_OWNER_PID" "$PLACEMENT_SINCE" "$PLACEMENT_EPISODE" "$PLACEMENT_ASSIGNMENT_FILE"
[[ ! -e "$TEST_PLACEMENT_ARGUMENTS" ]]
[[ -z "${BUILDLOG_FIRST_STEP_ASSIGNMENT:-}${BUILDLOG_FIRST_STEP_ROUTE:-}${BUILDLOG_FIRST_STEP_SINCE:-}" ]]
placement_once
'''
        for copy_source in ("", str(self.source)):
            with self.subTest(copy_source=copy_source):
                arguments_file.unlink(missing_ok=True)
                environment = {**os.environ, "HOLD_WAIT_DIR": str(self.root),
                               "TEST_PLACEMENT_ARGUMENTS": str(arguments_file), "VERIFY_COPY_SOURCE": copy_source}
                result = subprocess.run(["bash", "--noprofile", "--norc", "-c", script], cwd=self.source,
                    env=environment, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.splitlines(),
                    ["4242", "123.25", "parent-episode", str(self.root / "parent-assignment.json")])
                arguments = arguments_file.read_text().split("\0")
                self.assertEqual(arguments.count("place-step"), 1)
                self.assertEqual(arguments[arguments.index("--pid") + 1], "4242")
                self.assertEqual(arguments[arguments.index("--since") + 1], "123.25")
                self.assertEqual(arguments[arguments.index("--episode") + 1], "parent-episode")
                self.assertEqual(arguments[arguments.index("--assignment-file") + 1], str(self.root / "parent-assignment.json"))
                self.assertEqual("--run" in arguments, not copy_source)

    def test_waiting_and_stopped_runs_leave_no_copy_or_lease(self) -> None:
        self.queue.hold_starts()
        process = self.start((sys.executable, str(self.source / "gate.py"), "--tests-only"),
                             separate_command=False)
        self.assertTrue(self.waiting.wait(TEST_HANG_GUARD_SECS), "the copy run did not enter the memory queue")
        with self.queue.loop_turn():
            self.assertTrue(self.queue.server.waiters)
            self.assertFalse(self.queue.caller_reservations())
            reply, = self.queue.server.handle_request(wire.ViewRequest())
            assert isinstance(reply, wire.ViewReply)
            waiting, = reply.reading.view.waiting
            self.assertEqual(waiting.job, StepJob("test-all"))
        self.assertEqual(copy_folders(self.copy_root), [])
        self.assertEqual(list(build_folders.held_folder_leases()), [])
        process.kill()
        _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(copy_folders(self.copy_root), [])
        self.assertFalse(list(self.copy_root.glob("*/*/[0-9]*.lease.json")))

    def test_term_ends_a_waiting_run_and_it_leaves_the_queue(self) -> None:
        # nate, List 1010: every waiting run is killable; TERM ends the wait, not only a SIGKILL.
        self.queue.hold_starts()
        process = self.start((sys.executable, str(self.source / "gate.py"), "--tests-only"),
                             separate_command=False)
        self.assertTrue(self.waiting.wait(TEST_HANG_GUARD_SECS), "the copy run did not enter the memory queue")
        process.terminate()
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, copies.TERMINATED_EXIT, output + errors)
        self.assertIn("stopped by TERM", errors)
        _ = self.queue.run_pass()
        with self.queue.loop_turn():
            self.assertEqual(self.queue.server.waiters, {})
        self.assertEqual(copy_folders(self.copy_root), [])
        self.assertEqual(list(build_folders.held_folder_leases()), [])

    def test_term_stops_the_command_child_before_the_run_frees_its_copy(self) -> None:
        # nate, List 1010: TERM reaches the gate child first; the run ends only after the child exits.
        self.queue.hold_starts()
        process = self.start((sys.executable, str(self.source / "gate.py"), "--tests-only"),
                             separate_command=False, real=True)
        self.assertTrue(self.waiting.wait(TEST_HANG_GUARD_SECS), "the copy run did not enter the memory queue")
        write_pressure_reading(self.queue.readings.pressure_path)
        self.queue.server.wake_loop()
        checkout = Path(self.next_step(process)["cwd"])
        self.assertEqual(build_folders.build_folder_state(checkout), "held")
        process.terminate()
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, copies.TERMINATED_EXIT, output + errors)
        self.assertEqual(build_folders.build_folder_state(checkout), "free")
        self.assertIs(build_folders.folder_lease_fields(checkout)["released"], True)
        self.assertFalse((snapshot_folder(self.copy_root)).exists())
        self.assertEqual(list(build_folders.held_folder_leases()), [])
        self.assertTrue(self.queue.callers_released())

    def test_first_step_and_later_steps_reuse_the_run_and_keep_its_copy(self) -> None:
        occupied = self.queue.occupy_host()
        self.queue.hold_starts()
        _ = (self.source / "tracked.txt").write_text("applied after admission\n")
        ready, proceed = self.root / "preparation-ready", self.root / "preparation-proceed"
        for path in (ready, proceed):
            os.mkfifo(path)
        ready_fd = os.open(ready, os.O_RDWR | os.O_NONBLOCK)
        proceed_fd = os.open(proceed, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, ready_fd)
        self.addCleanup(os.close, proceed_fd)
        binary = shutil.which("git")
        assert binary is not None
        scripts = self.root / "bin"
        scripts.mkdir()
        wrapper = scripts / "git"
        _ = wrapper.write_text("#!/bin/sh\n"
            + "worktree=0 add=0\n"
            + 'for word do case "$word" in worktree) worktree=1;; add) add=1;; esac; done\n'
            + 'if [ "$worktree$add" = 11 ]; then\n'
            + f"  printf 'ready\\n' > {shlex.quote(str(ready))}\n"
            + f"  read -r permission < {shlex.quote(str(proceed))} || :\n"
            + "fi\n"
            + f'exec {shlex.quote(binary)} "$@"\n')
        wrapper.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(scripts) + os.pathsep + os.environ["PATH"],
                                          "BUILDLOG_STEP_PLAN": "1/2"}):
            process = self.start((sys.executable, str(self.source / "gate.py"), "--tests-only"),
                "--apply-uncommitted", str(self.source))
        self.assertTrue(self.waiting.wait(TEST_HANG_GUARD_SECS))
        self.assertEqual(copy_folders(self.copy_root), [])
        with self.queue.loop_turn():
            write_pressure_reading(self.queue.readings.pressure_path)
            self.queue.server.wake_loop()
        self.assertTrue(select.select([ready_fd], [], [], TEST_HANG_GUARD_SECS)[0],
            "the copy run did not reach preparation")
        self.assertEqual(os.read(ready_fd, 6), b"ready\n")
        with self.queue.loop_turn():
            preparation, = self.queue.caller_reservations().values()
            self.assertEqual(preparation.owner.pid, process.pid)
            self.assertGreater(preparation.need, 0)
            self.queue.free(0)
        # Keep the held copy alive across the handoff, independent of scheduling.
        with mock.patch.object(self.queue.clock, "advance", return_value=None):
            self.waiting.clear()
            _ = os.write(proceed_fd, b"x\n")
            first = self.next_step(process)
        self.assertEqual(first["phase"], 0)
        self.assertFalse(self.waiting.is_set(), "the first command step entered the memory queue again")
        self.assertTrue(first["run"].startswith(f"{process.pid}:"), first)
        tree = Path(first["cwd"])
        self.assertEqual(tree, self.copy_root / "origin/copy-order/1")
        self.assertEqual((tree / "tracked.txt").read_text(), "applied after admission\n")
        self.assertEqual(build_folders.build_folder_state(tree), "held")
        memory_requests = [request for request in self.requests if isinstance(request, wire.AdmitRequest)
            and request.profile.step == "gate"]
        self.assertGreaterEqual(len(memory_requests), 2)
        self.assertEqual({request.run for request in memory_requests},
            {wire.RunIdentity(process.pid, first["run"].split(":", 1)[1])})
        release_times = [observed for request, observed in self.request_times if isinstance(request, wire.ReleaseRequest)]
        self.assertTrue(release_times)
        print(f"copy hand-off to the first step: {first['at'] - release_times[-1]:.3f} s")
        self.waiting.clear()
        with self.queue.loop_turn():
            self.queue.free(0)
        with mock.patch.object(self.queue.clock, "advance", return_value=None):
            self.finish_step(process)
            second = self.next_step(process)
        self.assertEqual((second["phase"], second["cwd"], second["run"]), (1, first["cwd"], first["run"]))
        self.assertFalse(self.waiting.is_set(), "the next step entered the memory queue again")
        self.assertEqual(build_folders.build_folder_state(tree), "held")
        self.finish(process)
        self.assertEqual(build_folders.build_folder_state(tree), "free")
        self.queue.release(occupied)

    def test_leaving_before_admission_returns_without_a_copy(self) -> None:
        leave = self.root / "leave"
        self.queue.hold_starts()
        with mock.patch.dict(os.environ, {"LINT_QUEUE_LEAVE_HOOK": "test -e " + shlex.quote(str(leave))}):
            process = self.start((sys.executable, str(self.source / "gate.py"), "--tests-only"))
        self.assertTrue(self.waiting.wait(TEST_HANG_GUARD_SECS), "the queue did not report a wait")
        # The client prints this notice after it receives the wait reply.
        assert process.stderr is not None
        descriptor = process.stderr.fileno()
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        notice = bytearray()
        while b"waiting for memory since " not in notice:
            remaining = deadline - time.monotonic()
            self.assertTrue(remaining > 0 and select.select([descriptor], [], [], remaining)[0],
                notice.decode(errors="replace"))
            chunk = os.read(descriptor, 4096)
            self.assertTrue(chunk, notice.decode(errors="replace"))
            notice.extend(chunk)
        leave.touch()
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        errors = notice.decode(errors="replace") + errors
        self.assertEqual(process.returncode, 75, output + errors)
        self.assertEqual(copy_folders(self.copy_root), [])
        self.assertFalse(list(self.copy_root.glob("*/*/[0-9]*.lease.json")))
        with self.queue.loop_turn():
            # The launcher itself waited in the queue. Read the disconnect its exit left first:
            # a forked launcher exits at once after it closes its socket.
            self.queue.server.run_once(0)
            self.assertFalse(self.queue.server.waiters)
            self.assertFalse(self.queue.caller_reservations())

    def test_a_busy_copy_keeps_the_admitted_episode_and_since(self) -> None:
        for since_age in (0.0, 120.0):
            with self.subTest(since_age=since_age):
                self.busy_copy_race(since_age)


if __name__ == "__main__":
    _ = unittest.main()
