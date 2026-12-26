"""Check Mac outage recovery with private transport and admission fixtures."""

from __future__ import annotations
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
from typing import cast
import unittest
from unittest import mock
from scripts.mac_test import command_capture
from scripts.build_queue import admission_client, admission_protocol as wire, admission_service as service, placement
from scripts.build_queue.admission_test_support import caller_admission
from scripts.direct import runner_result
from scripts.lib import build_folders, test_hang_guard
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test import claim_state, eligibility, mac_test, offload
from scripts.mac_test.offload_test_commands import write_shell
from scripts.mac_test.offload_test_support import RemoteClaimRecord
from scripts.mac_test.mac_return_test_support import MacReturnFixture


class MacReturnTests(MacReturnFixture):
    def test_berth_install_builds_the_fetched_main(self) -> None:
        home = Path(self.environment["HOME"])
        origin = self.root / "liner-origin"
        checkout = home / "rust/cargo-liner"
        checkout.parent.mkdir(parents=True)

        def git(*arguments: str, cwd: Path = self.root) -> None:
            _ = subprocess.run(["git", *arguments], cwd=cwd, capture_output=True, check=True,
                               timeout=test_hang_guard.TEST_HANG_GUARD_SECS)

        git("init", "-b", "main", str(origin))
        source = origin / "source"
        _ = source.write_text("old main\n")
        git("add", "source", cwd=origin)
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-m", "Source", cwd=origin)
        git("clone", str(origin), str(checkout))
        git("switch", "-c", "local-work", cwd=checkout)
        _ = source.write_text("new main\n")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-am", "Update source", cwd=origin)

        installer = home / ".claude/scripts/berth/install/install.sh"
        installer.parent.mkdir(parents=True, exist_ok=True)
        write_shell(installer, '''set -eu
test "$PWD" = "$1"
test "${PWD##*/}" = cargo-liner
test "$MAC_PLACEMENT" = fixture/attempt
test "$(git rev-parse HEAD)" = "$(git rev-parse refs/remotes/origin/main)"
cat source > "$HOME/installed-berth-source"
''')
        socket = home / "admission.sock"
        temporary = self.root / "berth-tmp"
        temporary.mkdir()

        def capture(arguments: Sequence[str], *, stdin: int, environment: Mapping[str, str]) -> offload.CommandOutput:
            self.assertEqual(Path(arguments[1]).name, "mac_queue_run.py")
            self.assertIn("install", arguments)
            self.assertIn(str(checkout), arguments)
            self.assertEqual(environment["CLAUDE_SESSION_NAME"], "cargo-liner")
            self.assertEqual(environment["ADMISSION_SOCKET"], str(socket))
            command = arguments[arguments.index("--") + 1:]
            result = subprocess.run(command, cwd=checkout, stdin=stdin,
                                    env={**self.environment, "MAC_PLACEMENT": "fixture/attempt", "TMPDIR": str(temporary)},
                                    capture_output=True,
                                    text=True, check=False, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
            return offload.CommandOutput(result.returncode, result.stdout, result.stderr)

        with (mock.patch.object(offload.ProcessController, "capture", side_effect=capture),
              mock.patch.dict(os.environ, {"HOME": str(home)})):
            self.assertEqual(offload.refresh_cargo_berth(offload.ProcessController(), socket), "")
        self.assertEqual((home / "installed-berth-source").read_text(), "new main\n")
        self.assertEqual((checkout / "source").read_text(), "old main\n")
        self.assertEqual(list(temporary.iterdir()), [])

    def test_berth_install_with_the_live_socket_does_not_name_it(self) -> None:
        # The installed scripts refuse ADMISSION_SOCKET, so the live service sends no socket (bob 04:01 +07 Dec 17).
        from scripts.build_hold import shared_state_defaults

        seen: list[Mapping[str, str]] = []

        def capture(arguments: Sequence[str], *, stdin: int, environment: Mapping[str, str]) -> offload.CommandOutput:
            self.assertEqual(Path(arguments[1]).name, "mac_queue_run.py")
            self.assertEqual(stdin, subprocess.DEVNULL)
            seen.append(dict(environment))
            return offload.CommandOutput(0, "", "")

        with (mock.patch.object(offload.ProcessController, "capture", side_effect=capture),
              mock.patch.dict(os.environ, {"ADMISSION_SOCKET": "/elsewhere.sock"})):
            self.assertEqual(offload.refresh_cargo_berth(offload.ProcessController(),
                                                         shared_state_defaults.DEFAULT_ADMISSION_SOCKET), "")
        self.assertEqual(len(seen), 1)
        self.assertNotIn("ADMISSION_SOCKET", seen[0])

    def check_outage_message(self, result: subprocess.CompletedProcess[str], duration: str, action: str) -> None:
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        output = result.stdout + result.stderr
        lines = [line for line in output.splitlines() if "The link to the Mac failed for" in line]
        self.assertEqual(lines, [f"mac_test: The link to the Mac failed for {duration}. {action}"], output)
        self.assertNotIn("did not confirm the end of the run", output)
        if "waits in the queue again" not in action:
            self.assertNotIn("waits in the queue again", output)

    def test_queue_confirms_the_place_after_an_outage_in_minutes(self) -> None:
        self.set_transport_outage()
        _ = write_config_fixture(self.root / "build_targets.conf", "unreachable_wait_seconds=600\n")
        self.check_outage_message(self.command(), "10 minutes",
            "The run waits in the queue again and keeps its place.")

    def test_queue_confirms_the_place_after_an_outage_in_seconds(self) -> None:
        self.set_transport_outage()
        self.check_outage_message(self.command(), "45 seconds",
            "The run waits in the queue again and keeps its place.")

    def test_outage_ends_the_run_when_the_result_write_fails(self) -> None:
        self.set_transport_outage()
        with mock.patch.object(offload, "write_result", side_effect=OSError("result write failed")):
            result = self.command(separate_stderr=True)

        self.assertIn("result write failed", result.stderr)
        self.check_outage_message(result, "45 seconds",
            "The run ends, because its result could not be saved. Start it again.")

    def test_queue_does_not_answer_the_outage_report(self) -> None:
        self.set_transport_outage()

        reports: list[wire.ExecutionReport] = []

        def no_answer(report: wire.ExecutionReport) -> wire.DispatchStatus:
            reports.append(report)
            raise wire.AdmissionUnavailable("fixture queue did not answer")

        with mock.patch.object(admission_client, "report_execution", no_answer):
            self.check_outage_message(self.command(), "45 seconds",
                "The queue did not confirm the place of the run. The run asks the queue again.")

        report, = reports
        self.assertIsInstance(report.outcome, placement.AttemptLost)

    def test_fix_outage_reports_the_next_queue_request(self) -> None:
        self.set_transport_outage()
        _ = write_config_fixture(self.root / "build_targets.conf", "unreachable_wait_seconds=60\n")
        self.check_outage_message(self.command(verb="mend-fix"), "1 minute",
            "The fix step asks the queue again.")

    def test_copy_outage_reports_the_condition_for_retry(self) -> None:
        self.set_transport_outage()
        _ = write_config_fixture(self.root / "build_targets.conf", "unreachable_wait_seconds=1\n")
        self.check_outage_message(self.command(copy=True), "1 second",
            "The copy can try again while the local step compiles.")

    def test_native_lost_run_saves_its_fence_until_the_next_claim_writer(self) -> None:
        self.set_transport_outage()
        result = self.process_command(separate_stderr=True)
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.check_outage_message(result, "45 seconds", "The run ends here. Start it again.")
        wire_result = dict(line.split("=", 1) for line in self.result_path.read_text().splitlines())
        self.assertEqual((wire_result["mac"], wire_result["reason"], wire_result["outage"]),
                         ("lost", "cleanup_unconfirmed", "MAC_STATUS_MISSING"))
        self.assertGreater(float(wire_result["outage_since"]), 0.0)
        receipt = runner_result.read_result(self.result_path, result.returncode, True)
        self.assertIsInstance(receipt, runner_result.UsableRunnerResult)
        assert isinstance(receipt, runner_result.UsableRunnerResult)
        self.assertEqual((receipt.word, receipt.reason), ("lost", "unreachable"))
        self.assertEqual(self.leftover_events(), [])

        with mock.patch.dict(os.environ, self.environment, clear=True):
            paths = claim_state.state_paths("mac")
            claim, = claim_state.read_claims(paths)
            fence, = claim_state.read_lost_mac_fences(paths)
            self.assertEqual(fence.record, claim.record)
            self.assertTrue(claim_state.claim_owner_ended(claim.record))
            pending = claim_state.claim_pending_start(paths, claim.path, claim.record)
            self.assertTrue(pending.exists())
            args = mac_test.CliArguments()
            args.pid, args.worktree = os.getpid(), str(self.repository)
            with (mock.patch.object(mac_test, "start_claim_watcher"), claim_state.locked(paths.lock)):
                next_claim = mac_test.claim_once(args, paths, claim.scope,
                    session=claim_state.submitting_session(claim_state.CALLING_SESSION))
            self.assertEqual(next_claim, mac_test.ClaimBusy(fence.record))
            self.assertEqual(claim_state.read_claims(paths), ())
            self.assertEqual(claim_state.read_lost_mac_fences(paths), (fence,))
            self.assertTrue(pending.exists())
        self.assertEqual(fence.path.name, self.claim_file.name)
        self.assertIsInstance(fence.scope, claim_state.RepositoryScope)
        assert isinstance(fence.scope, claim_state.RepositoryScope)
        self.assertEqual(fence.scope.name, "hana")

    def test_native_lost_run_keeps_a_claim_after_takeover(self) -> None:
        self.set_transport_outage()
        stream = offload.ProcessController.stream_mac_run
        saved_replacement: list[RemoteClaimRecord] = []

        def disconnect(controller: offload.ProcessController, arguments: Sequence[str],
                       cleanup_limit: offload.CleanupAfterVerdict | offload.CleanupOnly
                       | command_capture.NoCommandTimeLimit = command_capture.NO_COMMAND_TIME_LIMIT) -> offload.RemoteRunStatus:
            result = stream(controller, arguments, cleanup_limit)
            paths = claim_state.state_paths("mac")
            with claim_state.locked(paths.lock):
                record = self.remote_claim()
                record["proc_start"] = "replacement-owner-start"
                mac_test.write_json(self.claim_file, dict(record))
                saved_replacement.append(record)
            return result

        with mock.patch.object(offload.ProcessController, "stream_mac_run", autospec=True, side_effect=disconnect):
            result = self.command(separate_stderr=True)
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_wire("lost", "cleanup_unconfirmed")
        self.assertNotIn("outage=", self.result_path.read_text())
        replacement, = saved_replacement
        self.assertEqual(self.remote_claim(), replacement)
        self.assertEqual(self.leftover_events(), [])
        with mock.patch.dict(os.environ, self.environment, clear=True):
            self.assertEqual(claim_state.read_lost_mac_fences(claim_state.state_paths("mac")), ())

    def test_native_failed_fence_save_prevents_outage_publication(self) -> None:
        self.set_transport_outage()
        with mock.patch.object(claim_state, "save_lost_mac_fence", side_effect=OSError("fixture disk error")) as save:
            result = self.command(separate_stderr=True)
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assert_wire("lost", "cleanup_unconfirmed")
        self.assertNotIn("outage=", self.result_path.read_text())
        self.assertIn("could not save the lost Mac fence", result.stdout)
        self.check_outage_message(result, "45 seconds",
            "The run ends, because the state of the Mac could not be saved: "
            + "could not save the lost Mac fence: fixture disk error. Start it again. "
            + "The claim stays until a check proves that the Mac is clear.")
        save.assert_called_once()
        with mock.patch.dict(os.environ, self.environment, clear=True):
            paths = claim_state.state_paths("mac")
            claim, = claim_state.read_claims(paths)
            self.assertEqual(claim.record["pid"], os.getpid())
            self.assertTrue(claim_state.claim_pending_start(paths, claim.path, claim.record).exists())
            self.assertEqual(claim_state.read_lost_mac_fences(paths), ())

    def test_native_reconnect_checks_the_original_attempt_before_the_deadline(self) -> None:
        self.install_boot_transport()
        run = cast(Callable[..., subprocess.CompletedProcess[bytes]], subprocess.run)

        # Only the forked launcher changes the outage reply for a retry.
        self.fixture.update(run_lines=[{"stream": "ssh_stderr", "text": "client_loop: send disconnect: Broken pipe"}],
                            run_status_reported=False, run_ssh_status=255)
        self.set_leftover_answer("clean")
        admission = caller_admission(self, self.root, self.environment)
        outage_wait = eligibility.unreachable_wait_seconds()
        scenarios = ("finished", "live_then_finished", "live_at_deadline", "identity_missing", "slow", "restart",
                     "live_then_no_reply", "live_then_fetch", "restart_cleanup_timeout", "restart_folder_held")
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                self.reset_leftover_case()
                self.set_fixture_boot(self.first_boot)
                probes = 0
                cleanups = 0
                offset = 0.0
                limit = 2 * outage_wait
                expired = f"{scenario}: Mac reconnect exceeded {limit} seconds on the test clock"

                def advance(seconds: float) -> None:
                    nonlocal offset
                    if not probes:
                        time.sleep(seconds)
                        return
                    end_wait = (scenario in ("live_at_deadline", "identity_missing", "slow")
                                or scenario == "live_then_no_reply" and probes == 2)
                    offset += outage_wait if end_wait else seconds
                    if offset > limit:
                        # SystemExit escapes retry handlers in the forked launcher.
                        raise SystemExit(expired)

                def reconnect(command: Sequence[str], **options: object) -> subprocess.CompletedProcess[bytes]:
                    nonlocal probes, cleanups
                    if command[0] == "ssh" and "the saved build folder could not be cleared" in command[-1]:
                        cleanups += 1
                        if cleanups == 1 and scenario in ("restart_cleanup_timeout", "restart_folder_held"):
                            kept = self.remote_claim()
                            self.assertEqual(kept.get("mac_watch_origin", {}).get("restart_boot_session_uuid"),
                                             self.second_boot)
                            checkout = Path((self.stub_directory / "fixed-checkout").read_text().strip())
                            if scenario == "restart_cleanup_timeout":
                                marker = self.stub_directory / "stall-restart-cleanup"
                                marker.touch()
                                try:
                                    return run(command, **{**options, "timeout": 0.5})
                                finally:
                                    marker.unlink()
                            lock = checkout.with_name(checkout.name + ".lock")
                            with lock.open("r") as holder:
                                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                keep = build_folders.copy_keep_file(checkout)
                                saved_folder = keep.read_text()
                                answer = run(command, **options)
                                self.assertNotIn(b"dispatch_start_settled=", answer.stdout)
                                self.assertIn(b"the build folder is still held", answer.stderr)
                                self.assertEqual(keep.read_text(), saved_folder)
                                return answer
                    if command[0] != "ssh" or "dispatch_reconnect=" not in command[-1]:
                        return run(command, **options)
                    record = claim_state.read_run(self.claim_file)
                    assert not isinstance(record, claim_state.NoRun)
                    identity = claim_state.claim_identity(record)
                    scope = claim_state.claim_fence_scope_key(self.claim_file, record)
                    relative = offload.start_fence_relative(identity, "mac", scope_key=scope)
                    self.assertEqual(shlex.split(command[-1])[-3], str(relative))
                    timeout = options["timeout"]
                    assert isinstance(timeout, float)
                    self.assertGreater(timeout, 0)
                    self.assertLessEqual(timeout, outage_wait)
                    probes += 1
                    self.assertEqual(record.get("mac_watch_origin", {}).get("boot_session_uuid"), self.first_boot)
                    if scenario == "identity_missing":
                        self.set_fixture_boot("")
                        return run(command, **options)
                    if scenario in ("slow", "restart", "restart_cleanup_timeout", "restart_folder_held"):
                        self.set_fixture_boot(self.second_boot)
                        reply = run(command, **options)
                        self.fixture.update(run_lines=[], run_status_reported=True, run_ssh_status=0)
                        self.sync_fixture()
                        if scenario == "slow":
                            raise subprocess.TimeoutExpired(command, timeout, output=reply.stdout)
                        return reply
                    if scenario == "live_then_no_reply" and probes == 2:
                        marker = self.stub_directory / "unanswered-reconnect"
                        marker.touch()
                        try:
                            return run(command, **options)
                        finally:
                            marker.unlink()
                    with ExitStack() as locks:
                        if scenario == "finished" or scenario in ("live_then_finished", "live_then_fetch") and probes == 2:
                            prepare = offload.prepare_start_fence_command(identity, "mac", scope_key=scope)
                            key = offload.pending_start_key(identity)
                            status = "0" if scenario == "live_then_fetch" else "42"
                            report = shlex.join([sys.executable, "-B", "-c", offload.MAC_VERDICT_REPORTER,
                                                 str(relative), key, status])
                            finish = offload.fenced_start_command(identity, "mac", report, scope_key=scope,
                                                                  retain_fence=scenario == "live_then_fetch")
                            complete = run(["/bin/sh", "-c", prepare + "\n" + finish],
                                           capture_output=True, check=True, timeout=5)
                            self.assertIn(f"mac_exit={status}\n".encode(), complete.stdout)
                        else:
                            lock_path = (Path(self.environment["HOME"]) / relative).with_suffix(".lock")
                            lock_path.parent.mkdir(parents=True, exist_ok=True)
                            lock = locks.enter_context(lock_path.open("ab"))
                            fcntl.flock(lock, fcntl.LOCK_EX)
                        return run(command, **options)

                clock = mock.Mock(wraps=time, monotonic=lambda: time.monotonic() + offset, sleep=advance)
                handle = admission.server.handle_request
                losses: list[placement.PlacementAssignment] = []

                def record_loss(request: wire.Request,
                                connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                                ) -> list[wire.Reply]:
                    if isinstance(request, wire.ExecutionReport) and isinstance(request.outcome, placement.AttemptLost):
                        losses.append(request.assignment)
                    return handle(request, connection)

                with (mock.patch.object(offload, "time", clock),
                      mock.patch.object(subprocess, "run", side_effect=reconnect),
                      mock.patch.object(admission.server, "handle_request", side_effect=record_loss)):
                    options = ("--fetch", "report") if scenario == "live_then_fetch" else ()
                    result = self.process_command(separate_stderr=True, runner_options=options)
                if expired in result.stderr:
                    self.fail(expired)
                reconnects = [event["claim"] for event in self.events_for("ssh")
                              if "dispatch_reconnect=" in event["args"][-1] and "claim" in event]
                checks = [record["attempt"] for record in reconnects]
                self.assertEqual(len(checks), 2 if scenario in ("live_then_finished", "live_then_no_reply",
                                                               "live_then_fetch") else 1, result.stdout + result.stderr)
                wire_result = self.result_path.read_text().splitlines()
                self.assertFalse(any(line.startswith("outage=") for line in wire_result))
                if scenario in ("finished", "live_then_finished"):
                    self.assertIn("mac=failed", wire_result)
                    self.assertEqual(result.returncode, 42)
                    self.assertFalse(self.claim_file.exists())
                    self.assertEqual(len(set(checks)), 1)
                elif scenario == "live_at_deadline":
                    self.assertIn("mac=lost", wire_result)
                    self.assertTrue(self.claim_file.exists())
                    kept = self.remote_claim()
                    self.assertEqual(checks, [kept["attempt"]])
                elif scenario == "live_then_fetch":
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    receipt = runner_result.read_result(self.result_path, result.returncode, True)
                    self.assertIsInstance(receipt, runner_result.UsableRunnerResult)
                    assert isinstance(receipt, runner_result.UsableRunnerResult)
                    self.assertEqual(receipt.fetch, "fetched")
                    self.assertEqual((self.state_directory / "fetched/call-17/report/shot.png").read_text(), "image bytes")
                elif scenario == "live_then_no_reply":
                    self.assert_wire("declined", "busy")
                    self.assertEqual(checks, [self.remote_claim()["attempt"]] * 2)
                elif scenario in ("restart", "restart_cleanup_timeout", "restart_folder_held"):
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assert_wire("passed", "")
                    episode = reconnects[0]["episode"]
                    old, = checks
                    with admission.loop_turn():
                        attempts = [saved for saved in admission.server.assignments.values()
                                    if saved.assignment.episode == episode]
                    previous, = (saved for saved in attempts if saved.assignment.attempt == old)
                    retry, = (saved for saved in attempts if saved.assignment.attempt != old)
                    self.assertIsInstance(previous.terminal_report, placement.TerminalAttemptReport)
                    assert isinstance(previous.terminal_report, placement.TerminalAttemptReport)
                    self.assertIsInstance(previous.terminal_report.outcome, placement.AttemptLost)
                    self.assertEqual(losses, [previous.assignment])
                    self.assertIsInstance(retry.permission, placement.PermissionConsumed)
                    self.assertEqual(retry.assignment.since, previous.assignment.since)
                    self.assert_exact_folder_cleared()
                else:
                    self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
                    self.assert_wire("declined", "busy")
                    self.assertEqual(checks, [self.remote_claim()["attempt"]])

    def test_retry_repairs_an_interrupted_mirror_copy(self) -> None:
        rsync = shutil.which("rsync")
        if rsync is None:
            self.fail("The mirror fixture requires local rsync")
        mirror = self.root / "mirror"
        mirror.mkdir()
        _ = (self.repository / "copied").write_bytes(b"copied before cutoff")
        _ = (self.repository / "remaining").write_bytes(b"copied on retry")
        damaged = self.repository / "same-time"
        _ = damaged.write_bytes(b"good")
        _ = (mirror / "removed").write_bytes(b"absent from source")
        controller = offload.ProcessController()
        controller.claim_identity = claim_state.ClaimIdentity("claim", "mirror-retry", "attempt")
        request = offload.OffloadRequest(self.repository, "hana", "mirror-retry",
                                         offload.NO_RESULT_FILE, (), owner="verify", holder_session="fixture")
        capture = offload.ProcessController.capture
        destinations: list[str] = []
        restarted = False

        def fixture_copy(active: offload.ProcessController, arguments: Sequence[str],
                         deadline: command_capture.CommandDeadline = command_capture.NO_COMMAND_TIME_LIMIT, *,
                         stdin: int | None = None, environment: Mapping[str, str] | None = None, errors: str = "strict"
                         ) -> command_capture.CapturedCommandResult:
            if arguments[0] != "rsync":
                return capture(active, arguments, deadline, stdin=stdin, environment=environment, errors=errors)
            destinations.append(arguments[-1])
            if len(destinations) == 1:
                _ = shutil.copyfile(self.repository / "copied", mirror / "copied")
                _ = (mirror / damaged.name).write_bytes(b"lost")
                stamp = damaged.stat()
                os.utime(mirror / damaged.name, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                if restarted:
                    self.set_fixture_boot(self.second_boot)
                    self.assertEqual((mirror / damaged.name).read_bytes(), b"lost")
                return offload.CommandOutput(20, "", "fixture interrupted transfer")
            # Use the production options with a local destination.
            options = list(arguments[1:-2])
            relay = options.index("-e")
            del options[relay:relay + 2]
            options = [option for option in options if not option.startswith("--rsync-path=")]
            return capture(active, [rsync, *options, arguments[-2], f"{mirror}/"], deadline)

        token = offload.offload_fixed_folder.set(offload.HeldOffloadFolder(mirror))
        try:
            with (mock.patch.dict(os.environ, self.environment, clear=True),
                  mock.patch.object(offload.ProcessController, "capture", autospec=True, side_effect=fixture_copy)):
                config = eligibility.read_config(self.config_path)
                repository = eligibility.KnownRepository("hana")
                self.assertFalse(offload.copy_tree(controller, config, request, repository))
                self.assertIn("fixture interrupted transfer", controller.copy_failure_detail)
                self.assertEqual({path.name for path in mirror.iterdir()}, {"copied", "same-time", "removed"})
                self.assertEqual((mirror / damaged.name).read_bytes(), b"lost")
                self.assertTrue(offload.copy_tree(controller, config, request, repository))
        finally:
            offload.offload_fixed_folder.reset(token)

        first, retry = destinations
        self.assertEqual(first, f"{config.host}:{mirror}/")
        self.assertEqual(first, retry)
        self.assertEqual({path.name: path.read_bytes() for path in mirror.iterdir()},
                         {path.name: path.read_bytes() for path in self.repository.iterdir() if path.is_file()})

        self.install_boot_transport()
        restarted = True
        destinations.clear()
        _ = (mirror / "removed").write_bytes(b"absent from source")
        (mirror / "remaining").unlink()
        with mock.patch.object(offload.ProcessController, "capture", autospec=True, side_effect=fixture_copy):
            result = self.command(direct_placement=True, separate_stderr=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_wire("passed", "")
        first, retry = destinations
        checkout = (self.stub_directory / "fixed-checkout").read_text().strip()
        self.assertEqual(first, f"{config.host}:{checkout}/")
        self.assertEqual(retry, first)
        self.assertEqual({path.name: path.read_bytes() for path in mirror.iterdir()},
                         {path.name: path.read_bytes() for path in self.repository.iterdir() if path.is_file()})
        self.assert_exact_folder_cleared()


if __name__ == "__main__":
    _ = unittest.main()
