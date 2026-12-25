"""Real verify entry point cancellation with private Cargo and Git fixtures."""
from __future__ import annotations

import json
import os
import select
import shlex
import shutil
import signal
import subprocess
import sys
import unittest
from contextlib import suppress
from pathlib import Path
from typing import TypedDict, cast, override
from unittest.mock import patch

from scripts.agents import detached_runs
from scripts.build_queue import admission_protocol as wire
from scripts.direct.test_verify_admission_signals import PLACEMENT_WAIT
from scripts.direct.verify_hold_wait_test_support import install_release_check, wait_for_hold
from scripts.direct.verify_tree_cancel_test_support import VerifyTreeCancelFixture
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib import process_start
from scripts.lib.process_group import open_descendant_pidfd, send_process_group
from scripts.lib.process_supervisor import ManagedProcess
from scripts.message import review_hold, send
from scripts.production import staff


class CompletedLintRun(TypedDict):
    exit_code: int
    status: str


class StartedLintRun(TypedDict):
    command_group: int
    command_pid: int
    command_started: str


class VerifyTreeCancelTests(VerifyTreeCancelFixture):
    group_members: dict[int, dict[int, int]]  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        self.group_members = {}

    def remember_group(self, group: int) -> None:
        """Keep handles for members while they belong to this fixture."""
        self.started_groups.add(group)
        if sys.platform != "linux":
            return
        members = self.group_members.setdefault(group, {})
        for pid in self.live_group_processes(group):
            if pid in members:
                continue
            with suppress(ProcessLookupError):
                descriptor = open_descendant_pidfd(pid)
                self.addCleanup(os.close, descriptor)
                if group in (os.getpgid(pid), os.getsid(pid)):
                    members[pid] = descriptor
        self.addCleanup(self.end_group, group)

    @override
    def end_group(self, group: int) -> None:
        """Stop only the members that the fixture recorded."""
        descriptors = tuple(self.group_members.pop(group, {}).values())
        for descriptor in descriptors:
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(descriptor, signal.SIGKILL)
        if descriptors:
            for descriptor in descriptors:
                self.assertTrue(select.select([descriptor], [], [], TEST_HANG_GUARD_SECS)[0],
                                f"A recorded member of group {group} did not stop")

    @override
    def _start_verify(self, command: str, supervised: bool, extra: dict[str, str]) -> ManagedProcess[str]:
        process = super()._start_verify(command, supervised, extra)
        self.remember_group(process.pid)
        return process

    @override
    def finish_process(self, process: ManagedProcess[str]) -> None:
        if process.poll() is None:
            process.kill()
        _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    @override
    def assert_resources_held(self) -> None:
        known = self.started_groups.copy()
        super().assert_resources_held()
        for group in self.started_groups - known:
            self.remember_group(group)

    def terminate_command_group(self) -> int:
        """Verify the saved command leader before sending TERM to its group."""
        command = cast(StartedLintRun, json.loads((self.control / "lint-run.json").read_text()))
        group = command["command_group"]
        self.assertGreater(group, 1)
        self.assertEqual(group, command["command_pid"])
        self.remember_group(group)
        self.assertEqual(os.getpgid(group), group)
        self.assertEqual(os.getsid(group), group)
        self.assertEqual(process_start.process_start(group), process_start.Started(command["command_started"]))
        if sys.platform == "linux":
            descriptor = self.group_members[group][group]
            self.assertFalse(select.select([descriptor], [], [], 0)[0])
        send_process_group(group, signal.SIGTERM)
        return group

    def test_command_group_term_removes_lint_memory_wait_and_all_verify_processes(self) -> None:
        occupied = self.admission.occupy_host()
        memory = Path(self.environment["BUILDLOG_MEMINFO"])
        _ = memory.write_text("MemAvailable: 0 kB\n")
        install_release_check(self.environment, self.root / "release-check.py", self.control, PLACEMENT_WAIT)
        process = self.start_supervised_verify("lint")
        wait_until(lambda: bool(self.admission.server.waiters) or process.poll() is not None,
                   self.admission.state_dir, processes=(process,))
        self.assertIsNone(process.poll(), "lint exited before admission registered its queue place")
        with self.admission.loop_turn():
            owners = [waiter.request.owner.pid for waiter in self.admission.server.waiters.values()]
        self.assertTrue(owners, "lint did not enter the admission queue")
        for pid in owners:
            self.remember_group(os.getpgid(pid))
        # The queue place comes before the end of the request, so an exec without traps can follow it.
        wait_for_hold(self.admission, self.environment, process, owners[0])
        command = self.terminate_command_group()
        try:
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        except subprocess.TimeoutExpired:
            surviving: list[dict[str, object]] = []
            for group in sorted(self.started_groups):
                for pid in self.live_group_processes(group):
                    try:
                        surviving.append({"pid": pid, "pgid": os.getpgid(pid),
                            "argv": Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")})
                    except (FileNotFoundError, ProcessLookupError):
                        continue
            saved = (self.control / "lint-run.json").read_text()
            log = (self.control / "lint-run.log").read_text()[-4000:]
            self.fail("lint kept a verify process after its group received SIGTERM: "
                      + json.dumps(surviving) + "\n" + saved + "\n" + log)
        # The supervisor is outside the command group: it records the status and delivers the result.
        self.assertEqual(process.returncode, 0, output + errors)
        self.wait_for_group_exit(command)
        record = cast(CompletedLintRun, json.loads((self.control / "lint-run.json").read_text()))
        log = (self.control / "lint-run.log").read_text()
        self.assertEqual((record["status"], record["exit_code"]), ("finished", 143), log)
        self.assertIn("exit 143", (self.control / "lint-run.result").read_text())
        for group in self.started_groups:
            self.assertEqual(self.live_group_processes(group), [], "lint kept a verify process")
        with self.admission.loop_turn():
            replies = self.admission.server.handle_request(wire.ReleaseRequest("finish-host", occupied.reservation, 0))
            self.assertEqual(replies, [wire.Ok()])
            self.assertEqual(self.admission.server.waiters, {}, "lint kept its admission queue place")
            self.assertEqual(self.admission.server.reservations, {}, "lint kept its admission reservation")
        self.assertEqual(list((self.board / "token_waiters").glob("*")), [])
        self.assertEqual(list((self.root / "verify-steps").glob("*.json")), [])
        self.assert_no_cache_verdict()
        with (patch.object(detached_runs, "_runs_dir", return_value=self.control),
              patch.object(detached_runs, "_send_result") as delivery):
            self.assertEqual(detached_runs.reap_orphans(str(self.board)), [])
            delivery.assert_not_called()

    def test_group_term_stops_lint_and_releases_admission(self) -> None:
        for stage in ("mend", "clippy"):
            with self.subTest(stage=stage):
                running = self.control / "running"
                running.unlink(missing_ok=True)
                process = self.start_verify("lint", TEST_BLOCK_STAGE=stage)
                self.wait_for_running(running, process)
                self.assert_resources_held()
                send_process_group(process.pid, signal.SIGTERM)
                try:
                    output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                except subprocess.TimeoutExpired:
                    self.fail(f"lint {stage} did not stop after the group received SIGTERM")
                self.assertEqual(process.returncode, 143, output + errors)
                self.wait_for_group_exit(process.pid)
                self.assert_resources_released()
                self.assert_no_cache_verdict()

    def test_reaping_waits_for_cleanup_before_delivering_the_saved_status(self) -> None:
        self.pause_state_move()
        release = self.control / "cleanup-release"
        self.addCleanup(release.touch)
        process = self.start_supervised_verify("lint", TEST_BLOCK_STAGE="mend")
        self.wait_for_running(self.control / "running", process)
        self.assert_resources_held()
        _ = (self.control / "cleanup-armed").touch()
        command = self.terminate_command_group()
        self.wait_for_cleanup()
        # Kill the fixture waiter while Verify cleans up.
        send_process_group(process.pid, signal.SIGKILL)
        self.assertEqual(process.wait(timeout=TEST_HANG_GUARD_SECS), -signal.SIGKILL)
        path = self.control / "lint-run.json"
        with (patch.object(detached_runs, "_runs_dir", return_value=self.control),
              patch.object(send, "queue_run_result") as delivery,
              patch.object(review_hold, "request_kept_delivery"),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(()))):
            self.assertEqual(detached_runs.reap_orphans(str(self.board)), [])
            pending = cast(detached_runs.RunRecord, json.loads(path.read_text()))
            self.assertEqual(pending["status"], "running")
            self.assertNotIn("exit_code", pending)
            delivery.assert_not_called()
            _ = release.touch()
            self.wait_for_group_exit(command)
            self.assert_resources_released()
            self.assert_no_cache_verdict()
            self.assertEqual(detached_runs.reap_orphans(str(self.board)), ["lint-run"])
            finished = cast(detached_runs.RunRecord, json.loads(path.read_text()))
            self.assertEqual((finished["status"], finished.get("exit_code")), ("finished", 143))
            delivery.assert_called_once()
            self.assertIn("exit 143", cast(str, delivery.call_args.args[2]))
            self.assertEqual(detached_runs.reap_orphans(str(self.board)), [])
            delivery.assert_called_once()

    def pause_state_move(self, *, on_natedev: bool = False) -> None:
        move = self.root / "stubs/mv"
        real_move = shutil.which("mv")
        assert real_move is not None
        move.unlink(missing_ok=True)
        arm = (
            'case "$(cat "$3" 2>/dev/null)" in *on_natedev*)\n'
            + '    touch "$TEST_CONTROL/cleanup-armed";;\nesac\n'
        ) if on_natedev else ""
        self.write_shell_tool(move, arm +
            'if [ -e "$TEST_CONTROL/cleanup-armed" ]; then\n'
            + '    case "$*" in *.state*)\n'
            + '        touch "$TEST_CONTROL/cleanup-started"\n'
            + '        ' + shlex.quote(sys.executable) + ' "$TEST_WAIT_HELPER" "$TEST_CONTROL/cleanup-release";;\n'
            + '    esac\n'
            + 'fi\nexec ' + shlex.quote(real_move) + ' "$@"\n')

    def wait_for_cleanup(self, *processes: ManagedProcess[str]) -> None:
        try:
            wait_until((self.control / "cleanup-started").exists, self.control, processes=processes)
        except TimeoutError:
            self.fail("The lint fixture did not publish cleanup-started.")

    def test_second_term_during_cleanup_removes_the_step_record(self) -> None:
        self.pause_state_move()
        process = self.start_verify("lint", TEST_BLOCK_STAGE="mend")
        self.wait_for_running(self.control / "running", process)
        self.assert_resources_held()
        _ = (self.control / "cleanup-armed").touch()
        process.send_signal(signal.SIGTERM)
        self.wait_for_cleanup(process)
        process.send_signal(signal.SIGTERM)
        _ = (self.control / "cleanup-release").touch()
        try:
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        except subprocess.TimeoutExpired:
            self.fail("Lint did not exit after the second SIGTERM and the cleanup release.")
        self.assertEqual(process.returncode, 143, output + errors)
        self.wait_for_group_exit(process.pid)
        self.assert_resources_released()
        self.assert_no_cache_verdict()

    def test_term_during_state_publication_removes_the_record_state_and_temporary_file(self) -> None:
        self.pause_state_move(on_natedev=True)
        release = self.control / "cleanup-release"
        self.addCleanup(release.touch)
        process = self.start_verify("lint", TEST_BLOCK_STAGE="mend")
        self.wait_for_cleanup(process)
        self.assertTrue(list((self.root / "verify-steps").glob(".step-*")))
        process.send_signal(signal.SIGTERM)
        _ = release.touch()
        try:
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        except subprocess.TimeoutExpired:
            self.fail("Lint did not exit after SIGTERM during state publication.")
        self.assertEqual(process.returncode, 143, output + errors)
        self.wait_for_group_exit(process.pid)
        records = self.root / "verify-steps"
        self.assertEqual(list(records.glob("*.json")), [])
        self.assertEqual(list(records.glob("*.state")), [])
        self.assertEqual(list(records.glob(".step-*")), [])
        self.assert_no_cache_verdict()

    def test_lint_rewrites_finish_without_cancelling(self) -> None:
        # The initial judgment must report a finding before fixes are allowed.
        cargo = self.root / "stubs" / "cargo"
        source = cargo.read_text().replace(
            'if stage == os.environ.get("TEST_BLOCK_STAGE", "test"):',
            '''if stage == "clippy" and not (root / "fix.rewritten").exists():
    print("error: unneeded return statement")
    print("  = note: `-D clippy::needless-return` implied by `-D warnings`")
    raise SystemExit(101)
if stage == os.environ.get("TEST_BLOCK_STAGE", "test"):''')
        _ = cargo.write_text(source)
        # Lint passes on its repairs only when the writer still has a commit to make.
        _ = (self.workspace / "sample/src/lib.rs").write_text("pub fn draft() -> u8 { 1 }\n", encoding="utf-8")
        process = self.start_verify("lint", TEST_BLOCK_STAGE="clippy", TEST_FINISH="1",
                                    TEST_REWRITE_STAGES="mend,fix,fmt", TEST_FAIL_FIRST_JUDGMENT="1")
        self.release_lint_rewrites(process)
        self.wait_for_running(self.control / "running", process)
        self.assert_resources_held()
        _ = (self.control / "release").touch()
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertNotIn("cancelled", output + errors)
        for stage in ("mend", "fix", "fmt"):
            self.assertTrue((self.control / (stage + ".rewritten")).exists(), f"{stage} never rewrote an input")
        self.assertEqual(len(list((self.board / "verify_cache").glob("*.pass"))), 1,
                         "lint rewrites prevented its final verdict from being recorded")
        self.assert_resources_released()
        # Verify can report its status before its helpers exit.
        for group in self.started_groups:
            self.wait_for_group_exit(group)

    def test_edit_during_clippy_judgment_cancels_lint(self) -> None:
        process = self.start_verify("lint", TEST_BLOCK_STAGE="clippy")
        self.wait_for_running(self.control / "running", process)
        self.assert_resources_held()
        self.edit_source()
        _ = self.assert_cancelled(process, "lint")
        # Verify can report its status before its helpers exit.
        for group in self.started_groups:
            self.wait_for_group_exit(group)
        judgments = [args for args in self.cargo_calls() if args[:1] == ["clippy"] and "--fix" not in args]
        self.assertEqual(len(judgments), 1, "cancelled call restarted clippy")


if __name__ == "__main__":
    _ = unittest.main()
