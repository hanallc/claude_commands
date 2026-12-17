"""Check Mac outage recovery with private transport and admission fixtures."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import replace
import fcntl
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import ClassVar, cast
import unittest
from unittest import mock

from scripts.build_queue import admission_protocol as wire, admission_service as service, execution_identity, placement
from scripts.build_queue.admission_test_support import caller_admission, caller_provider_controls
from scripts.build_queue.placement_test_support import local_candidate, placement_request
from scripts.buildlog.mac_outcome import OffloadDeclined, offload_record
from scripts.direct import runner_result
from scripts.direct.verify_mac_offload_test_support import VerifyMacOffloadFixture
from scripts.lib import build_folders, test_hang_guard
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE_SECONDS, write_config_fixture
from scripts.mac_test import claim_state, eligibility, mac_test, offload
from scripts.mac_test.offload_test_commands import SELECTOR_STUB, write_shell
from scripts.mac_test.offload_test_support import (
    FIXED_FOLDER_HOLDER, OFFLOAD_COMMAND_STUB, OffloadCommandFixture, RemoteClaimRecord,
)


class MacReturnTests(OffloadCommandFixture):
    machine_id: ClassVar[str] = "11111111-2222-3333-4444-555555555555"
    first_boot: ClassVar[str] = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    second_boot: ClassVar[str] = "aaaaaaaa-bbbb-cccc-dddd-ffffffffffff"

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

    def set_fixture_boot(self, session_uuid: str) -> None:
        _ = (self.stub_directory / "boot-uuid").write_text(session_uuid + "\n")
        self.fixture["probe_lines"] = [
            line for line in self.fixture["probe_lines"] if not line.startswith("dispatch_mac_")]
        self.fixture["probe_lines"].extend(
            (f"dispatch_mac_id={self.machine_id}", f"dispatch_mac_boot={session_uuid}"))
        self.sync_fixture()

    def install_boot_transport(self) -> None:
        write_shell(self.bin_directory / "ioreg", f"""printf '%s\n' '"IOPlatformUUID" = "{self.machine_id}"'""")
        write_shell(self.bin_directory / "sysctl", 'cat "$MAC_TEST_STUB_DIR/boot-uuid"\n')
        ssh = self.bin_directory / "ssh"
        source = ssh.read_text()
        ssh.unlink()
        _ = ssh.write_text(source.replace('remote=${!#}\n', '''remote=${!#}
if [[ $remote == *dispatch_reconnect_end=* && -f "$root/unanswered-reconnect" ]]; then
    printf '%s\\n' 'client_loop: send disconnect: Broken pipe' >&2
    exit 255
fi
if [[ $remote == *'the saved build folder could not be cleared'* && -f "$root/stall-restart-cleanup" ]]; then
    await_release continue-cleanup
fi
if [[ $remote == *dispatch_reconnect_end=* || $remote == *'the saved build folder could not be cleared'* ]]; then
    exec /bin/sh -c "$remote"
fi
''', 1))
        ssh.chmod(0o755)
        self.set_fixture_boot(self.first_boot)
        admission = caller_admission(self, self.root, self.environment)
        probe = admission.server.host_probe

        def read_answer(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            evidence = probe(key)
            if key.destination.target == "mac" and isinstance(evidence, placement.FreshHostEvidence):
                answered = bool((self.stub_directory / "boot-uuid").read_text().strip())
                return replace(evidence, probe_answered=answered)
            return evidence

        admission.server.host_probe = read_answer

    def lose_mac_run(self) -> RemoteClaimRecord:
        _ = (self.stub_directory / "boot_id").write_text("first-boot\n")
        self.fixture["run_lines"] = [{"stream": "stdout", "text": "running tests before the outage"}]
        self.fixture["run_status_reported"] = False
        self.fixture["run_ssh_status"] = 143
        self.set_leftover_answer("ssh_error")

        interrupted = self.process_command(separate_stderr=True)

        self.assertEqual(interrupted.returncode, 75, interrupted.stdout + interrupted.stderr)
        self.assertIn("running tests before the outage", interrupted.stdout)
        self.assert_wire("lost", "cleanup_unconfirmed")
        self.assert_claim_is_kept()
        self.assert_claimed_commands()
        cleanup, = self.leftover_events()
        self.assertEqual(cleanup["args"][-2], "mac")
        return self.remote_claim()

    def set_transport_outage(self) -> None:
        self.fixture["probe_lines"].append("dispatch_mac_id=11111111-2222-3333-4444-555555555555")
        self.fixture["run_lines"] = [{"stream": "ssh_stderr", "text": "Timeout, server mac not responding."}]
        self.fixture["run_status_reported"] = False
        self.fixture["run_ssh_status"] = 255
        self.sync_fixture()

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
        # The installed mac_queue_run.py runs under the guard with that environment (builds 05:28 +07 Dec 17).
        from scripts.build_hold import override_guard

        script = Path(offload.__file__).resolve().parents[1] / "mac_test/mac_queue_run.py"
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / ".claude").symlink_to(script.parents[2], target_is_directory=True)
            # The test run sets its own folder overrides (CONF_DIR and others); the live service sets none.
            fixture = set(override_guard.OVERRIDE_VARIABLES) - {"ADMISSION_SOCKET"}
            installed = {name: value for name, value in seen[0].items() if name not in fixture} | {"HOME": str(home)}
            self.assertIsInstance(override_guard.refusal(script, "mac_test/mac_queue_run.py", home, installed),
                                  override_guard.OverridesAllowed)
            self.assertIsInstance(override_guard.refusal(script, "mac_test/mac_queue_run.py", home,
                {**installed, "ADMISSION_SOCKET": str(shared_state_defaults.DEFAULT_ADMISSION_SOCKET)}),
                override_guard.OverridesRefused)

    def test_native_lost_run_saves_its_fence_until_the_next_claim_writer(self) -> None:
        self.set_transport_outage()
        result = self.process_command(separate_stderr=True)
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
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
                       | offload.NoCommandTimeLimit = offload.NO_COMMAND_TIME_LIMIT) -> offload.RemoteRunStatus:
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

        scenarios = ("finished", "live_then_finished", "live_at_deadline", "identity_missing", "slow", "restart",
                     "live_then_no_reply", "live_then_fetch", "restart_cleanup_timeout", "restart_folder_held")
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                self.reset_leftover_case()
                self.set_fixture_boot(self.first_boot)
                self.fixture.update(run_lines=[{"stream": "ssh_stderr",
                                               "text": "client_loop: send disconnect: Broken pipe"}],
                                    run_status_reported=False, run_ssh_status=255)
                self.set_leftover_answer("clean")
                probes = 0
                cleanups = 0
                offset = 0.0
                outage_wait = eligibility.unreachable_wait_seconds()

                def advance(seconds: float) -> None:
                    nonlocal offset
                    end_wait = (scenario in ("live_at_deadline", "identity_missing", "slow")
                                or scenario == "live_then_no_reply" and probes == 2)
                    offset += outage_wait if end_wait else seconds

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
                admission = caller_admission(self, self.root, self.environment)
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

    def assert_exact_folder_cleared(self) -> None:
        checkout = Path((self.stub_directory / "fixed-checkout").read_text().strip())
        self.assertFalse(self.claim_file.exists())
        self.assertFalse(build_folders.copy_keep_file(checkout).exists())
        dispatch = Path(self.environment["HOME"]) / offload.start_fence_directory("mac")
        self.assertEqual(list(dispatch.rglob("*.folder")), [])

    def test_cut_fetch_after_a_verdict_keeps_the_verdict_and_settles_the_restarted_mac(self) -> None:
        self.install_boot_transport()
        self.fixture["run_status_line"] = "mac_exit=42"
        stub = self.bin_directory / "command-stub"
        source = stub.read_text()
        fetch = '        exit "${pull_status:-0}"\n'
        restart = f'        printf "%s\\n" {self.second_boot} > "$root/boot-uuid"\n        exit 20\n'
        _ = stub.write_text(source.replace(fetch, restart, 1))
        self.sync_fixture()
        result = self.command(runner_options=("--fetch", "report"), separate_stderr=True)

        self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
        receipt = runner_result.read_result(self.result_path, result.returncode, True)
        self.assertIsInstance(receipt, runner_result.UsableRunnerResult)
        assert isinstance(receipt, runner_result.UsableRunnerResult)
        self.assertEqual((receipt.word, receipt.fetch), ("failed", "failed"))
        self.assertFalse((self.state_directory / "fetched/call-17").exists())
        self.assertEqual(len(self.events_for("rsync")), 2)
        self.assertFalse(any("sweep.sweep_workspace" in event["args"][-1] for event in self.events_for("ssh")))
        self.assert_exact_folder_cleared()

    def test_restart_after_a_verdict_without_fetch_clears_the_original_claim(self) -> None:
        self.install_boot_transport()
        ssh = self.bin_directory / "ssh"
        ssh_source = ssh.read_text()
        holder = self.stub_directory / "fixed-folder-holder"
        holder_source = holder.read_text()
        marker = "        # The fixed folder holder retires its fence.\n"
        cases = (("command_cleanup", "restart", 1), ("folder_clearance", "restart", 1),
                 ("command_cleanup", "delayed", 2), ("folder_clearance", "delayed", 2),
                 ("command_cleanup", "damaged_verdict", 1),
                 ("command_cleanup", "unreadable_verdict", 1),
                 ("command_cleanup", "refused", 1), ("folder_clearance", "refused", 1))
        for loss, reply, probes in cases:
            with self.subTest(loss=loss, reply=reply):
                self.reset_leftover_case()
                self.set_fixture_boot(self.first_boot)
                self.fixture.update(run_status_line="mac_exit=42")
                source = ssh_source
                _ = holder.write_text(holder_source)
                if reply == "delayed":
                    (self.stub_directory / "first-verdict-probe").unlink(missing_ok=True)
                    source = source.replace('remote=${!#}' + "\n", r'''remote=${!#}
if [[ $remote == *dispatch_reconnect_end=* && ! -f "$root/first-verdict-probe" ]]; then
    printf '%s\n' lost > "$root/first-verdict-probe"
    printf '%s\n' 'client_loop: send disconnect: Broken pipe' >&2
    exit 255
fi
''', 1)
                elif reply in ("damaged_verdict", "unreadable_verdict"):
                    _ = (self.stub_directory / "verdict-mode").write_text(reply)
                    source = source.replace('remote=${!#}' + "\n", r'''remote=${!#}
if [[ $remote == *dispatch_reconnect_end=* ]]; then
    exec python3 - "$remote" <<'DAMAGED'
import os
from pathlib import Path
import shlex
import sys

command = sys.argv[1]
base = Path.home() / shlex.split(command)[-3]
verdict = base.with_suffix(".verdict")
fixture = Path(os.environ["MAC_TEST_STUB_DIR"])
key = (fixture / "verdict-key").read_text().strip()
if (fixture / "verdict-mode").read_text() == "unreadable_verdict":
    verdict.write_text(f"dispatch_mac_verdict={key} mac_exit=42\n")
    verdict.chmod(0)
else:
    verdict.write_text(f"dispatch_mac_verdict={key} mac_exit=invalid\n")
os.execl("/bin/sh", "sh", "-c", command)
DAMAGED
fi
''', 1)
                elif reply == "refused":
                    (self.stub_directory / "first-verdict-probe").unlink(missing_ok=True)
                    source = source.replace('remote=${!#}' + "\n", r'''remote=${!#}
if [[ $remote == *dispatch_reconnect_end=* && ! -f "$root/first-verdict-probe" ]]; then
    printf '%s\n' refused > "$root/first-verdict-probe"
    printf '%s\n' 'sh: python3: command not found' >&2
    exit 127
fi
''', 1)
                if loss == "command_cleanup":
                    self.fixture.update(run_cleanup_line="", run_ssh_status=255)
                    restart = f'        printf "%s\\n" {self.second_boot} > "$root/boot-uuid"\n'
                    if reply in ("damaged_verdict", "unreadable_verdict"):
                        restart += '        printf "%s\\n" "$key" > "$root/verdict-key"\n'
                    _ = ssh.write_text(source.replace(marker, restart, 1))
                else:
                    self.fixture.update(run_cleanup_line="mac_cleanup=0 32715571 59", run_ssh_status=0)
                    _ = ssh.write_text(source)
                    _ = holder.write_text(holder_source.replace(
                        '    status = mac_queue_worker.main(', f'''
    from scripts.mac_test import offload

    def lose_clearance(checkout):
        (fixture / "boot-uuid").write_text({self.second_boot!r} + "\\n")
        raise BlockingIOError(str(checkout) + ": the Mac restarted during folder clearance")

    patch.object(offload, "check_fixed_folder_clearance", lose_clearance).start()
    status = mac_queue_worker.main(''', 1))
                self.sync_fixture()

                if reply == "delayed":
                    delays = self.stub_directory / "verdict-delays"
                    delays.unlink(missing_ok=True)
                    offset = 0.0

                    def advance(seconds: float) -> None:
                        nonlocal offset
                        if seconds != eligibility.SERVER_ALIVE_INTERVAL_SECONDS:
                            time.sleep(seconds)
                            return
                        with delays.open("a", encoding="utf-8") as recorded:
                            print(seconds, file=recorded)
                        offset += seconds

                    clock = mock.Mock(wraps=time, monotonic=lambda: time.monotonic() + offset, sleep=advance)
                    with mock.patch.object(offload, "time", clock):
                        result = self.process_command(separate_stderr=True)
                    self.assertEqual(delays.read_text().splitlines(), [str(eligibility.SERVER_ALIVE_INTERVAL_SECONDS)])
                else:
                    result = self.process_command(separate_stderr=True)

                self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
                self.assert_wire("failed", "")
                ssh_commands = [event["args"][-1] for event in self.events_for("ssh")]
                launch, = (index for index, command in enumerate(ssh_commands) if "lint nextest" in command)
                check_after_verdict = ssh_commands[launch + 1:launch + 2]
                self.assertTrue(any("dispatch_reconnect_end=" in command for command in check_after_verdict),
                                "The first SSH call after the verdict did not check the boot")
                self.assertEqual(sum("dispatch_reconnect_end=" in command for command in ssh_commands), probes)
                if probes == 2:
                    self.assertIn("the Mac stays busy", result.stderr)
                if reply == "refused":
                    self.assertIn("SSH exited 127 without restart proof", result.stderr)
                    self.assertNotIn("the Mac stays busy", result.stderr)
                    self.assertNotIn("could not confirm that a lost run's leftovers ended", result.stderr)
                    self.assertFalse(any("the saved build folder could not be cleared" in command
                                         for command in ssh_commands))
                    self.assert_claim_is_kept()
                    checkout = Path((self.stub_directory / "fixed-checkout").read_text().strip())
                    keep = build_folders.copy_keep_file(checkout)
                    self.assertEqual(Path(keep.read_text().strip()).read_text().strip(), str(checkout))
                else:
                    self.assert_exact_folder_cleared()

    def reboot_fixture_mac(self) -> None:
        # The Mac selector reads processes. The fixture exposes an empty table after reboot.
        boot = self.stub_directory / "boot_id"
        selectors = self.stub_directory / "selectors"
        selectors.mkdir()
        write_shell(selectors / "pgrep",
                    f'[[ $(cat {shlex.quote(str(boot))}) == second-boot ]] || exit 2\n' + SELECTOR_STUB)
        for tool in ("lsof", "sleep"):
            write_shell(selectors / tool, SELECTOR_STUB)
        _ = boot.write_text("second-boot\n")
        self.fixture.update(selector_shell="sh", run_lines=[], run_status_reported=True, run_ssh_status=0)
        self.set_leftover_answer("clean")
        self.clear_events()

    def test_next_run_checks_and_releases_the_kept_claim_after_reboot(self) -> None:
        kept = self.lose_mac_run()
        self.reboot_fixture_mac()

        self.assertEqual(self.remote_claim(), kept)
        takeover = self.command("--no-fail-fast")

        self.assertEqual(takeover.returncode, 75, takeover.stdout + takeover.stderr)
        self.assert_wire("declined", "busy")
        cleanup, = self.leftover_events()
        self.assertEqual(cleanup["args"][-2], kept["remote_host"])
        self.assertTrue(cleanup["claimed"])
        assert "claim" in cleanup
        self.assertEqual(cleanup["claim"]["claim_id"], kept["claim_id"])
        self.assertNotEqual(cleanup["claim"]["pid"], kept["pid"])
        self.assertEqual(self.events_for("rsync"), [])
        self.assertIn("leftovers=0", (self.stub_directory / "selector-answer").read_text())
        with mock.patch.dict(os.environ, self.environment, clear=True):
            paths = claim_state.state_paths("mac")
            self.assertEqual(claim_state.read_claims(paths), ())
            self.assertEqual(mac_test.free_now(paths, self.config_path, self.repository), "free")

        result = self.command("--no-fail-fast")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_wire("passed", "")

    # The probe finds no process and keeps the claim for the next run (F1a).
    # A kept claim holds no work, so the Mac stays free and allowed.
    def test_service_observation_after_reboot_keeps_the_claim_and_leaves_the_mac_free(self) -> None:
        kept = self.lose_mac_run()
        self.reboot_fixture_mac()
        admission = caller_admission(self, self.root, self.environment)

        with admission.loop_turn(), mock.patch.dict(os.environ, self.environment, clear=True):
            request = admission.server.placement_requests[kept["episode"]]
            destination = request.constraints.candidates[0].destination
            key = admission.server.host_evidence_key(request, destination)
            admission.server.host_requests[key] = request
            evidence = admission.server.read_provider_evidence(key)
            admission.server.publish_host_evidence(evidence)
            _ = admission.run_pass()
            paths = claim_state.state_paths("mac")
            remaining = claim_state.read_claims(paths)
            free = mac_test.free_now(paths, self.config_path, self.repository)

        assert isinstance(evidence, placement.FreshHostEvidence)
        (reference, observation), = evidence.executions
        self.assertEqual({
            "eligibility": evidence.eligibility,
            "observed claim": reference.claim_id,
            "observation": type(observation),
            "selector answer": (self.stub_directory / "selector-answer").read_text(),
            "rsync calls": self.events_for("rsync"),
            "free": free,
            "kept claims": [claim.record["claim_id"] for claim in remaining],
            "claims holding work": [claim.record["claim_id"] for claim in remaining
                                    if mac_test.run_holds_work(claim.record)],
        }, {
            "eligibility": placement.AllowedHost(),
            "observed claim": kept["claim_id"],
            "observation": execution_identity.ExecutionEvidenceUnavailable,
            "selector answer": "",
            "rsync calls": [],
            "free": "free",
            "kept claims": [kept["claim_id"]],
            "claims holding work": [],
        })

    def test_placement_uses_natedev_when_the_mac_probe_fails(self) -> None:
        self.fixture.update(probe_status=255, probe_lines=[], probe_error="fixture Mac is off")
        self.sync_fixture()
        admission = caller_admission(self, self.root, self.environment)

        with admission.loop_turn(), mock.patch.dict(os.environ, self.environment, clear=True):
            request = placement_request(admission)
            mac, = request.constraints.candidates
            local = local_candidate(admission)
            request = replace(request, constraints=replace(request.constraints,
                repository=str(self.repository), candidates=(mac, local)))
            for candidate in request.constraints.candidates:
                key = admission.server.host_evidence_key(request, candidate.destination)
                admission.server.host_requests[key] = request
                evidence = admission.server.read_provider_evidence(key)
                if candidate == mac:
                    self.assertIsInstance(evidence, placement.FreshHostEvidence)
                    assert isinstance(evidence, placement.FreshHostEvidence)
                    self.assertEqual(evidence.eligibility, placement.TemporaryExclusion("unreachable"))
                admission.server.publish_host_evidence(evidence)
            reply, = admission.server.handle_request(request)

        self.assertIsInstance(reply, wire.LocalPlacementGranted)
        assert isinstance(reply, wire.LocalPlacementGranted)
        self.assertEqual(reply.assignment.destination, local.destination)
        self.assertEqual((reply.assignment.episode, reply.assignment.since), (request.episode, request.since))
        self.assertFalse(self.claim_file.exists())
        self.assertEqual(self.events_for("rsync"), [])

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
                         deadline: offload.CommandDeadline = offload.NO_COMMAND_TIME_LIMIT, *,
                         stdin: int | None = None, environment: Mapping[str, str] | None = None, errors: str = "strict"
                         ) -> offload.CapturedCommandResult:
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


class VerifyMacReturnTests(VerifyMacOffloadFixture):
    def install_real_offload(self, *, cut_receipt: bool) -> OffloadCommandFixture:
        transport = OffloadCommandFixture()
        transport.stub_directory = self.runner_state
        boot = MacReturnTests.first_boot
        transport.fixture["probe_lines"] = [
            "free_gib=1000", "host=Mac", "rc=0", f"dispatch_mac_id={MacReturnTests.machine_id}",
            f"dispatch_mac_boot={boot}",
        ]
        if not cut_receipt:
            transport.fixture.update(run_status_reported=False, run_ssh_status=255,
                run_lines=[{"stream": "ssh_stderr", "text": "client_loop: send disconnect: Broken pipe"}])
        transport.sync_fixture()
        _ = (self.runner_state / "boot-uuid").write_text(boot + "\n")
        write_shell(self.bin_directory / "ioreg", f"""printf '%s\\n' '"IOPlatformUUID" = "{MacReturnTests.machine_id}"'""")
        write_shell(self.bin_directory / "sysctl", 'cat "$MAC_TEST_STUB_DIR/boot-uuid"\n')
        self.write_executable(self.bin_directory / "pgrep", "raise SystemExit(1)\n")
        self.write_executable(self.bin_directory / "lsof", "raise SystemExit(0)\n")
        self.write_executable(self.runner_state / "fixed-folder-holder", FIXED_FOLDER_HOLDER)

        ssh = r'''
root=$MAC_TEST_STUB_DIR
for remote do :; done
if [[ $remote == *dispatch_reconnect_end=* ]]; then
    if [[ -f "$root/live-reconnect-sent" ]]; then
        printf '%s\n' 'client_loop: send disconnect: Broken pipe' >&2
        exit 255
    fi
    printf '%s\n' live > "$root/live-reconnect-sent"
    exec python3 - "$remote" <<'RECONNECT'
import fcntl
from pathlib import Path
import shlex
import subprocess
import sys

command = sys.argv[1]
relative = Path(shlex.split(command)[-3])
lock = (Path.home() / relative).with_suffix(".lock")
lock.parent.mkdir(parents=True, exist_ok=True)
with lock.open("ab") as holder:
    fcntl.flock(holder, fcntl.LOCK_EX)
    sys.exit(subprocess.run(["/bin/sh", "-c", command], check=False).returncode)
RECONNECT
fi
if [[ $remote == *dispatch_start_settled=* &&
      ( $remote == *'select_leftovers()'* || $remote == *'the saved build folder could not be cleared'* ) ]]; then
    exec /bin/sh -c "$remote"
fi
'''
        if cut_receipt:
            ssh += r'''
if [[ $remote == *'mac_queue_run.py hold-offload-folder '* && ! -f "$root/transport-resumed" ]]; then
    if [[ -f "$root/silent-holder" ]]; then
        if IFS= read -r -n 1 acknowledgement; then exit 99; fi
        printf '%s\n' 'stdin closed' > "$root/silent-holder"
        exit 1
    fi
    cat "$root/folder-receipt"
    cat "$root/folder-stderr" >&2
    exit "$(< "$root/folder-ssh-status")"
fi
'''
        write_shell(self.bin_directory / "ssh", ssh + OFFLOAD_COMMAND_STUB)
        write_shell(self.bin_directory / "rsync", OFFLOAD_COMMAND_STUB)
        _ = write_config_fixture(Path(self.environment["MAC_TEST_CONFIG"]),
            f"offload=on\nhost=mac\nlinux_only.{self.root.name}=\n"
            + "# range: 5e-324..\nleftover_timeout_s=10\n", template="mac_test")
        registry = self.root / "build_targets.conf"
        _ = registry.write_text(registry.read_text().replace(
            f"unreachable_wait_seconds={UNREACHABLE_WAIT_FIXTURE_SECONDS}", "unreachable_wait_seconds=5"))
        self.write_executable(self.runner, """import sys
