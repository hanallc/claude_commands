"""Check Mac offload retries after a lost folder receipt."""

from __future__ import annotations
from contextlib import ExitStack
from pathlib import Path
import shlex
import shutil
import subprocess
import unittest
from unittest import mock
from scripts.build_queue import admission_protocol as wire, admission_service as service, placement
from scripts.build_queue.admission_test_support import caller_admission, caller_provider_controls
from scripts.buildlog.mac_outcome import OffloadDeclined, offload_record
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test.mac_return_test_support import VerifyMacReturnFixture


class VerifyMacReturnTests(VerifyMacReturnFixture):
    def test_mac_only_waits_when_ssh_closes_before_the_folder_receipt(self) -> None:
        disconnect = "client_loop: send disconnect: Broken pipe\n"
        cases = (
            (255, "", disconnect, "unreachable", False),
            (255, 'build_folder="/Users/build', disconnect, "unreachable", False),
            (127, "", "", "state", False),
            (2, "", "", "state", False),
            (255, 'build_folder="relative"\n', disconnect, "state", False),
            (255, "", "", "state", False),
            (1, "", "", "unreachable", True),
        )
        for status, receipt, diagnostic, expected, silent in cases:
            with self.subTest(status=status, receipt=receipt, silent=silent):
                self.check_real_offload_retry(cut_receipt=True, holder_status=status, receipt=receipt,
                                              diagnostic=diagnostic, expected=expected, silent_holder=silent)

    def test_mac_only_waits_through_a_retry_deadline_after_real_offload_recovery(self) -> None:
        self.check_real_offload_retry(cut_receipt=False)

    def test_mac_only_retries_after_a_lost_clear_order(self) -> None:
        self.check_real_offload_retry(cut_receipt=False, cut_clear_reply=True)

    def test_fetch_returns_the_files_and_keeps_the_target_link(self) -> None:
        git = shutil.which("git")
        assert git is not None
        _ = subprocess.run([git, "init", "-q", str(self.root)], env=self.environment, check=True,
                           timeout=TEST_HANG_GUARD_SECS)
        _ = (self.root / ".git/info/exclude").write_text("/target\n")
        stub = self.bin_directory / "git"
        _ = stub.write_text(stub.read_text().replace(
            """    case "${!#}" in target/*) exit 0 ;; *) exit 1 ;; esac""", f'    exec {shlex.quote(git)} "$@"'))
        output = self.root / "build-output"
        link = self.root / "target"
        _ = link.rename(output)
        built = sorted(output.rglob("*"))
        link.symlink_to(output, target_is_directory=True)
        transport = self.install_real_offload(cut_receipt=False)
        transport.fixture.update(run_lines=[], run_status_reported=True, run_ssh_status=0)
        transport.sync_fixture()

        result = self.verify("test", "sample", "--mac", "needs macOS", "--fetch", "target/shots")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.local_runs(), [])
        fetched, = Path(self.environment["MAC_TEST_STATE_DIR"]).glob("fetched/*/target/shots/shot.png")
        self.assertEqual(fetched.read_text(), "image bytes")
        self.assertEqual(link.readlink(), output)
        self.assertEqual(sorted(output.rglob("*")), built)

    def check_real_offload_retry(self, *, cut_receipt: bool, holder_status: int = 255, receipt: str = "",
                                 diagnostic: str = "", expected: str = "unreachable",
                                 silent_holder: bool = False, cut_clear_reply: bool = False) -> None:
        transport = self.install_real_offload(cut_receipt=cut_receipt)
        if cut_clear_reply:
            (self.runner_state / "cut-clear-reply").touch()
            transport.fixture["rsync_status"] = 23
            transport.sync_fixture()
        transport.clear_events()
        silent = self.runner_state / "silent-holder"
        if silent_holder:
            silent.touch()
            _ = write_config_fixture(Path(self.environment["MAC_TEST_CONFIG"]),
                                     "probe_timeout_s=3\n", template="mac_test")
        else:
            silent.unlink(missing_ok=True)
        _ = (self.runner_state / "folder-receipt").write_text(receipt)
        _ = (self.runner_state / "folder-stderr").write_text(diagnostic)
        _ = (self.runner_state / "folder-ssh-status").write_text(str(holder_status) + "\n")
        resumed = self.runner_state / "transport-resumed"
        resumed.unlink(missing_ok=True)
        admission = caller_admission(self, self.root, self.environment)
        admission.configure(remote_decline_wait_seconds=10)
        controls = caller_provider_controls(self, admission)
        handle = admission.server.handle_request
        delayed = self.runner_state / "retry-deadline"
        delayed.unlink(missing_ok=True)
        reports: list[wire.ExecutionReport] = []
        authorizations: list[placement.PlacementAssignment] = []

        def observe(request: wire.Request,
                    connection: service.Connection | service.NoConnection = service.NO_CONNECTION) -> list[wire.Reply]:
            if isinstance(request, wire.ExecutionReport):
                reports.append(request)
            replies = handle(request, connection)
            if any(isinstance(reply, wire.DispatchStatus) and reply.reason == "retry deadline has not passed"
                   for reply in replies):
                delayed.touch()
            authorizations.extend(reply.assignment for reply in replies if isinstance(reply, wire.FirstAuthorization))
            return replies

        with ExitStack() as run, mock.patch.object(admission.server, "handle_request", side_effect=observe):
            process = self.start_verify("test", "sample", "--mac", "needs macOS", "--no-cache")
            _ = run.callback(self.stop_verify, process)
            self.wait_until(lambda: bool(reports), "the first Mac attempt report", (process,))
            first = reports[0]
            if cut_receipt and expected == "state":
                self.assertEqual(first.outcome, placement.PrelaunchRefused("state"))
                result = self.finish_verify(process)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f"SSH exited {holder_status}", result.stderr)
                self.assertEqual(reports, [first])
                self.assertEqual(authorizations, [])
                self.assertEqual(self.local_runs(), [])
                call = self.last_call()
                parsed = offload_record(call["mac"], call["mac_reason"], call["local_reason"], call["mac_s"],
                                       call["outcome"])
                self.assertIsInstance(parsed, OffloadDeclined)
                assert isinstance(parsed, OffloadDeclined)
                self.assertEqual(parsed.reason, "state")
                return
            if cut_receipt or cut_clear_reply:
                self.assertEqual(first.outcome, placement.PrelaunchRefused("unreachable"))
                self.assertEqual(first.path, placement.DispatchPathSettled())
            self.wait_until(delayed.exists, "the Mac retry deadline", (process,), directory=self.runner_state)
            if cut_receipt or cut_clear_reply:
                self.assertEqual(authorizations, [])
            else:
                self.assertIsInstance(first.outcome, placement.AttemptOutcomeUnavailable)
                self.assertIsInstance(first.path, placement.DispatchPathPending)
                self.assertEqual(authorizations, [first.assignment])
            transport.fixture.update(run_lines=[], run_status_reported=True, run_ssh_status=0, rsync_status=0)
            transport.sync_fixture()
            resumed.touch()
            controls.advance(10)
            result = self.finish_verify(process)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.local_runs(), [])
        self.assertNotIn("verify.sh: test on the Mac refused:", result.stderr)
        self.assertEqual({assignment.episode for assignment in authorizations}, {first.assignment.episode})
        self.assertNotEqual(authorizations[-1].attempt, first.assignment.attempt)
        self.assertEqual(reports[-1].outcome, placement.AttemptCompleted(0))
        if silent_holder:
            self.assertEqual(silent.read_text(), "stdin closed\n")
            launches = [event for event in transport.events_for("ssh") if "lint nextest" in event["args"][-1]]
            self.assertEqual(len(launches), 1)


if __name__ == "__main__":
    _ = unittest.main()
