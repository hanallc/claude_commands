"""Offload cleanup leftovers contracts."""

from __future__ import annotations

from collections.abc import Sequence
import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import cast, override
import unittest
from unittest import mock
from scripts.mac_test import command_capture, offload_folder_record
from scripts.build_queue.admission_test_support import caller_admission
from scripts.lib import build_folders
from scripts.mac_test import claim_state, eligibility, offload
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE_SECONDS, write_config_fixture
from scripts.mac_test.offload_test_commands import SELECTOR_STUB, write_shell
from scripts.mac_test.offload_test_support import SelectorEvent, write_mac_target_registry
from scripts.mac_test.offload_cleanup_test_support import SeededCleanupFixture


SETTLE_RECEIVED_FENCE = r'''
        settle=${remote##*$'\nexec 8<&-\n'}
        tail=$'\nexit "$dispatch_status"\n) 2>&1'
        if [[ $settle == "$remote" || $settle != *"$tail" ]]; then
            printf 'The fixture run has no fence settlement command.\n' >&2
            exit 99
        fi
        /bin/bash -c "${settle%"$tail"}"
'''


class RunnerFenceCommandTests(unittest.TestCase):
    def test_mac_runner_command_pins_the_fence_descriptor(self) -> None:
        identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
        # Pin all command bytes, including the export that appends fd 8 to COPIES_MIRROR_LEASE_FDS.
        for scope, expected in (
            ("run", "aa974597e6540faa1cbf8dc1baebb63e907ce18c922dbde6eeb047c3f48e70b9"),
            ("claims/alpha.json", "c3181a778303aee368b2265286886e714c29e5440771649982f9c4f17e7620bc"),
        ):
            with self.subTest(scope=scope):
                command = offload.fenced_start_command(identity, "mac", "printf 'mac_exit=42\\n'", scope_key=scope)
                self.assertEqual(hashlib.sha256(command.encode()).hexdigest(), expected)


