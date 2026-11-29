"""Real verification hold waits: signals."""

from __future__ import annotations

import json
import subprocess
import os
import signal
import sys
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.process_group import send_process_group
from scripts.lib.process_start import Gone, host_process_start
from scripts.direct.verify_token_wait_test_support import VERIFY
from scripts.direct.wait_for_test_state import wait_for_file, wait_for_pid
from scripts.direct.verify_hold_wait_test_support import (
    VerifyHoldWaitFixture,
    WaitObservation,
    read_cycle_file,
)
from scripts.direct.verify_mac_offload_test_support import VerifyProcessScan, reap_verify_processes, wait_for_verify_exit


SIGNAL_EXIT_SECONDS = 5
_SIGNAL_FIXTURE_PARENT = Path("/dev/shm") if Path("/dev/shm").is_dir() else None


class VerifyHoldWaitTests(VerifyHoldWaitFixture):
    @classmethod
    @override
    def setUpClass(cls, *, fixture_parent: Path | None = _SIGNAL_FIXTURE_PARENT) -> None:
        # Keep fixture copies and cleanup writes off the disk shared by other tests.
        super().setUpClass(fixture_parent=fixture_parent)

    def assert_group_stop_clears_memory_wait(self, signum: signal.Signals) -> None:
        process = self.start_memory_queued_lint()
        queued = self.memory_queue_pids()
        self.assertTrue(queued, "the admission service must register the waiting step")
        self.assertEqual(queued, {process.pid},
                         "the coordinator waits at admission before any step starts")
        fixture_members = VerifyProcessScan(self.fixture.child_marker(), groups=frozenset({process.pid}))
        started = time.monotonic()
        send_process_group(process.pid, signum)
        # Drain the log pipes while the coordinator records the interrupted call.
        code, output = self.finish(process)
        drained = time.monotonic()
        survivors = wait_for_verify_exit(fixture_members, max(0, started + SIGNAL_EXIT_SECONDS - drained))
        scanned = time.monotonic()
        elapsed = scanned - started
        remaining = self.memory_queue_pids()
        diagnostic = (f"{signum.name}: exit={code}, elapsed={elapsed:.3f}s, "
                      + f"exit and drain={drained - started:.3f}s, scan and wait={scanned - drained:.3f}s, "
                      + f"queued={sorted(queued)}, remaining={sorted(remaining)}, survivors={sorted(survivors)}\n"
                      + "\n".join(output.splitlines()[-80:]))
        self.assertEqual(survivors, set(), diagnostic)
        self.assertTrue(queued.isdisjoint(remaining), diagnostic)
        self.assertEqual(code, 128 + signum, diagnostic)
        self.assertLessEqual(elapsed, SIGNAL_EXIT_SECONDS, diagnostic)
        self.assertEqual(self.fixture.last_call()["outcome"], "interrupted", output)
        self.assertEqual(self.fixture.saved_results(), [], output)

    def test_group_signals_end_memory_wait_and_all_children(self) -> None:
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(signal=signum.name):
                if signum != signal.SIGTERM:
                    self.assertTrue(self.doCleanups(), "the preceding signal fixture did not stop")
                    self.setUp()
                self.assert_group_stop_clears_memory_wait(signum)

    def test_cleanup_stops_a_detached_child_without_the_environment_marker(self) -> None:
        marker = self.fixture.child_marker()
        key, _, value = marker.partition("=")
        for rescan_fails, marked_outside in ((False, False), (True, False), (False, True)):
            environment = verify_test_environment()
            cwd = self.fixture.root
            if marked_outside:
                environment[key] = value
                cwd = Path("/")
            with self.subTest(rescan_fails=rescan_fails, marked_outside=marked_outside), \
                 subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                  cwd=cwd, env=environment,
                                  stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, start_new_session=True) as child:
                scanned = False
                fixture_members = VerifyProcessScan(marker)

                def scan() -> set[int]:
                    nonlocal scanned
                    if scanned and rescan_fails:
                        raise OSError("The process rescan failed.")
                    scanned = True
                    return fixture_members()

                try:
                    if rescan_fails:
                        with self.assertRaisesRegex(OSError, "The process rescan failed"):
                            _ = reap_verify_processes(scan)
                    else:
                        self.assertIn(child.pid, reap_verify_processes(scan))
                    self.assertEqual(child.wait(timeout=SIGNAL_EXIT_SECONDS), -signal.SIGKILL)
                finally:
                    if child.poll() is None:
                        child.kill()
                        _ = child.wait(timeout=SIGNAL_EXIT_SECONDS)

    def test_sigint_before_placement_pid_is_saved_reaps_the_waiter(self) -> None:
        hold = self.fixture.runner_state
        os.mkfifo(hold / "placement-ready")
        interrupted = shell_functions(VERIFY, "verify_interrupted")
        after_handler = VERIFY.read_text().split(interrupted, 1)[1]
        # Use the signal bindings from Verify with its handler.
        signal_bindings = after_handler.split("\nif ", 1)[0]
        harness = (
            shell_functions(VERIFY, "placement_once", "interrupt_hold_wait")
            + interrupted + signal_bindings + "\n"
            + r'''
set -eu
HOLD_WAIT_DIR=$TEST_RUNNER_STATE
DOC_REPO_TOP=$PWD STEP_RECORD_SCRIPT=$1
CMD=test PKG=sample BUILDLOG_PEAK="" BUILDLOG_MEM_ADMIT_SCRIPT=placement-fixture
PLACEMENT_EPISODE=fixture PLACEMENT_SINCE=0 PLACEMENT_SOURCE_KEY=fixture PLACEMENT_SESSION=fixture
PLACEMENT_ASSIGNMENT_FILE=$HOLD_WAIT_DIR/assignment PLACEMENT_GRANT_FILE=$HOLD_WAIT_DIR/grant
PLACEMENT_COMMAND=()
HOLD_WAITER_PID="" RUN_STEP_PID="" BUILDLOG_HOLD_WAITER_FILE=""
unset BUILDLOG_FIRST_STEP_REQUEST BUILDLOG_FIRST_STEP_ASSIGNMENT
exec 7<&0 8<>"$HOLD_WAIT_DIR/placement-ready"

verify_helper() {
    [[ "$2" == place-step ]]
    exec 9>"$HOLD_WAIT_DIR/placement-lock"
    flock -x 9
    printf 'locked\n' >&8
    read -r -u 7 unused
}
verify_cleanup() {
    flock -x "$HOLD_WAIT_DIR/placement-lock" true
    wait "$placement_pid" 2>/dev/null || true
}
finish_verify_run() { :; }
stop_interrupted_run_log() { :; }

before_placement_pid() {
    if [[ "$BASHPID" == "$$" && "$BASH_COMMAND" == 'HOLD_WAITER_PID=$!' ]]; then
        trap - DEBUG
        [[ -z "$HOLD_WAITER_PID" ]]
        placement_pid=$!
        read -r -u 8 ready
        [[ "$ready" == locked ]]
        printf '%s\n' "$placement_pid" > "$HOLD_WAIT_DIR/placement-pid"
        read -r -u 7 unused
    fi
}
set -T
trap before_placement_pid DEBUG
placement_once
'''
        )
        step_record = self.fixture.verify_script.with_name("step_record.py")
        process = subprocess.Popen(
            ["bash", "-c", harness, "verify-placement", str(step_record)],
            cwd=self.fixture.root, env=self.fixture.environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        self.addCleanup(self.stop_process, process)
        placement_pid = wait_for_pid(hold / "placement-pid", processes=(process,))
        process.send_signal(signal.SIGINT)
        # Keep stdin open until Bash exits so the fixture cannot release the lock.
        try:
            status = process.wait(timeout=SIGNAL_EXIT_SECONDS)
        except subprocess.TimeoutExpired:
            self.fail(f"Verify did not exit after SIGINT while placement PID {placement_pid} held the lock")
        self.assertEqual(status, 130)
        self.assertIsInstance(host_process_start(placement_pid), Gone)

    def test_hup_reaps_log_readers_when_the_output_pipe_is_full(self) -> None:
        # Fill the consumer's pipe before starting verify's real log helpers.
        # No consumer drains it until after shutdown, so EOF on tee's input
        # cannot finish a pending output write.
        read_fd, write_fd = os.pipe()
        try:
            os.set_blocking(write_fd, False)
            try:
                while True:
                    try:
                        _ = os.write(write_fd, b"x" * 4096)
                    except BlockingIOError:
                        _ = os.write(write_fd, b"x")
            except BlockingIOError:
                pass
            finally:
                os.set_blocking(write_fd, True)
            log = self.fixture.root / "blocked-run.log"
            harness = shell_functions(VERIFY, "run_log_tee", "start_run_log", "stop_interrupted_run_log") + r'''
RUN_LOG=$1 RUN_LOG_PIDS=()
trap 'stop_interrupted_run_log; exit 129' HUP
exec 3>&2
start_run_log
printf '%8192s' x
printf '%s\n' "${RUN_LOG_PIDS[*]}" >&3
read -r command
'''
            with subprocess.Popen(["bash", "-c", harness, "test", str(log)],
                                  env=verify_test_environment(), stdin=subprocess.PIPE, stdout=write_fd,
                                  stderr=subprocess.PIPE, start_new_session=True, text=True) as process:
                try:
                    assert process.stderr is not None
                    reader_pids = cast(str, process.stderr.readline())
                    readers = [int(pid) for pid in reader_pids.split()]
                    self.assertEqual(len(readers), 2)
                    wait_for_file(log)
                    send_process_group(process.pid, signal.SIGHUP)
                    self.assertEqual(process.wait(timeout=5), 129)
                    for pid in readers:
                        self.assertIsInstance(host_process_start(pid), Gone)
                finally:
                    try:
                        send_process_group(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    _ = process.communicate(timeout=5)
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_interrupted_verification_removes_its_registered_call(self) -> None:
        self.hold()
        observation = self.observe_waits()
        process = self.start("test", "sample", "--local", "local admission test", "--filter", "smoke")
        _ = self.wait_for_call(process)
        process.send_signal(signal.SIGTERM)
        code, output = self.finish(process)
        self.assertEqual(code, 143, output)
        self.assertEqual(self.fixture.local_runs(), [])
        self.assertEqual(read_cycle_file(self.cycle_file)["entries"], [])
        observed = cast(WaitObservation, json.loads(observation.read_text()))
        self.assertGreater(float(observed["total"]), 0)
        self.assertAlmostEqual(float(observed["total"]), sum(float(value) for value in observed["waits"]), places=5)
        self.assertFalse(Path(observed["directory"]).exists())

    def test_signal_at_waiting_announcement_records_wait_and_removes_the_call(self) -> None:
        from scripts.build_targets import build_targets

        self.hold()
        wait_file = self.fixture.root / "announced-wait"
        started = datetime.fromisoformat("2026-10-14T00:00:00+00:00")

        def interrupt_on_announcement(*messages: object, **_options: object) -> None:
            if "; waiting (tests that can run on the Mac" in " ".join(str(message) for message in messages):
                handler = signal.getsignal(signal.SIGTERM)
                assert callable(handler)
                handler(signal.SIGTERM, None)

        with mock.patch.dict(os.environ, {**self.fixture.environment,
                                          "BUILDLOG_HOLD_WAIT_FILE": str(wait_file)}), \
             mock.patch.object(build_targets, "wait_clock", side_effect=[started, started + timedelta(seconds=7)]), \
             mock.patch("builtins.print", side_effect=interrupt_on_announcement), \
             self.assertRaises(SystemExit) as interrupted:
            _ = build_targets.command_wait_local("announcement-call")
        self.assertEqual(interrupted.exception.code, 143)
        self.assertEqual(wait_file.read_text(), "7.000000\n")
        self.assertEqual(read_cycle_file(self.cycle_file)["entries"], [])

    def test_interrupt_during_a_step_wait_records_seconds_and_removes_the_call(self) -> None:
        history = self.record_phase()
        self.hold_after_first_step()
        observation = self.observe_waits()
        process = self.start("final")
        _ = self.wait_for_call(process)
        process.send_signal(signal.SIGTERM)
        code, output = self.finish(process)
        self.assertEqual(code, 143, output)
        self.assertEqual(self.fixture.local_runs(), [])
        observed = cast(WaitObservation, json.loads(observation.read_text()))
        self.assertGreater(float(observed["total"]), 0)
        self.assertAlmostEqual(float(observed["total"]), sum(float(value) for value in observed["waits"]), places=5)
        self.assertFalse(Path(observed["directory"]).exists())
        self.assertEqual(read_cycle_file(self.cycle_file)["entries"], [])
        rows = [cast(dict[str, object], json.loads(line)) for line in history.read_text().splitlines()]
        started = [row for row in rows if row["event_type"] == "wait_started"]
        finished = [row for row in rows if row["event_type"] == "wait_finished"]
        self.assertTrue(started)
        self.assertEqual({row["wait_id"] for row in started}, {row["wait_id"] for row in finished})
        self.assertTrue(all(cast(dict[str, object], row["wait_end"])["state"] == "Finished" for row in finished))


if __name__ == "__main__":
    _ = unittest.main()