from scripts.mac_test import eligibility, offload

eligibility.SERVER_ALIVE_INTERVAL_SECONDS = 1
sys.exit(offload.main())
""")
        self.environment.update(MAC_TEST_STUB_DIR=str(self.runner_state),
                                VERIFY_MAC_TEST_SCRIPT=str(Path(mac_test.__file__)))
        return transport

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

    def check_real_offload_retry(self, *, cut_receipt: bool, holder_status: int = 255, receipt: str = "",
                                 diagnostic: str = "", expected: str = "unreachable",
                                 silent_holder: bool = False) -> None:
        transport = self.install_real_offload(cut_receipt=cut_receipt)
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
            if cut_receipt:
                self.assertEqual(first.outcome, placement.PrelaunchRefused("unreachable"))
            self.wait_until(delayed.exists, "the Mac retry deadline", (process,), directory=self.runner_state)
            if cut_receipt:
                self.assertEqual(authorizations, [])
            else:
                self.assertIsInstance(first.outcome, placement.AttemptOutcomeUnavailable)
                self.assertIsInstance(first.path, placement.DispatchPathPending)
                self.assertEqual(authorizations, [first.assignment])
            transport.fixture.update(run_lines=[], run_status_reported=True, run_ssh_status=0)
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

    def test_mac_only_reports_the_setup_failure_after_restart(self) -> None:
        transport = self.install_real_offload(cut_receipt=False)
        transport.fixture.update(run_status_line="mac_nextest_setup=failed", run_status_reported=True,
                                 run_cleanup_line="", run_ssh_status=255)
        transport.sync_fixture()
        ssh = self.bin_directory / "ssh"
        source = ssh.read_text()
        reconnect = source.index('if [[ $remote == *dispatch_reconnect_end=* ]]')
        settle = source.index('if [[ $remote == *dispatch_start_settled=*', reconnect)
        # Run the reconnect check without the live fence from the retry fixture.
        source = source[:reconnect] + r'''if [[ $remote == *dispatch_reconnect_end=* ]]; then
    exec /bin/sh -c "$remote"
fi
''' + source[settle:]
        marker = "        # The fixed folder holder retires its fence.\n"
        _ = ssh.write_text(source.replace(marker,
            f'        printf "%s\\n" {MacReturnTests.second_boot} > "$root/boot-uuid"\n'
            + '        printf "%s\\n" setup >> "$root/step-launches"\n', 1))
        admission = caller_admission(self, self.root, self.environment)
        handle = admission.server.handle_request
        reports: list[wire.ExecutionReport] = []

        def record_report(request: wire.Request,
                          connection: service.Connection | service.NoConnection = service.NO_CONNECTION) -> list[wire.Reply]:
            if isinstance(request, wire.ExecutionReport):
                reports.append(request)
            return handle(request, connection)

        with mock.patch.object(admission.server, "handle_request", side_effect=record_report):
            result = self.verify("test", "sample", "--mac", "needs macOS", "--no-cache")

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("mac_test: nextest setup failed\n", result.stderr)
        self.assertIn("verify.sh: test on the Mac refused: the Mac claim state cannot be read;", result.stderr)
        self.assertNotIn("the Mac does not answer; stop and submit again", result.stderr)
        report, = reports
        self.assertEqual(report.outcome, placement.PrelaunchRefused("state"))
        self.assertEqual(report.path, placement.DispatchPathSettled())
        call = self.last_call()
        parsed = offload_record(call["mac"], call["mac_reason"], call["local_reason"], call["mac_s"],
                               call["outcome"])
        self.assertIsInstance(parsed, OffloadDeclined)
        assert isinstance(parsed, OffloadDeclined)
        self.assertEqual(parsed.reason, "state")
        self.assertEqual((self.runner_state / "step-launches").read_text().splitlines(), ["setup"])
        self.assertEqual(self.local_runs(), [])

    def test_mac_only_waits_through_unreachable_and_retries_a_restarted_attempt(self) -> None:
        admission = caller_admission(self, self.root, self.environment)
        controls = caller_provider_controls(self, admission)
        controls.set_host("mac", placement.TemporaryExclusion("unreachable"))
        admission.configure(remote_decline_wait_seconds=10)
        handle = admission.server.handle_request
        refusals: list[str] = []
        authorizations: list[placement.PlacementAssignment] = []
        delayed: list[str] = []

        def read_host(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            evidence = controls.read(key)
            if key.destination.target == "mac" and isinstance(evidence, placement.FreshHostEvidence):
                return replace(evidence, probe_answered=isinstance(evidence.eligibility, placement.AllowedHost))
            return evidence

        def record_refusal(request: wire.Request,
                           connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                           ) -> list[wire.Reply]:
            replies = handle(request, connection)
            if isinstance(request, wire.PlacementRequest):
                for reply in replies:
                    if isinstance(reply, wire.DispatchStatus) and reply.reason == "unreachable":
                        refusals.append(request.episode)
                    if isinstance(reply, wire.DispatchStatus) and reply.reason == "retry deadline has not passed":
                        delayed.append(request.episode)
            authorizations.extend(reply.assignment for reply in replies if isinstance(reply, wire.FirstAuthorization))
            return replies

        source = self.runner.read_text()
        selection = '\nif "--assignment-file" in arguments:\n    if (mode == "passed"'
        first_result = '''
if attempt == 1:
    mode, reason, runner_status = "lost", "mac_restarted", 75
elif attempt == 2:
    mode, reason, runner_status = "declined", "unreachable", 75
'''
        source = source.replace(selection, first_result + selection, 1)
        _ = self.runner.write_text(source.replace(
            'fixture_outcome = placement.AttemptDeclined("lost")',
            'fixture_outcome = placement.AttemptLost(placement.MacOutage.MAC_STATUS_MISSING, time.time())', 1))
        with (mock.patch.object(admission.server, "host_probe", side_effect=read_host),
              mock.patch.object(admission.server, "handle_request", side_effect=record_refusal)):
            process = self.start_verify("test", "sample", "--mac", "needs macOS", "--no-cache",
                                        extra={"TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0",
                                               "TEST_PROVIDER_ALLOW_RUNNER_REFUSALS": "1"})
            self.wait_until(lambda: bool(refusals), "the unreachable Mac queue reply", (process,))
            controls.set_host("mac", placement.AllowedHost())
            self.wait_until(lambda: bool(delayed), "the Mac retry deadline", (process,))
            controls.advance(10)
            result = self.finish_verify(process)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(len(self.runner_events()), 3)
        self.assertEqual(refusals[0], delayed[0])
        self.assertEqual({assignment.episode for assignment in authorizations}, {refusals[0]})
        self.assertEqual(len({assignment.attempt for assignment in authorizations}), 3)


if __name__ == "__main__":
    _ = unittest.main()