class OffloadCommandTests(SeededCleanupFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        stub = self.bin_directory / "command-stub"
        source = stub.read_text()
        # Execute the received fence command with the fake verdict.
        start = source.index("        # The startup hook gives the settle start")
        end = source.index("\nSETTLE_FENCE\n", start) + len("\nSETTLE_FENCE\n")
        _ = stub.write_text(source[:start] + SETTLE_RECEIVED_FENCE + source[end:])

    def test_fence_holder_diagnostic_preserves_the_test_verdict(self) -> None:
        self.assert_fence_holder_preserves_verdict(42, "failed")

    def test_pending_fence_preserves_a_pass(self) -> None:
        self.assert_fence_holder_preserves_verdict(0, "passed")

    def assert_fence_holder_preserves_verdict(self, status: int, verdict: str) -> None:
        stream = offload.ProcessController.stream_mac_run

        def remote_run(controller: offload.ProcessController, arguments: Sequence[str],
                       cleanup_limit: offload.CleanupAfterVerdict | offload.CleanupOnly
                       | command_capture.NoCommandTimeLimit = command_capture.NO_COMMAND_TIME_LIMIT) -> offload.RemoteRunStatus:
            command = arguments[-1]
            if arguments[0] != "ssh" or "exec 8<&-" not in command:
                return stream(controller, arguments, cleanup_limit)
            command = command.removeprefix("(\n").removesuffix("\n) 2>&1")
            identity = controller.claim_identity
            assert isinstance(identity, claim_state.ClaimIdentity)
            key = offload.pending_start_key(identity)
            self.assertEqual(command.split("exec 8<&-\n", 1)[1], 'exit "$dispatch_status"')
            self.assertNotIn("fence_holders", command)
            lines = (f"dispatch_mac_verdict={key} mac_exit={status}\nmac_exit={status}\n"
                     f"mac_cleanup=skipped\ndispatch_start_pending={key}\n")
            return stream(controller, ["/bin/sh", "-c", 'printf "%s" "$1"', "fence", lines], cleanup_limit)

        with mock.patch.object(offload.ProcessController, "stream_mac_run", remote_run), \
             mock.patch.object(offload, "settle_pending_start") as settle:
            result = self.command("--no-fail-fast", direct_placement=True, separate_stderr=True)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        self.assertIn("the fixed build folder clearance is unconfirmed", result.stderr)
        settle.assert_not_called()
        self.assertEqual(self.leftover_events(), [])
        self.assert_wire(verdict, "")
        self.assertEqual(self.remote_claim()["remote_host"], "mac")
        dispatch = Path(self.environment["HOME"]) / ".local/state/mac-test/dispatch-fences"
        record, = dispatch.rglob("*.folder")
        self.assertTrue(record.with_suffix(".lock").is_file())
        self.assertTrue(build_folders.copy_keep_file(Path(record.read_text().strip())).is_file())

    def command_with_changed_cleanup_timeout(self, value: str) -> subprocess.CompletedProcess[str]:
        self.config["leftover_timeout_s"] = "10"
        self.sync_config()
        _ = write_config_fixture(self.root / "transport-mac.conf", self.config_path.read_text(), template="mac_test")
        write_mac_target_registry(self.root, "transport-mac.conf")
        settings = self.root / "cleanup-settings.conf"
        configuration = self.config_path.read_text()
        _ = settings.write_text(configuration)
        self.fixture["run_cleanup_line"] = ""
        self.sync_fixture()
        stream = offload.ProcessController.stream_mac_run

        def change_settings(controller: offload.ProcessController, arguments: Sequence[str],
                            cleanup_limit: offload.CleanupAfterVerdict | offload.CleanupOnly
                            | command_capture.NoCommandTimeLimit = command_capture.NO_COMMAND_TIME_LIMIT) -> offload.RemoteRunStatus:
            answer = stream(controller, arguments, cleanup_limit)
            # Keep the admission fixture configuration valid during later passes.
            _ = settings.write_text(configuration.replace(
                "leftover_timeout_s=10\n", f"leftover_timeout_s={value}\n"))
            return answer

        with mock.patch.object(offload.ProcessController, "stream_mac_run", change_settings):
            return self.command(settings=settings, separate_stderr=True)

    def test_completed_run_reads_the_cleanup_timeout_after_execution(self) -> None:
        with mock.patch.object(offload, "read_leftovers", wraps=offload.read_leftovers) as cleanup:
            result = self.command_with_changed_cleanup_timeout("23")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_wire("passed", "")
        self.assertEqual(cleanup.call_count, 1)
        connection = cast(eligibility.SshConnectionSettings, cleanup.call_args.args[0])
        self.assertEqual(connection.leftover_timeout_s, 23)
        self.assertEqual(len(self.leftover_events()), 1)
        self.assertFalse(self.claim_file.exists())
        self.assertNotIn("Traceback", result.stdout + result.stderr)

    # One test for each value: the kept claim keeps the Mac grant of its case open, so the cases cannot share one queue.
    def test_completed_run_keeps_the_claim_when_the_cleanup_timeout_is_broken(self) -> None:
        self.assert_unusable_cleanup_timeout_keeps_the_claim("broken")

    def test_completed_run_keeps_the_claim_when_the_cleanup_timeout_is_zero(self) -> None:
        self.assert_unusable_cleanup_timeout_keeps_the_claim("0")

    def test_completed_run_keeps_the_claim_when_the_cleanup_timeout_is_nan(self) -> None:
        self.assert_unusable_cleanup_timeout_keeps_the_claim("nan")

    def assert_unusable_cleanup_timeout_keeps_the_claim(self, value: str) -> None:
        self.reset_leftover_case()
        result = self.command_with_changed_cleanup_timeout(value)
        admission = caller_admission(self, self.root, self.environment)
        # Force the settings read that raced the command's completion.
        with admission.loop_turn():
            self.assertTrue(admission.server.placement_requests)
            for request in admission.server.placement_requests.values():
                for candidate in request.constraints.candidates:
                    _ = admission.server.host_evidence_key(request, candidate.destination)
            _ = admission.run_pass()
        self.assertEqual(eligibility.read_connection_settings(self.config_path).leftover_timeout_s, 10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_wire("passed", "")
        self.assertTrue(self.claim_file.exists())
        self.assertEqual(self.remote_claim()["remote_host"], "mac")
        self.assertEqual(self.leftover_events(), [])
        self.assertIn("leftover_timeout_s", result.stderr)
        self.assertIn("stays busy", result.stderr)
        self.assertNotIn("Traceback", result.stdout + result.stderr)

    def test_leftover_check_uses_connection_settings_and_the_recorded_host(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, self.environment)))
        connection = eligibility.SshConnectionSettings("current-host", 7, 19, UNREACHABLE_WAIT_FIXTURE_SECONDS)
        repository = eligibility.KnownRepository("hana")
        response = subprocess.CompletedProcess(["ssh"], 0, "leftovers=0\nrc=0\n", "")
        with mock.patch.object(subprocess, "run", return_value=response) as run:
            result = offload.check_leftovers(connection, "retained-host", repository)
        self.assertEqual(result, offload_folder_record.LeftoversEnded())
        arguments = cast(list[str], run.call_args.args[0])
        self.assertEqual(arguments[-2], "retained-host")
        self.assertNotIn("current-host", arguments)
        self.assertIn("ConnectTimeout=7", arguments)
        self.assertEqual(arguments[-1], offload.leftover_check_script(
            repository, mode=offload.LeftoverCheckMode.SIGNAL_MIRROR_PROCESSES))
        self.assertEqual(run.call_args.kwargs["timeout"], 19)

    def test_connection_reader_ignores_execution_values_and_reads_changes_at_use(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, self.environment)))
        self.config["free_floor_gib"] = "broken"
        self.config["host"] = "first-host"
        self.config["connect_timeout_s"] = "7"
        self.config["leftover_timeout_s"] = "19"
        self.sync_config()
        self.assertEqual(eligibility.read_connection_settings(self.config_path),
                         eligibility.SshConnectionSettings("first-host", 7, 19, UNREACHABLE_WAIT_FIXTURE_SECONDS))
        self.config["host"] = "second-host"
        self.config["connect_timeout_s"] = "8"
        self.config["leftover_timeout_s"] = "21"
        self.sync_config()
        self.assertEqual(eligibility.read_connection_settings(self.config_path),
                         eligibility.SshConnectionSettings("second-host", 8, 21, UNREACHABLE_WAIT_FIXTURE_SECONDS))

    def test_unconfirmed_cleanup_checks_leftovers_before_release_and_keeps_test_result(self) -> None:
        self.fixture["run_cleanup_line"] = ""
        self.fixture["run_ssh_status"] = 255
        for status in (0, 42):
            outcomes = ("clean", "remaining") if status else ("clean", "remaining", "missing_status", "ssh_error")
            for outcome in outcomes:
                with self.subTest(status=status, outcome=outcome):
                    self.reset_leftover_case()
                    self.fixture["run_status_line"] = f"mac_exit={status}"
                    self.set_leftover_answer(outcome)
                    result = self.process_command(separate_stderr=True)
                    self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                    self.assert_wire("passed" if status == 0 else "failed", "")
                    self.assertEqual(result.stdout.count("Mac build output cleanup unconfirmed\n"), 1)
                    checks = self.leftover_events()
                    self.assertEqual(len(checks), 1)
                    self.assertTrue(checks[0]["claimed"], checks[0])
                    self.assert_leftover_selectors(checks[0]["args"][-1])
                    if outcome == "clean":
                        self.assertFalse(self.claim_file.exists())
                    else:
                        self.assert_claim_is_kept()
                        self.assert_leftover_diagnostic(result.stderr, outcome)

    def test_run_time_includes_remote_cleanup(self) -> None:
        self.fixture["run_lines"] = [
            {"stream": "stdout", "text": "partial output"}
        ]
        self.fixture["run_status_reported"] = True
        self.fixture["run_cleanup_line"] = ""
        self.sync_fixture()
        result = self.command_with_cleanup_clock()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("partial output\n", result.stdout)
        self.assertIn("Mac build output cleanup unconfirmed\n", result.stdout)
        wire = self.wire_result()
        self.assertEqual(wire["mac"], "passed")
        self.assertEqual(wire["reason"], "")
        recorded_seconds = float(wire["seconds"])
        self.assertEqual(recorded_seconds, 8.0)
        self.assertFalse(self.claim_file.exists())
        cleanup_events = [
            event
            for event in self.events_for("ssh")
            if "select_leftovers()" in event["args"][-1]
        ]
        self.assertEqual(len(cleanup_events), 1, self.events())
        cleanup = cleanup_events[0]
        self.assertTrue(cleanup["claimed"], cleanup)
        self.assert_leftover_selectors(cleanup["args"][-1])

    def test_run_keeps_claim_when_leftover_check_does_not_prove_completion(self) -> None:
        self.fixture["run_status_reported"] = True
        self.fixture["run_cleanup_line"] = ""
        for outcome in ("remaining", "missing_status", "early_status", "duplicate_count", "bare_cr", "timeout", "ssh_error"):
            with self.subTest(outcome=outcome):
                self.reset_leftover_case()
                self.set_leftover_answer(outcome)
                result = self.command_with_cleanup_clock(separate_stderr=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assert_wire("passed", "")
                self.assertIn("Mac build output cleanup unconfirmed\n", result.stdout)
                self.assert_leftover_diagnostic(result.stderr, outcome)
                self.assert_claim_is_kept()
                self.assertEqual(len(self.leftover_events()), 1)
                self.assert_leftover_selectors(self.leftover_events()[0]["args"][-1])
                self.assertEqual(float(self.wire_result()["seconds"]), 13.0 if outcome == "timeout" else 8.0)

    def test_leftover_selectors_complete_under_sh_and_zsh_before_releasing_claim(self) -> None:
        selectors = self.stub_directory / "selectors"
        selectors.mkdir()
        for name in ("pgrep", "lsof", "sleep"):
            write_shell(selectors / name, SELECTOR_STUB)
        self.fixture["run_status_reported"] = True
        self.fixture["run_cleanup_line"] = ""
        self.config["leftover_timeout_s"] = "300"
        self.sync_config()
        for shell in ("sh", "zsh"):
            for pgrep_status, lsof_status in ((1, 1), (1, 0), (2, 0)):
                with self.subTest(shell=shell, pgrep_status=pgrep_status, lsof_status=lsof_status):
                    self.reset_leftover_case()
                    self.fixture["selector_shell"] = shell
                    self.fixture["selector_pgrep_status"] = pgrep_status
                    self.fixture["selector_lsof_status"] = lsof_status
                    self.sync_fixture()
                    result = self.process_command(separate_stderr=True)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assert_wire("passed", "")
                    cleanup = self.leftover_events()
                    self.assertEqual(len(cleanup), 1)
                    self.assert_leftover_selectors(cleanup[0]["args"][-1])
                    path = self.stub_directory / "selector-events.jsonl"
                    calls = [cast(SelectorEvent, json.loads(line)) for line in path.read_text().splitlines()]
                    names = [call["command"] for call in calls]
                    self.assertIn("pgrep", names)
                    if pgrep_status == 1:
                        self.assertIn("lsof", names)
                    command_pattern, _ = self.fixed_selector_patterns()
                    for call in calls:
                        if call["command"] == "pgrep":
                            self.assertEqual(call["args"], ["-u", str(os.getuid()), "-f", command_pattern])
                        if call["command"] == "lsof":
                            self.assertEqual(call["args"], ["-n", "-P", "-a", "-u", str(os.getuid()), "-d", "cwd", "-Fpn"])
                    answer = (self.stub_directory / "selector-answer").read_text()
                    if pgrep_status == 1 and lsof_status == 0:
                        self.assertNotIn("sleep", names)
                        self.assertEqual(answer.splitlines(), ["leftovers=0", "rc=0"])
                        self.assertFalse(self.claim_file.exists())
                    else:
                        self.assertNotIn("rc=0", answer.splitlines())
                        self.assert_claim_is_kept()
                        self.assert_leftover_diagnostic(result.stderr, "missing_status")



if __name__ == "__main__":
    _ = unittest.main()
