"""Test offload claims."""
from __future__ import annotations
from collections.abc import Sequence
import fcntl
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import time
import unittest
from contextlib import AbstractContextManager, nullcontext, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest import mock
from scripts.mac_test import command_capture, offload_folder_record
from scripts.build_queue import execution_identity
from scripts.build_targets import build_targets
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test import claim_state, eligibility, mac_test, offload
from scripts.build_queue import admission_client, admission_protocol as wire, placement
from scripts.build_queue.admission_test_support import caller_admission
from scripts.build_hold.owning_session import NoOwningSession
from scripts.lib import build_folders
from scripts.lib.checkout_test_support import write_stdlib_tool
from scripts.production.cli_fixture import invoke_cli
from scripts.copies import copies
from scripts.mac_test.offload_test_support import (
    CLAIM_STUB, FIXED_FOLDER_HOLDER, FIXTURE_MIRROR_ROOT, HANA, claim_action, write_mac_target_registry,
)
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.mac_test.offload_command_test_support import MacCommandFixture, RUN_SUBPROCESS

LATER_LINK_FAILURE = ("mac_test: the link to the Mac failed before the next Cargo command of the step started. "
                      + "The step runs again from its start.\n")


class OffloadCommandTests(MacCommandFixture):
    def test_term_during_source_transfer_keeps_the_claim_for_a_live_receiver(self) -> None:
        self.install_real_fixed_folder_transport(hold_receiver=True)
        gate = os.open(self.stub_directory / "continue-copy", os.O_WRONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, gate)
        process = self.start_command()
        try:
            self.wait_for_path(self.stub_directory / "receiver-started")
            checkout = Path((self.stub_directory / "checkout-path").read_text())
            process.send_signal(signal.SIGTERM)
            output, _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 128 + signal.SIGTERM, output)
            self.assertTrue(self.claim_file.exists())
            self.assertTrue(build_folders.copy_keep_file(checkout).exists())
            claim = claim_state.read_run(self.claim_file)
            assert not isinstance(claim, claim_state.NoRun)
            paths = claim_state.StatePaths(self.state_directory, "mac")
            self.assertTrue(claim_state.claim_pending_start(paths, self.claim_file, claim).exists())
            home = Path(self.environment["HOME"])
            state = offload.fixed_folder_record(claim_state.claim_identity(claim), "mac",
                                               claim_state.claim_fence_scope_key(self.claim_file, claim))
            with self.assertRaises(BlockingIOError):
                offload_folder_record.clear_fixed_folder_record(offload_folder_record.SavedOffloadFolder(home / state.path))
        finally:
            _ = os.write(gate, b"continue\n")
            if process.poll() is None:
                process.kill()
            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.wait_for_path(checkout / "source.txt")
        self.assertEqual((self.stub_directory / "receiver-had-claim").read_text(), "True")

    def test_lost_fixed_folder_clearance_keeps_the_offload_claim(self) -> None:
        _, holder = self.install_fixed_folder_ssh(drop_clearance=True)

        result = self.command()

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        self.assertIn("the fixed build folder clearance is unconfirmed", result.stdout)
        self.assertEqual(holder.read_text(), "clearance lost")
        self.assertTrue(self.claim_file.exists())
        claim = cast(claim_state.RunRecord, json.loads(self.claim_file.read_text()))
        self.assertTrue(claim_state.claim_pending_start(
            claim_state.StatePaths(self.state_directory, "mac"), self.claim_file, claim).exists())

    def refused_attempt(self, refusal: offload.DeclinedMacRun) -> AbstractContextManager[object]:
        """Refuse the attempt before a command starts, and let the folder holder clear."""
        def refuse(controller: offload.ProcessController, *_arguments: object) -> offload.DeclinedMacRun:
            controller.fixed_clearance = offload.FixedOffloadClearance.PERMITTED
            return refusal

        return mock.patch.object(offload, "claimed_run", side_effect=refuse)

    def ssh_attempt_reason(self, call_id: str) -> object:
        rows = [cast(dict[str, object], json.loads(line))
                for path in (self.root / "buildlog").glob("*/*.jsonl")
                for line in path.read_text().splitlines()]
        attempt, = (row for row in rows if row.get("kind") == "ssh_attempt" and row.get("call_id") == call_id)
        return attempt["reason"]

    def check_lost_clear_order(self, reason: eligibility.NonBusyMacDeclineReason,
                               expected: eligibility.NonBusyMacDeclineReason) -> None:
        # Each reason is a separate test, so no earlier fixture placement holds the Mac scope.
        _ = self.install_fixed_folder_ssh(drop_clearance=True, cut_link=True)
        with self.refused_attempt(offload.DeclinedMacRun(reason, 1, "first cause")):
            result = self.command(call_id="lost-clear-order", separate_stderr=True)

        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_wire("declined", expected)
        self.assertIn("mac_test: the link to the Mac failed before a command started. "
                      + "The Mac frees its build folder by itself.\n", result.stderr)
        self.assertNotIn("did not confirm the end of the run", result.stdout + result.stderr)
        self.assertEqual(self.ssh_attempt_reason("lost-clear-order"), "first cause")
        self.assertTrue(self.claim_file.exists())

    def test_lost_clear_order_keeps_an_unreachable_reason(self) -> None:
        self.check_lost_clear_order("unreachable", "unreachable")

    def test_lost_clear_order_gives_back_a_failed_check(self) -> None:
        self.check_lost_clear_order("state", "unreachable")

    def test_lost_clear_order_gives_back_a_failed_copy(self) -> None:
        self.check_lost_clear_order("copy", "unreachable")

    def test_lost_clear_order_keeps_a_changed_source(self) -> None:
        self.check_lost_clear_order("source_changed", "source_changed")

    def check_unconfirmed_clearance(self) -> None:
        with self.refused_attempt(offload.DeclinedMacRun("copy", 1)):
            result = self.command(separate_stderr=True)

        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_wire("declined", "copy")
        self.assertIn("mac_test: no command started on the Mac. "
                      + "The claim stays until a check proves that the Mac is clear.\n", result.stderr)
        self.assertTrue(self.claim_file.exists())

    def test_unstarted_attempt_keeps_its_reason_without_a_cleared_folder(self) -> None:
        _ = self.install_fixed_folder_ssh(drop_clearance=True)
        self.check_unconfirmed_clearance()

    def test_unstarted_attempt_keeps_its_reason_without_a_released_claim(self) -> None:
        with self.refused_claim_release():
            self.check_unconfirmed_clearance()

    def test_lost_run_names_its_cause_and_the_kept_claim(self) -> None:
        output = io.StringIO()
        evidence = offload.AttemptEvidence(launch_authorized=True)
        with redirect_stdout(output):
            status = offload.write_result(offload.LostMacRun(1, "runner sent no final status"),
                                          offload.ResultFile(self.result_path), target="mac", evidence=evidence)
        self.assertEqual(status, 75)
        self.assertEqual(output.getvalue(), "mac_test: the Mac did not confirm the end of the run: "
                         + "runner sent no final status. The claim stays until a check proves that the Mac is clear.\n")

    def check_failed_gate_link(self, answer: str, verb: eligibility.MacVerb = "nextest") -> subprocess.CompletedProcess[str]:
        self.fixture["run_status_line"] = f"mac_exit=125 mac_gate={answer}"
        self.sync_fixture()
        result = self.command(call_id="failed-gate-link", separate_stderr=True, verb=verb)
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_wire("declined", "unreachable", fix=verb == "mend-fix")
        self.assertIn("mac_test: not running on the Mac (unreachable)", result.stdout)
        self.assertNotIn("Treat the failure as real", result.stdout + result.stderr)
        self.assertEqual(self.ssh_attempt_reason("failed-gate-link"), "unreachable")
        return result

    def test_failed_gate_link_before_a_program_gives_the_step_back(self) -> None:
        result = self.check_failed_gate_link("link_failed")
        self.assertIn("mac_test: the link to the Mac failed before a command started. "
                      + "The Mac frees its build folder by itself.\n", result.stderr)
        self.assertNotIn(LATER_LINK_FAILURE, result.stderr)
        self.assertFalse(self.claim_file.exists())

    def test_failed_gate_link_after_a_program_does_not_say_that_none_started(self) -> None:
        result = self.check_failed_gate_link("link_failed_after_start")
        self.assertEqual(result.stderr.count(LATER_LINK_FAILURE), 1)
        self.assertNotIn("before a command started", result.stderr)
        self.assertNotIn("no command started", result.stderr)
        self.assertFalse(self.claim_file.exists())

    def test_failed_gate_link_with_a_kept_claim_names_the_check(self) -> None:
        with self.refused_claim_release():
            result = self.check_failed_gate_link("link_failed")
        self.assertIn("mac_test: no command started on the Mac. "
                      + "The claim stays until a check proves that the Mac is clear.\n", result.stderr)
        self.assertNotIn("did not confirm exact release", result.stderr)
        self.assertTrue(self.claim_file.exists())

    def test_failed_gate_link_after_a_program_closes_the_attempt_with_a_kept_claim(self) -> None:
        with (self.refused_claim_release(),
              mock.patch.object(admission_client, "report_execution") as report_execution):
            result = self.check_failed_gate_link("link_failed_after_start")
        self.assertIn("mac_test: the provider did not confirm exact release: ", result.stderr)
        self.assertEqual(result.stderr.count(LATER_LINK_FAILURE), 1)
        self.assertNotIn("no command started", result.stderr)
        self.assertTrue(self.claim_file.exists())
        report = cast(wire.ExecutionReport, report_execution.call_args.args[0])
        self.assertEqual((report.evidence, report.outcome, report.path), (
            execution_identity.ExecutionNotStarted(), placement.PrelaunchRefused("unreachable"),
            placement.DispatchPathSettled()))

    def cut_folder_confirmation(self, end: str) -> subprocess.CompletedProcess[str]:
        """End the holder after the runner's order and before the folder confirmation."""
        _ = self.install_fixed_folder_ssh(drop_clearance=False)
        ssh = self.bin_directory / "ssh"
        source = ssh.read_text()
        confirmation = 'print("build_folder_confirmed", flush=True)\n'
        self.assertIn(confirmation, source)
        _ = ssh.write_text(source.replace(confirmation, end + "\n"))
        result = self.command(separate_stderr=True)
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertEqual(self.events_for("rsync"), [])
        self.assertTrue(self.claim_file.exists())
        return result

    def test_lost_link_before_the_folder_confirmation_gives_the_step_back(self) -> None:
        result = self.cut_folder_confirmation(
            'print("client_loop: send disconnect: Broken pipe", file=sys.stderr, flush=True)\nsys.exit(255)')
        self.assert_wire("declined", "unreachable")
        self.assertIn("mac_test: no command started on the Mac. "
                      + "The claim stays until a check proves that the Mac is clear.\n", result.stderr)

    def test_missing_folder_confirmation_without_a_lost_link_stays_lost(self) -> None:
        result = self.cut_folder_confirmation("sys.exit(1)")
        self.assertEqual(self.wire_result()["mac"], "lost", result.stdout + result.stderr)
        self.assertNotIn("no command started", result.stdout + result.stderr)

    def test_failed_gate_link_brings_back_no_fix(self) -> None:
        with mock.patch.object(offload, "return_fix") as return_fix:
            _ = self.check_failed_gate_link("link_failed_after_start", "mend-fix")
        return_fix.assert_not_called()

    def test_cargo_status_125_stays_a_failure(self) -> None:
        self.fixture["run_lines"] = [
            {"stream": "stderr", "text": "mac cargo gate refused: no answer in 10s"},
            {"stream": "stdout", "text": "mac_exit=125 mac_gate=link_failed"}]
        self.fixture["run_status_line"] = "mac_exit=125"
        self.sync_fixture()
        result = self.command(separate_stderr=True)
        self.assertEqual(result.returncode, 125, result.stdout + result.stderr)
        self.assert_wire("failed", "")
        self.assertIn("Treat the failure as real", result.stdout)

    def refused_claim_release(self) -> AbstractContextManager[object]:
        capture = offload.ProcessController.capture

        def refuse(controller: offload.ProcessController, arguments: Sequence[str],
                   deadline: command_capture.CommandDeadline = command_capture.NO_COMMAND_TIME_LIMIT
                   ) -> command_capture.CapturedCommandResult:
            if claim_action(arguments) == "release":
                return offload.CommandOutput(12, "", f"cannot release: {mac_test.CLAIM_RELEASE_DEADLINE_EXPIRED}\n")
            return capture(controller, arguments, deadline)

        return mock.patch.object(offload.ProcessController, "capture", autospec=True, side_effect=refuse)

    def test_refused_claim_release_keeps_the_test_result_and_the_claim(self) -> None:
        for status, word in ((0, "passed"), (1, "failed")):
            with self.subTest(word=word):
                self.fixture["run_status_line"] = f"mac_exit={status}"
                self.sync_fixture()

                with self.refused_claim_release():
                    result = self.command(separate_stderr=True)

                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assert_wire(word, "")
                self.assertEqual(result.stderr.count("mac_test: the provider did not confirm exact release: "
                                                     + "cannot release: the claim release deadline expired\n"), 1, result.stderr)
                self.assertTrue(self.claim_file.exists())
                self.claim_file.unlink()

    def test_refused_claim_release_after_no_matched_test_leaves_cleanup_unconfirmed(self) -> None:
        self.fixture["run_status_line"] = "mac_exit=4"
        self.sync_fixture()

        with self.refused_claim_release():
            result = self.command()

        self.assertEqual(result.returncode, 75, result.stdout)
        self.assert_wire("lost", "cleanup_unconfirmed")
        self.assertTrue(self.claim_file.exists())

    def test_claim_release_names_why_it_has_no_proof(self) -> None:
        identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
        for reply, cause in ((offload.CommandOutput(12, "", "cannot release: busy\n"), "cannot release: busy"),
                             (offload.CommandOutput(12, "", ""), "the release ended with status 12"),
                             (command_capture.COMMAND_TIMED_OUT, "the release reached its time limit"),
                             (command_capture.COMMAND_COULD_NOT_START, "the release could not start")):
            with self.subTest(cause=cause):
                controller = offload.ProcessController()
                controller.claim_identity = identity
                with mock.patch.object(controller, "capture", return_value=reply):
                    self.assertEqual(offload.release_claim(controller), offload.ClaimReleaseUnconfirmed(
                        f"the provider did not confirm exact release: {cause}"))
                self.assertEqual(controller.claim_identity, identity)

    def check_busy_mirror_process(self, *, cut_link: bool) -> None:
        _, holder = self.install_fixed_folder_ssh(drop_clearance=True, cut_link=cut_link)
        detail = "pid 314 cargo (cwd)"
        self.copy_refusal_stub(12, f"copies: /mirror/hana: busy; held by {detail} (mirror process check)",
                               "rsync error: code 12")
        self.add_mirror_refusal_result('    exit "$rsync_status"', "$*",
                                       {"check": "mirror process check", "processes": detail})

        result = self.command(separate_stderr=True)

        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertIn("mac_test: no command started on the Mac. "
                      + "The claim stays until a check proves that the Mac is clear.\n", result.stderr)
        self.assertNotIn("frees its build folder by itself", result.stderr)
        self.assert_wire("declined", "busy")
        self.assertEqual(self.wire_result().get("holder"), f"mirror processes: {detail}")
        self.assertEqual(holder.read_text(), "clearance lost")
        self.assertTrue(self.claim_file.exists())
        claim = cast(claim_state.RunRecord, json.loads(self.claim_file.read_text()))
        pending = claim_state.claim_pending_start(
            claim_state.StatePaths(self.state_directory, "mac"), self.claim_file, claim)
        self.assertEqual(pending.read_text(), offload.MIRROR_OBSERVATION_ONLY)

    def test_busy_mirror_process_keeps_the_claim_when_clearance_is_unconfirmed(self) -> None:
        self.check_busy_mirror_process(cut_link=False)

    def test_busy_mirror_process_with_a_lost_clear_order_names_the_check(self) -> None:
        self.check_busy_mirror_process(cut_link=True)

    def test_live_claim_blocks_a_second_holder_after_the_first_holder_exits(self) -> None:
        claimed = self.state_command("claim", "--pid", str(os.getpid()), "--what", "first tests",
                                     "--worktree", str(self.repository), "--remote", self.config["host"],
                                     "--claim-id", "first", "--episode", "first", "--attempt", "attempt",
                                     "--identity", "--session", self.environment["CLAUDE_SESSION_NAME"],
                                     "--mac-repository", json.dumps(self.mac_repository().record()))
        self.assertEqual(claimed.returncode, 0, claimed.stdout + claimed.stderr)
        claim = claim_state.read_run(self.claim_file)
        assert not isinstance(claim, claim_state.NoRun)
        self.assertEqual(claim.get("remote_host"), self.config["host"])
        scope = claim_state.claim_fence_scope_key(self.claim_file, claim)
        state = offload.fixed_folder_record(claim_state.claim_identity(claim), "mac", scope).path
        command = shlex.join(["py", "mac_queue_run.py", "hold-offload-folder", "mac", "hana", "verify", str(state)])
        holder = self.stub_directory / "fixed-folder-holder"
        first = RUN_SUBPROCESS([str(holder), command], input="+", text=True, capture_output=True,
                               env=self.environment, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(first.returncode, 1, first.stdout + first.stderr)
        record = Path(self.environment["HOME"]) / state
        marker = build_folders.copy_keep_file(Path(record.read_text().strip()))
        paths = (self.claim_file, marker, record, record.with_suffix(".lock"))

        def saved_state() -> list[tuple[int, bytes]]:
            return [(path.stat().st_ino, path.read_bytes()) for path in paths]

        before = saved_state()
        with mock.patch.object(offload, "remote_fixed_folder", wraps=offload.remote_fixed_folder) as start:
            result = self.command(assigned_adapter=True)
            start.assert_not_called()
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_wire("declined", "busy")
        self.assertEqual(self.wire_result().get("holder"), "first tests")
        self.assertEqual(saved_state(), before)

    def test_fixed_mac_holder_reports_held_when_ssh_exits_zero(self) -> None:
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n")
        identity = claim_state.ClaimIdentity("old", "episode", "attempt")
        state = offload.fixed_folder_record(identity, "mac", "another-scope").path
        command = shlex.join(["py", "mac_queue_run.py", "hold-offload-folder", "mac", "hana", "verify", str(state)])
        holder = self.stub_directory / "fixed-folder-holder"
        first = RUN_SUBPROCESS([str(holder), command], input="+", text=True, capture_output=True,
                               env=self.environment, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(first.returncode, 1, first.stdout + first.stderr)
        record = Path(self.environment["HOME"]) / state
        with record.with_suffix(".lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            reply = RUN_SUBPROCESS([str(self.bin_directory / "ssh"), "mac", command],
                                   input="", text=True, capture_output=True,
                                   env=self.environment, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(reply.returncode, 0, reply.stdout + reply.stderr)
            self.assertTrue(reply.stdout.startswith("build_folder_held="), reply.stdout)
            result = self.command()
        self.assert_declined(result, "busy")
        self.assertTrue(record.exists())
        self.assertEqual(self.events_for("rsync"), [])

    def test_malformed_fixed_folder_refusal_declines_with_a_state_error(self) -> None:
        _ = self.install_fixed_folder_ssh(drop_clearance=False)
        ssh = self.bin_directory / "ssh"
        handler = ssh.read_text()
        for reply in ("build_folder_held=\n", 'build_folder_held="truncated\n',
                      'build_folder_held="no newline"', "build_folder_held={}\n",
                      'build_folder_held=""\n'):
            with self.subTest(reply=reply):
                source = handler.replace('print("build_folder="', f'sys.stdout.write({reply!r})\nsys.exit(0)\nprint("build_folder="')
                _ = ssh.write_text(source)
                result = self.command()
                issue = "invalid" if reply.endswith("\n") else "incomplete"
                self.assertEqual(result.returncode, 75, result.stdout)
                self.assertTrue(result.stdout.endswith(
                    f"mac_test: not running on the Mac (the remote host sent an {issue} build folder refusal (SSH exited 0))\n"),
                    result.stdout)
                self.assertNotIn("mac_test: running on the Mac", result.stdout)
                self.assert_wire("declined", "state")
                self.assertFalse(self.claim_file.exists())
                self.assertEqual(self.events_for("rsync"), [])

    def test_passed_mac_build_without_cleanup_report_releases_the_fixed_folder(self) -> None:
        self.fixture["run_cleanup_line"] = ""

        with self.held_completion_fence(release_on_check=True):
            result = self.command(verb="build", call_id="fixed-build")

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        self.assertTrue((self.stub_directory / "fence-contended").exists())
        self.assertTrue((self.stub_directory / "scan-ran").exists())
        self.assertNotIn("the fixed build folder clearance is unconfirmed", result.stdout)
        checkout = Path((self.stub_directory / "fixed-checkout").read_text().strip())
        self.assertFalse(build_folders.copy_keep_file(checkout).exists())
        self.assertFalse(self.claim_file.exists())
        rows = [cast(dict[str, object], json.loads(line))
                for path in (self.root / "buildlog").glob("*/*.jsonl")
                for line in path.read_text().splitlines()]
        attempt, = (row for row in rows if row.get("kind") == "ssh_attempt" and row.get("call_id") == "fixed-build")
        self.assertEqual(attempt["cleanup"], "confirmed")
        self.assertEqual(attempt["unresolved_count"], 0)

    def test_passed_mac_build_keeps_a_fence_held_past_the_cleanup_deadline(self) -> None:
        self.fixture["run_cleanup_line"] = ""
        self.config["leftover_timeout_s"] = "2"
        self.sync_config()

        with self.held_completion_fence(release_on_check=False):
            result = self.command(verb="build")

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        self.assertIn("timed out", result.stdout)
        self.assertIn("the fixed build folder clearance is unconfirmed", result.stdout)
        self.assertTrue((self.stub_directory / "fence-contended").exists())
        self.assertFalse((self.stub_directory / "scan-ran").exists())
        checkout = Path((self.stub_directory / "fixed-checkout").read_text().strip())
        self.assertTrue(build_folders.copy_keep_file(checkout).exists())
        self.assertTrue(self.claim_file.exists())

    def test_claim_release_without_a_remote_scan_leaves_cleanup_unconfirmed(self) -> None:
        result = self.command(verb="build", call_id="no-scan")

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse(self.claim_file.exists())
        self.assertEqual(self.leftover_events(), [])
        rows = [cast(dict[str, object], json.loads(line))
                for path in (self.root / "buildlog").glob("*/*.jsonl")
                for line in path.read_text().splitlines()]
        attempt, = (row for row in rows if row.get("kind") == "ssh_attempt" and row.get("call_id") == "no-scan")
        self.assertEqual(attempt["completion"], "confirmed")
        self.assertEqual(attempt["cleanup"], "unconfirmed")
        self.assertIsNone(attempt["unresolved_count"])

    def test_fixed_mac_holder_refuses_the_old_mirror_suffix(self) -> None:
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n")
        state = Path("dispatch/old-coordinator.folder")
        command = shlex.join(["py", "mac_queue_run.py", "hold-offload-folder", "mac",
                              f"hana/{FIXTURE_MIRROR_ROOT}/hana", "verify", str(state)])

        result = RUN_SUBPROCESS([str(self.stub_directory / "fixed-folder-holder"), command],
                               input="+\n", text=True, capture_output=True, env=self.environment,
                               timeout=TEST_HANG_GUARD_SECS)

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("the offload request must name only a repository", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse((Path(self.environment["HOME"]) / state).exists())
        self.assertFalse((self.build_root / "hana/mac").exists())

    def test_fixed_mac_holder_saves_no_record_without_acknowledgement(self) -> None:
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n")
        checkout = self.build_root / "hana/mac"
        state = Path("dispatch/unacknowledged.folder")
        command = shlex.join(["py", "mac_queue_run.py", "hold-offload-folder", "mac", "hana", "verify", str(state)])

        result = RUN_SUBPROCESS([str(self.stub_directory / "fixed-folder-holder"), command],
                               input="", text=True, capture_output=True, env=self.environment,
                               timeout=TEST_HANG_GUARD_SECS)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["build_folder=" + json.dumps(str(checkout))])
        self.assertFalse((Path(self.environment["HOME"]) / state).exists())
        self.assertFalse(build_folders.copy_keep_file(checkout).exists())

    def test_fixed_mac_offload_reuses_the_target_after_the_holder_dies(self) -> None:
        self.environment["CLAUDE_SESSION_NAME"] = "fixture offload recovery"
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-repository\n")
        fixed = self.build_root / "hana/mac/target"
        fixed.mkdir(parents=True)
        _ = (fixed / "warm").write_bytes(b"Cargo output")
        inode = fixed.stat().st_ino
        marker = build_folders.copy_keep_file(fixed.parent)
        stub = FIXED_FOLDER_HOLDER.replace(
            '        (fixture / "fixed-checkout").write_text(text)',
            f'''        (fixture / "fixed-checkout").write_text(text)
    if path == Path({str(marker)!r}):
        import signal

        os.kill(os.getpid(), signal.SIGKILL)''',
        )
        holder = self.stub_directory / "fixed-folder-holder"
        self.write_executable(holder, stub)

        interrupted = self.process_command()
        self.assertEqual(interrupted.returncode, os.EX_TEMPFAIL, interrupted.stdout)
        self.assertEqual(self.events_for("rsync"), [])
        self.assertTrue(marker.is_file(), interrupted.stdout + interrupted.stderr)
        claim = claim_state.read_run(self.claim_file)
        assert not isinstance(claim, claim_state.NoRun)
        self.assertTrue(claim_state.claim_owner_ended(claim))
        paths = claim_state.StatePaths(self.state_directory, "mac", platform="macos")
        pending = claim_state.claim_pending_start(paths, self.claim_file, claim)
        self.assertTrue(pending.is_file())
        selectors = self.stub_directory / "selectors"
        selectors.mkdir()
        self.write_executable(selectors / "pgrep", "raise SystemExit(1)\n")
        self.write_executable(selectors / "lsof", "raise SystemExit(0)\n")
        self.write_executable(selectors / "sleep", "raise SystemExit(0)\n")
        self.fixture["selector_shell"] = "sh"
        self.sync_fixture()
        with mock.patch.dict(os.environ, self.environment, clear=True):
            released = mac_test.release_exact_claims(paths, claim["pid"], claim_state.claim_identity(claim),
                str(self.config_path), remote_work=mac_test.EndStoppedWork(HANA))
        self.assertIsInstance(released, mac_test.ClaimsReleased)
        self.assertFalse(self.claim_file.exists())
        self.assertFalse(pending.exists())
        self.assertFalse(marker.exists())
        self.write_executable(holder, FIXED_FOLDER_HOLDER)

        result = self.command()

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        self.assertEqual(fixed.stat().st_ino, inode)
        self.assertEqual((fixed / "warm").read_bytes(), b"Cargo output")
        self.assertTrue(self.events_for("rsync"))

    def test_fixed_mac_offload_uses_one_folder_for_copy_run_and_fetch(self) -> None:
        checkout, holder = self.install_fixed_folder_ssh(drop_clearance=False)
        result = self.command(runner_options=("--fetch", "report"))
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(holder.read_text(), "released")
        copied, fetched = self.events_for("rsync")
        self.assertIn(f":{shlex.quote(str(checkout))}/", copied["args"][-1])
        self.assertIn(shlex.quote(str(checkout / "report")), fetched["args"][-2])
        ran = next(event["args"][-1] for event in self.events_for("ssh") if "lint nextest" in event["args"][-1])
        self.assertIn(f"cd {shlex.quote(str(checkout))}", ran)
        self.assertIn(f"CARGO_BUILD_BUILD_DIR={shlex.quote(str(checkout / 'target'))}", ran)

    def test_offload_uses_the_fixed_holder_when_the_local_form_is_per_unit(self) -> None:
        checkout, holder = self.install_fixed_folder_ssh(drop_clearance=False)
        _ = write_config_fixture(self.root / "build_folders.conf", "forms.build.mac=per-unit\n")

        result = self.command()

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(holder.read_text(), "released")
        copied, = self.events_for("rsync")
        self.assertIn(f":{shlex.quote(str(checkout))}/", copied["args"][-1])
        self.assertFalse(self.claim_file.exists())

    def test_source_copy_interrupt_releases_claim_after_fixed_folder_clearance(self) -> None:
        _, holder = self.install_fixed_folder_ssh(drop_clearance=False)
        capture = offload.ProcessController.capture_copy

        def interrupt_copy(controller: offload.ProcessController, arguments: Sequence[str],
                           deadline: command_capture.CommandDeadline = command_capture.NO_COMMAND_TIME_LIMIT
                           ) -> command_capture.CapturedCommandResult:
            if arguments[0] == "rsync":
                self.assertEqual(holder.read_text(), "held")
                self.assertTrue(self.claim_file.exists())
                raise offload.OffloadInterrupted(signal.SIGTERM)
            return capture(controller, arguments, deadline)

        with mock.patch.object(offload.ProcessController, "capture_copy", interrupt_copy):
            result = self.command()

        self.assertEqual(result.returncode, 128 + signal.SIGTERM, result.stdout)
        self.assertEqual(holder.read_text(), "released")
        self.assertFalse(self.claim_file.exists())

    def test_stalled_transfers_report_failure(self) -> None:
        self.config["probe_timeout_s"] = "0.5"
        self.sync_config()
        write_mac_target_registry(self.root, self.config_path.name, stall_timeout_seconds=1)
        for program in ("rsync", "ssh"):
            executable = self.bin_directory / program
            executable.unlink()
            write_stdlib_tool(executable, r"""
import os
from pathlib import Path
import select
import sys

name = Path(sys.argv[0]).name
arguments = sys.argv[1:]
if name == "ssh" and "fetch_kib=" in arguments[-1]:
    print("fetch_kib=12\nrc=0")
    raise SystemExit(0)
Path(os.environ["TRANSFER_MARKER"]).write_text(name)
for argument in arguments:
    if argument.startswith("--timeout="):
        timeout = int(argument.split("=", 1)[1])
        if 0 < timeout <= 1:
            select.select([], [], [], timeout)
            print("I/O timeout", file=sys.stderr)
            raise SystemExit(30)
select.select([], [], [], 2)
""")
        marker = self.root / "transfer"
        environment = {**self.environment, "TRANSFER_MARKER": str(marker)}
        folder = offload.HeldOffloadFolder(self.root / "build/hana/mac")
        self.addCleanup(offload.offload_fixed_folder.reset, offload.offload_fixed_folder.set(folder))
        with mock.patch.dict(os.environ, environment, clear=True):
            config = eligibility.read_config(self.config_path)
            request = offload.OffloadRequest(
                self.repository, "hana", "timeout", offload.NO_RESULT_FILE, (), owner="verify",
                holder_session="fixture", fetch=offload.FetchFolder("output"))
            for operation, expected_program in (
                ("scripts", "rsync"), ("stamp", "ssh"), ("mirror", "rsync"), ("fetch", "rsync"),
            ):
                with self.subTest(operation=operation):
                    marker.unlink(missing_ok=True)
                    controller = offload.ProcessController()
                    controller.claim_identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
                    if operation in ("scripts", "stamp"):
                        self.check_stalled_script_transfer(controller, config, stamp=operation == "stamp")
                    elif operation == "mirror":
                        self.assertFalse(offload.copy_tree(controller, config, request, HANA))
                        self.assertIn("I/O timeout", controller.copy_failure_detail)
                    else:
                        self.assertEqual(offload.fetch_folder(controller, config, request),
                                         offload.FetchFailed("the folder copy from the Mac failed"))
                        self.assertEqual(list((self.state_directory / "fetched").iterdir()), [])
                    self.assertEqual(marker.read_text(), expected_program)

    def test_waiter_hands_relative_path_claim_to_runner_for_cleanup_only(self) -> None:
        assignment = self.assignment_options(self.repository, "nextest", self.config_path, ())
        retained = self.write_kept_claim(legacy=True)
        claim_file = self.claim_file.rename(self.claim_file.with_name("saved-legacy.json"))
        _ = claim_file.write_text(json.dumps({**retained, "worktree": ".", "repo_name": "hana"}))
        reservation = self.root / "reservation"
        identity = self.root / "reservation.identity"
        waiter = str(os.getpid())
        result = invoke_cli(build_targets, build_targets.main, [
            "reserve", *assignment, "--repo-root", str(self.repository), "--package", "hana",
            "--kind", "test", "--pid", waiter, "--reservation-file", str(reservation),
            "--claim-identity-file", str(identity),
        ], self.environment, self.root,
            environment_lock=caller_admission(self, self.root, self.environment).loop_access)
        self.assertEqual(result.returncode, 13, result.stdout + result.stderr)
        target, settings = reservation.read_text().rstrip("\n").split("\t")
        claim_id, episode, attempt, session = identity.read_text().rstrip("\n").split("\t")

        missing = self.repository
        _ = missing.rename(self.root / "former-checkout")
        selectors = self.stub_directory / "selectors"
        selectors.mkdir()
        self.write_executable(selectors / "pgrep", "raise SystemExit(1)\n")
        self.write_executable(selectors / "lsof", f"print('p41\\nn/home/fixture/{FIXTURE_MIRROR_ROOT}/old-mirror')\n")
        self.write_executable(selectors / "sleep", "raise SystemExit(0)\n")
        # The fixture names the leftover command, so the test reads no live process.
        self.write_executable(selectors / "ps", "print('fixture-leftover --run')\n")
        self.fixture["selector_shell"] = "sh"
        self.sync_fixture()
        result = self.command(repository=missing, subprocess_cli=True, assigned_adapter=True, settings=Path(settings), runner_options=(
            *assignment, "--claim-owner-pid", waiter, "--claim-id", claim_id,
            "--episode", episode, "--attempt", attempt, "--claim-session", session,
        ))
        self.assertEqual(result.returncode, 75, result.stdout)
        label = "Mac" if target == "mac" else target
        self.assertTrue(result.stdout.endswith(f"mac_test: not running on the {label} (busy)\n"), result.stdout)
        self.assert_wire("declined", "busy")
        self.assertTrue(claim_file.exists())
        given = claim_state.read_run(claim_file)
        assert not isinstance(given, claim_state.NoRun)
        self.assertEqual((given["pid"], given["proc_start"]), (retained["pid"], retained["proc_start"]))
        cleanup, = self.leftover_events()
        self.assertEqual(self.events(), [cleanup])
        adopted = cleanup.get("claim")
        self.assertIsNotNone(adopted)
        assert adopted is not None
        self.assertNotEqual(adopted["pid"], int(waiter))
        self.assertEqual(adopted["claim_id"], retained["claim_id"])
        self.assertEqual(adopted["worktree"], ".")
        self.assertEqual(adopted["remote_host"], retained["remote_host"])
        script = cleanup["args"][-1]
        self.assertNotIn("kill ", script)
        # The leftover carries no run token, so it gets no signal, and the cleanup names it.
        self.assertEqual((self.stub_directory / "selector-answer").read_text().splitlines(),
                         ["leftover_unended pid=41 command=fixture-leftover --run", "leftovers=1", "rc=0"])

    def test_claim_stub_preserves_the_host_and_worktree_during_cleanup_handoff(self) -> None:
        kept = self.write_kept_claim(legacy=True)
        _ = self.claim_file.write_text(json.dumps({**kept, "worktree": "older-path", "cleanup_pending": True}))
        (self.stub_directory / "finish-claim").touch()
        result = subprocess.run([sys.executable, "-c", CLAIM_STUB, "claim", "--from-pid", str(kept["pid"]),
            "--pid", str(os.getpid()), "--what", "new check", "--worktree", str(self.repository),
            "--remote", "new-mac", "--claim-id", kept["claim_id"], "--episode", kept["episode"],
            "--attempt", kept["attempt"], "--session", kept["submitting_session"]],
            cwd=Path(offload.__file__).parents[2], env=self.environment, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 13, result.stderr)
        self.assertIn(f"leftovers: {kept['remote_host']}\n", result.stdout)
        saved = self.remote_claim()
        self.assertEqual((saved["remote_host"], saved["worktree"], saved["pid"]),
                         (kept["remote_host"], "older-path", os.getpid()))

    def test_wait_claim_decline_prints_the_child_status_and_failed_check(self) -> None:
        result = self.command(runner_options=(
            "--claim-owner-pid", str(os.getpid()), "--claim-id", "missing-claim",
            "--episode", "wait-episode", "--attempt", "wait-attempt",
        ))
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertIn("mac_test: not running on the Mac (state: claim child exited 12: "
                      + "cannot adopt the Mac claim: no reservation)", result.stdout)
        self.assert_wire("declined", "state")
        self.assertEqual(self.events(), [])

    def test_remote_build_target_directory_reaches_the_result_file(self) -> None:
        self.use_fixture_probe()
        self.write_portable_workspace()
        stub = self.bin_directory / "command-stub"
        _ = stub.write_text(stub.read_text().replace("$remote == *'lint doc'*",
            "$remote == *'lint doc'* || $remote == *'lint build'*"))
        self.fixture["run_status_line"] = "build_target_directory=/remote/cargo output\nmac_exit=0"
        self.sync_fixture()
        result = self.command("--workspace", "--bins", verb="build")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("build_target_directory=/remote/cargo output\n", self.result_path.read_text())

    def test_configuration_declines_before_claiming(self) -> None:
        self.mac_enabled: str = "off"
        self.sync_config()
        self.assert_declined(self.command(assigned_adapter=True), "off")
        self.assertEqual(self.events(), [])

        self.mac_enabled = "on"
        self.sync_config()
        registry = self.config_path.with_name("build_targets.conf")
        active_registry = registry.read_text()
        _ = registry.write_text("".join(line for line in active_registry.splitlines(keepends=True)
                                        if not line.startswith("lanes.mac.hana=")))
        self.assert_declined(self.command(assigned_adapter=True), "repo")
        self.assertEqual(self.events(), [])

        _ = registry.write_text(active_registry)
        self.config["linux_only.hana"] = "hana,platform_only"
        self.sync_config()
        self.assert_declined(self.command(assigned_adapter=True), "linux_only")
        self.assertEqual(self.events(), [])

    def test_assigned_offload_reaches_the_claim_with_the_mac_switch_off(self) -> None:
        self.mac_enabled = "off"
        self.sync_config()
        request = offload.OffloadRequest(self.repository, "hana", "call", offload.NO_RESULT_FILE, (), "", "")
        scope = claim_state.RepositoryScope("hana", HANA.key)
        assignment = placement.PlacementAssignment("episode", "attempt", placement.PlacementDestination(
            "mac", "mac", "fixture-mac", scope), execution_identity.SourceKeyKnown("source"),
            placement.SubmittingOwner("fixture", 1, "start"), NoOwningSession(), time.time())
        started = time.monotonic()
        controller = offload.ProcessController()
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(copies, "remote_lease", return_value=nullcontext()),
              mock.patch.object(offload, "leased_offload", return_value=offload.declined("state", started)) as claim):
            config = eligibility.read_config(self.config_path)
            result = offload.run_offload(controller, config, request, started)
            assert isinstance(result, offload.DeclinedMacRun), result
            self.assertEqual(result.reason, "off")
            claim.assert_not_called()

            assigned = replace(request, placement=offload.AssignedOffloadRequest(assignment))
            result = offload.run_offload(controller, config, assigned, started)
            assert isinstance(result, offload.DeclinedMacRun), result
            self.assertEqual(result.reason, "state")
            claim.assert_called_once()

    def test_directory_outside_git_declines_as_unknown_repository(self) -> None:
        # The queue reads the repository of the command kind and refuses a folder outside Git (List 2760).
        reply = self.fixture_placement(self.unknown_directory, "nextest", eligibility.DEFAULT_MAC_SETTINGS, ())
        assert isinstance(reply, wire.DispatchStatus), reply
        self.assertEqual(reply.retry, placement.DoNotRetry("repo"))
        self.assertEqual(self.events(), [])


if __name__ == "__main__":
    _ = unittest.main()
