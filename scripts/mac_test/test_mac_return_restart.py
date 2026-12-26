"""Check Mac claim and offload recovery after a restart."""

from __future__ import annotations
from dataclasses import replace
import os
from pathlib import Path
import shlex
import time
import unittest
from unittest import mock
from scripts.build_queue import admission_protocol as wire, admission_service as service, execution_identity, placement
from scripts.build_queue.admission_test_support import caller_admission, caller_provider_controls
from scripts.build_queue.placement_test_support import local_candidate, placement_request
from scripts.buildlog.mac_outcome import OffloadDeclined, offload_record
from scripts.direct import runner_result
from scripts.lib import build_folders
from scripts.mac_test import claim_state, eligibility, mac_test, offload
from scripts.mac_test.offload_test_commands import SELECTOR_STUB, write_shell
from scripts.mac_test.mac_return_test_support import MacReturnFixture, VerifyMacReturnFixture


class MacReturnTests(MacReturnFixture):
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
                    main_call = "status = mac_queue_worker.main("
                    self.assertIn(main_call, holder_source)
                    _ = holder.write_text(holder_source.replace(main_call, f'''
from scripts.mac_test import offload_folder_record

def lose_clearance(checkout):
    (fixture / "boot-uuid").write_text({self.second_boot!r} + "\\n")
    raise BlockingIOError(str(checkout) + ": the Mac restarted during folder clearance")

offload_folder_record.check_fixed_folder_clearance = lose_clearance
{main_call}''', 1))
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


class VerifyMacReturnTests(VerifyMacReturnFixture):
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
        self.check_mac_only_retry("mac_restarted")

    def test_mac_only_retries_the_same_episode_after_an_outage(self) -> None:
        self.check_mac_only_retry("cleanup_unconfirmed\noutage=MAC_STATUS_MISSING\noutage_since=1000")

    def check_mac_only_retry(self, lost_reason: str) -> None:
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
        first_result = f'''
if attempt == 1:
    mode, reason, runner_status = "lost", {lost_reason!r}, 75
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
