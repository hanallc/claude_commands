"""Test offload probe."""
from __future__ import annotations
from typing import TYPE_CHECKING, ClassVar, TextIO, override
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
import json
import os
import signal
import subprocess
import tempfile
import time
import unittest
import warnings
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast
from unittest import mock
from scripts.build_queue import execution_identity
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_config_fixture
from scripts.lib.fork_test_support import ForkLeader, GroupStreams, forked_main
from scripts.lib.process_group import send_process_group
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.mac_test import claim_state, command_capture, eligibility, mac_test, offload
from scripts.build_queue import admission_client, admission_protocol as wire, admission_records, placement
from scripts.build_queue.admission_test_support import caller_admission
if TYPE_CHECKING:
    from scripts.lib import copy_record
else:
    from scripts.lib import copy_record
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, isolated_staff_file
from scripts.copies import copies
from scripts.mac_test.offload_test_support import HANA, hold_fixture_offload_folder, split_mac_run_command
from scripts.mac_test.test_floor_sweep import install_floor_sweep_stub
from scripts.mac_test.offload_command_test_support import MacCommandFixture


@dataclass
class _ClaimChild:
    leader: ForkLeader
    stdout: TextIO
    stderr: TextIO
    text: bool

    @property
    def pid(self) -> int:
        return self.leader.pid

    @property
    def returncode(self) -> int | None:
        return self.leader.returncode

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float = TEST_HANG_GUARD_SECS) -> int:
        return self.leader.wait(timeout)

    def kill(self) -> None:
        if self.returncode is None:
            send_process_group(self.pid, signal.SIGKILL)

    def terminate(self) -> None:
        if self.returncode is None:
            send_process_group(self.pid, signal.SIGTERM)

    def close(self) -> None:
        if self.returncode is None:
            self.kill()
            _ = self.wait()

    def communicate(self, timeout: float | None = None) -> tuple[str, str] | tuple[bytes, bytes]:
        _ = self.wait(TEST_HANG_GUARD_SECS if timeout is None else timeout)
        with self.stdout, self.stderr:
            _ = self.stdout.seek(0)
            _ = self.stderr.seek(0)
            if self.text:
                return self.stdout.read(), self.stderr.read()
            return self.stdout.buffer.read(), self.stderr.buffer.read()


class _ClaimProcesses:
    def __init__(self, case: OffloadCommandTests) -> None:
        self.case: OffloadCommandTests = case

    def __getattr__(self, name: str) -> object:
        return cast(object, getattr(subprocess, name))

    def Popen(self, arguments: Sequence[str], **options: object) -> object:
        script = Path(mac_test.__file__)
        launcher = (str(script.parents[1] / "lib/py"), str(script))
        command = tuple(arguments[:3])
        if not self.case.first_release_started or command not in ((*launcher, "claim"), (*launcher, "release")):
            process = cast(Callable[..., object], subprocess.Popen)(arguments, **options)
            if command == (*launcher, "release"):
                type(self.case).first_release_started = True
            return process

        assert options["stdout"] == options["stderr"] == subprocess.PIPE
        assert options.get("stdin") is None and options.get("env") is None
        admission = caller_admission(self.case, self.case.root, self.case.environment)
        stdout = self.case.enterContext(tempfile.TemporaryFile(mode="w+", encoding="utf-8"))
        stderr = self.case.enterContext(tempfile.TemporaryFile(mode="w+", encoding="utf-8"))
        with open(0, encoding="utf-8", closefd=False) as stdin, admission.loop_turn():
            streams = GroupStreams(stdin, stdout, stderr, cast(tuple[int, ...], options.get("pass_fds", ())))
            # The admission loop pauses between turns. Keep the parent fork warning out of the command output.
            with warnings.catch_warnings():
                warnings.filterwarnings(
                    "ignore", r"This process \(pid=\d+\) is multi-threaded, use of fork\(\) may lead to deadlocks in the child\.$",
                    DeprecationWarning, module=r"scripts\.lib\.fork_test_support$",
                )
                leader = forked_main(mac_test.main, arguments[1:], dict(os.environ), Path.cwd(), group=streams)
        child = _ClaimChild(leader, stdout, stderr, options.get("text") is True)
        self.case.addCleanup(child.close)
        return child


class OffloadCommandTests(MacCommandFixture):
    first_release_started: ClassVar[bool] = False

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        # Keep the first claim and release on the real launcher for each suite run.
        cls.first_release_started = False

    @override
    def setUp(self) -> None:
        super().setUp()
        processes = _ClaimProcesses(self)
        for module in (offload, command_capture):
            _ = self.enterContext(mock.patch.object(module, "subprocess", processes))

    def test_unreachable_status_sets_backoff_without_a_second_probe(self) -> None:
        self.fixture["probe_status"] = 255
        self.sync_fixture()
        self.assert_declined(self.command(), "unreachable")
        self.assert_probe_and_settlement_use_the_same_fence()

        self.clear_events()
        self.assert_declined(self.command(), "backoff")
        self.assertEqual(self.events(), [])

    def test_invalid_backoff_file_does_not_skip_probe(self) -> None:
        self.state_directory.mkdir()
        _ = (self.state_directory / "unreachable_until").write_text(
            "not a number\n", encoding="utf-8"
        )
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue((self.stub_directory / "probe-started").exists())
        self.assertEqual(len(self.mac_probe_events()), 1)
        _ = self.remote_lint_event()

    def test_probe_timeout_declines_as_unreachable(self) -> None:
        self.fixture["hold_probe"] = True
        self.sync_config()
        self.sync_fixture()
        original_launch = subprocess.Popen
        original_communicate = cast(Callable[[subprocess.Popen[str], str | None, float | None], tuple[str, str]],
                                    original_launch.communicate)

        def communicate(process: subprocess.Popen[str], input: str | None = None,
                        timeout: float | None = None) -> tuple[str, str]:
            arguments = cast(Sequence[str], process.args)
            if "\nprobe_status=$?\n" in arguments[-1]:
                assert timeout is not None
                self.wait_for_path(self.stub_directory / "probe-started")
                raise subprocess.TimeoutExpired(process.args, timeout)
            return original_communicate(process, input, timeout)

        with mock.patch.object(original_launch, "communicate", communicate):
            result = self.command(separate_stderr=True)
        self.assert_declined(result, "unreachable")
        self.assertRegex(result.stderr, r"^mac_test: could not reach the Mac: .*300.*\n$")
        self.assertRegex(result.stderr, r"(?i)tim(?:e|ed).*out|limit|finish")
        self.assertTrue((self.stub_directory / "probe-started").exists())
        self.assert_probe_and_settlement_use_the_same_fence()

    def test_probe_without_final_status_declines_as_unreachable(self) -> None:
        self.fixture["probe_lines"] = self.fixture["probe_lines"][:-1]
        self.sync_fixture()
        result = self.command(separate_stderr=True)
        self.assert_declined(result, "unreachable")
        self.assertEqual(result.stderr, "mac_test: could not reach the Mac: the probe answer could not be read\n")
        self.assert_probe_and_settlement_use_the_same_fence()

    def test_failed_probe_prints_collapsed_ssh_error_before_unreachable_decline(self) -> None:
        self.fixture["probe_status"] = 255
        self.fixture["probe_error"] = "ssh:\tconnection refused\n  host mac is unavailable  "
        self.sync_fixture()
        result = self.command(separate_stderr=True)
        self.assert_declined(result, "unreachable")
        self.assertEqual(result.stderr, "mac_test: could not reach the Mac: host mac is unavailable\n")
        self.assertEqual(self.events_for("rsync"), [])
        self.assertTrue((self.state_directory / "unreachable_until").exists())

    def test_other_build_processes_do_not_decline_mac_tests(self) -> None:
        self.fixture["probe_lines"] = [
            "procs=1",
            "free_gib=120",
            "host=Mac",
            "rc=0",
        ]
        self.sync_fixture()
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")
        self.assertEqual(len(self.mac_probe_events()), 1)
        _ = self.remote_lint_event()
        self.assertEqual(len(self.events_for("rsync")), 1)

    def test_run_settings_selects_alternate_host_and_budget_over_environment_default(self) -> None:
        hold_fixture_offload_folder(self, self.root / "build/hana/mac")
        alternate = self.root / "alternate settings.conf"
        values = {**self.config, "host": "alternate-mac", "mac_budget_gib.hana": "8"}
        _ = write_config_fixture(alternate, "".join(f"{key}={value}\n" for key, value in values.items()),
                                 template="mac_test")
        linux_settings = self.root / "linux.conf"
        _ = write_config_fixture(linux_settings, "host=fixture-linux\nkinds=test\n", template="mac_test")
        registry = Path(self.environment["CONF_DIR"]) / "build_targets.conf"
        _ = write_config_fixture(registry, "targets=mac,builder\nkind.mac=ssh\nplatform.mac=macos\n"
            + f"settings.mac={alternate}\nkind.builder=ssh\nplatform.builder=linux\nsettings.builder={linux_settings}\n"
            + UNREACHABLE_WAIT_FIXTURE)
        request_placement = admission_client.request_placement

        def submit(request: wire.PlacementRequest
                   ) -> wire.Assignment | wire.LocalPlacementGranted | wire.PlacementWait | wire.DispatchStatus:
            self.assertEqual(request.plan, admission_records.StepPlan(1, 1))
            self.assertEqual([candidate.settings for candidate in request.constraints.candidates
                              if candidate.destination.target == "mac"],
                             [placement.ExplicitProviderSettings(alternate.resolve())])
            return request_placement(request)

        # No caller names a machine (L2602 part a): the queue's assignment gives the target.
        for index, settings in enumerate((alternate, alternate.relative_to(self.root))):
            with self.subTest(settings=settings), mock.patch.object(
                    admission_client, "request_placement", side_effect=submit):
                self.clear_events()
                if index == 0:
                    result = self.command(settings=settings, direct_placement=True)
                    self.assertEqual(result.returncode, 0, result.stdout)
                    self.assert_wire("passed", "")
                    probe, = self.mac_probe_events()
                    run = self.remote_lint_event()
                    self.assertEqual(probe["args"][-2], "alternate-mac")
                    self.assertEqual(run["args"][-2], "alternate-mac")
                    self.assertIn("LINT_SWEEP_BUDGET_GIB=8", run["args"][-1])
                    remote_words, _ = split_mac_run_command(run["args"][-1])
                    lint_index = remote_words.index("~/.claude/scripts/lint/lint")
                    self.assertIn("MACOSX_DEPLOYMENT_TARGET=14.0", remote_words)
                    self.assertLess(remote_words.index("MACOSX_DEPLOYMENT_TARGET=14.0"), lint_index)
                    self.assertEqual(remote_words[lint_index + 1 :], ["nextest"])
                    checkout = (self.stub_directory / "fixed-checkout").read_text().strip()
                    self.assertEqual(self.events_for("rsync")[0]["args"][-1], f"alternate-mac:{checkout}/")
                    continue
                observed: list[tuple[eligibility.OffloadConfig, offload.OffloadRequest]] = []

                def observe(_controller: offload.ProcessController, config: eligibility.OffloadConfig,
                            request: offload.OffloadRequest, _started: float) -> offload.MacOffloadResult:
                    observed.append((config, request))
                    return offload.PassedOnMac(0)

                with mock.patch.object(offload, "run_offload", side_effect=observe):
                    result = self.command(settings=settings, call_id="settings",
                                          direct_placement=True)
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assert_wire("passed", "")
                config, request = observed[0]
                with mock.patch.dict(os.environ, self.environment, clear=True):
                    prefix = offload.ssh_prefix(config)
                    remote = offload.remote_test_command(config, request, HANA)
                    mirror = offload.request_remote_folder(config, request, HANA)
                    copied = copies.remote_rsync(self.repository, mirror, self.root / "excludes",
                                                  offload.ssh_options(config.connection))
                self.assertEqual(prefix[-1], "alternate-mac")
                self.assertIn("LINT_SWEEP_BUDGET_GIB=8", remote)
                remote_words, _ = split_mac_run_command(remote)
                lint_index = remote_words.index("~/.claude/scripts/lint/lint")
                self.assertIn("MACOSX_DEPLOYMENT_TARGET=14.0", remote_words)
                self.assertLess(remote_words.index("MACOSX_DEPLOYMENT_TARGET=14.0"), lint_index)
                self.assertEqual(remote_words[lint_index + 1 :], ["nextest"])
                self.assertEqual(copied[-1], f"alternate-mac:{self.root / 'build/hana/mac'}/")

    def test_low_disk_declines_after_probe(self) -> None:
        install_floor_sweep_stub(self)
        self.fixture["probe_lines"] = ["free_gib=59", "host=Mac", "rc=0"]
        self.sync_fixture()
        self.assert_declined(self.command(), "disk")
        self.assertEqual(self.events_for("rsync"), [])
        [arguments] = [event["args"] for event in self.events_for("ssh")
                       if "sweep.py --mac-floor-deadline " in event["args"][-1]]
        self.assertIn("-tt", arguments)
        self.assertEqual(arguments[arguments.index("-S") + 1], "none")

    def test_battery_power_does_not_decline_mac_tests(self) -> None:
        self.assertNotIn("pmset", offload.probe_script(eligibility.KnownRepository("hana")))
        self.fixture["probe_lines"] = ["power=battery", "free_gib=120", "host=Mac", "rc=0"]
        self.sync_fixture()
        self.use_fixture_probe()
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assert_wire("passed", "")

    def test_claim_exit_reasons_never_reach_external_commands(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.state_directory.mkdir()
        block = {
            "version": 2,
            "holder": "alice",
            "for": "demo",
            "since": now.isoformat(),
            "expires": (now + timedelta(hours=1)).isoformat(),
            "session": None,
            "showrunner": None,
            "state": "active",
            "ci": "not_configured",
            "free_message": {"kind": "not_needed"},
        }
        _ = (self.state_directory / "block.json").write_text(
            json.dumps(block), encoding="utf-8"
        )
        self.assert_declined(self.command(assigned_adapter=True), "blocked")
        self.assertEqual(self.events(), [])

        (self.state_directory / "block.json").unlink()
        claimed = self.state_command(
            "claim",
            "--pid",
            str(os.getpid()),
            "--what",
            "other tests",
            "--worktree",
            str(self.repository),
        )
        self.assertEqual(claimed.returncode, 0, claimed.stdout + claimed.stderr)
        busy = self.command(assigned_adapter=True)
        self.assertEqual(busy.returncode, 75, busy.stdout)
        self.assertTrue(busy.stdout.endswith("mac_test: not running on the Mac (busy)\n"), busy.stdout)
        self.assertIn("busy", busy.stdout)
        self.assert_wire("declined", "busy")
        self.assertEqual(self.wire_result().get("holder"), "other tests")
        self.assertTrue(self.claim_file.exists())
        self.assertEqual(self.events(), [])
        claim = self.remote_claim()
        released = self.state_command("release", "--pid", str(os.getpid()), "--claim-id", claim["claim_id"],
                                      "--episode", claim["episode"], "--attempt", claim["attempt"])
        self.assertEqual(released.returncode, 0, released.stdout + released.stderr)

        _ = (self.state_directory / "block.json").write_text(
            "damaged\n", encoding="utf-8"
        )
        unreadable = self.command(assigned_adapter=True)
        self.assert_declined(unreadable, "state")
        self.assertIn("state unreadable", unreadable.stdout)
        self.assertIn("block.json", unreadable.stdout)
        self.assertEqual(self.events(), [])

    def test_retained_expired_block_still_declines_and_prints_holder_diagnostic(self) -> None:
        self.state_directory.mkdir()
        now = datetime.now(timezone.utc)
        block = {"version": 2, "holder": "alice", "for": "restore CI first",
                 "since": (now - timedelta(hours=2)).isoformat(),
                 "expires": (now - timedelta(seconds=1)).isoformat(),
                 "session": None, "showrunner": None, "state": "active",
                 "ci": "off_by_this_block", "free_message": {"kind": "not_needed"}}
        path = self.state_directory / "block.json"
        _ = path.write_text(json.dumps(block))
        before = path.read_bytes()
        result = self.command(assigned_adapter=True)
        self.assert_declined(result, "blocked")
        self.assertIn("blocked by alice: restore CI first", result.stdout)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.events(), [])

    def test_repeated_busy_decline_is_silent_and_preserves_wire_result(self) -> None:
        claimed = self.state_command("claim", "--pid", str(os.getpid()), "--what", "other tests",
                                     "--worktree", str(self.repository))
        self.assertEqual(claimed.returncode, 0, claimed.stdout + claimed.stderr)
        first = self.command(separate_stderr=True, assigned_adapter=True)
        first_wire = self.wire_result()
        self.assertEqual(first.stdout, "mac_test: not running on the Mac (busy)\n")
        self.assertTrue(first.stderr)
        repeated = self.command(last_decline="busy", separate_stderr=True, assigned_adapter=True)
        self.assertEqual((repeated.returncode, repeated.stdout, repeated.stderr), (75, "", ""))
        self.assertEqual(repeated.returncode, first.returncode)
        self.assertEqual(self.wire_result()["mac"], first_wire["mac"])
        self.assertEqual(self.wire_result()["reason"], first_wire["reason"])
        self.assertEqual(self.wire_result().get("holder"), "other tests")
        self.assertEqual(self.events(), [])
        self.assertTrue(self.claim_file.exists())

    def test_a_direct_busy_result_releases_its_place_before_the_attempt_log_finishes(self) -> None:
        admission = caller_admission(self, self.root, self.environment)
        replies: list[wire.Reply] = []
        waiting: list[str] = []
        results: list[str] = []

        def write_attempt(request: offload.OffloadRequest, *_: object) -> None:
            results.append(self.wire_result()["reason"])
            assert isinstance(request.placement, offload.AssignedOffloadRequest)
            assignment = request.placement.assignment
            with admission.loop_turn():
                server = admission.server
                submitted = server.placement_requests[assignment.episode]
                waiting.extend(server.waiters)
                peer = admission.request()
                second = replace(submitted, episode=peer.episode, since=peer.since, identity=peer.identity,
                                 owner=placement.SubmittingOwner(server.host, peer.owner.pid, peer.owner.start_time))
                key = server.host_evidence_key(second, assignment.destination)
                attempt_key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
                report = server.assignments[attempt_key].terminal_report
                assert isinstance(report, placement.TerminalAttemptReport)
                server.publish_host_evidence(placement.FreshHostEvidence(
                    key, report.received_at, "", placement.AllowedHost()))
                replies.extend(server.handle_request(second))
                admission.clock.advance(1)
                server.publish_host_evidence(placement.FreshHostEvidence(
                    key, admission.clock.now(), "", placement.AllowedHost()))
                replies.extend(server.handle_request(second))

        busy = offload.BusyMacDecline(offload.UnreadableMacHolder(), 0)
        with (mock.patch.object(offload, "run_offload", return_value=busy),
              mock.patch.object(offload, "persist_attempt", side_effect=write_attempt)):
            result = self.command(direct_placement=True)
        self.assertEqual(result.returncode, 75, result.stdout)
        self.assertEqual(results, ["busy"])
        self.assertEqual(waiting, [])
        before, after = replies
        self.assertIsInstance(before, wire.PlacementWait)
        self.assertIsInstance(after, wire.Assignment)
        assert isinstance(before, wire.PlacementWait) and isinstance(after, wire.Assignment)
        self.assertEqual(after.assignment.episode, before.episode)

    def test_a_direct_busy_result_write_failure_still_ends_the_episode(self) -> None:
        admission = caller_admission(self, self.root, self.environment)
        busy = offload.BusyMacDecline(offload.UnreadableMacHolder(), 0)
        with (mock.patch.object(offload, "run_offload", return_value=busy),
              mock.patch.object(offload, "write_result", side_effect=OSError("result write failed"))):
            result = self.command(direct_placement=True)

        self.assertEqual(result.returncode, 75)
        self.assertIn("result write failed", result.stdout)
        self.assertFalse(self.result_path.exists())
        with admission.loop_turn():
            saved, = admission.server.assignments.values()
            self.assertEqual(saved.state, placement.ClosedAssignment("cancelled"))
            self.assertEqual(saved.retry, placement.DoNotRetry("busy"))
            report = saved.terminal_report
            assert isinstance(report, placement.TerminalAttemptReport)
            self.assertEqual(report.outcome, placement.AttemptCancelled("busy"))

    def test_changed_decline_prints_normally_and_repeated_blocked_decline_is_silent(self) -> None:
        self.state_directory.mkdir()
        now = datetime.now(timezone.utc)
        block = {"version": 2, "holder": "alice", "for": "restore CI first",
                 "since": now.isoformat(), "expires": (now + timedelta(hours=1)).isoformat(),
                 "session": None, "showrunner": None, "state": "active",
                 "ci": "not_configured", "free_message": {"kind": "not_needed"}}
        _ = (self.state_directory / "block.json").write_text(json.dumps(block))
        first = self.command(separate_stderr=True, assigned_adapter=True)
        changed = self.command(last_decline="busy", separate_stderr=True, assigned_adapter=True)
        self.assertEqual((changed.returncode, changed.stdout, changed.stderr),
                         (first.returncode, first.stdout, first.stderr))
        self.assertEqual(changed.stdout, "mac_test: not running on the Mac (blocked)\n")
        self.assertIn("blocked by alice: restore CI first", changed.stderr)
        self.assert_wire("declined", "blocked")
        repeated = self.command(last_decline="blocked", separate_stderr=True, assigned_adapter=True)
        self.assertEqual((repeated.returncode, repeated.stdout, repeated.stderr), (75, "", ""))
        self.assert_wire("declined", "blocked")
        self.assertEqual(self.events(), [])

    def test_copy_failure_releases_claim(self) -> None:
        self.environment["CLAUDE_SESSION_NAME"] = "fixture offload copy"
        self.config["mirror_busy_backoff_s"] = "120"
        self.sync_config()
        self.fixture["rsync_status"] = 23
        self.sync_fixture()
        self.assert_declined(self.command(), "copy")
        probe, settlement = self.events_for("ssh")
        self.assertIn(".folder || exit 75", probe["args"][-1])
        self.assertIn("dispatch_start_settled=", settlement["args"][-1])
        self.assertIn("claim", probe)
        assert "claim" in probe
        claim = probe["claim"]
        identity = claim_state.ClaimIdentity(claim["claim_id"], claim["episode"], claim["attempt"])
        self.assertIn(offload.pending_start_key(identity), settlement["args"][-1])
        self.assertEqual(len(self.events_for("rsync")), 1)
        self.assert_claimed_commands()
        path = self.state_directory / "mirror-busy-hana.until"
        self.assertFalse(path.exists())
        self.fixture["rsync_status"] = 0
        self.sync_fixture()
        config = eligibility.read_config(self.config_path)
        request = offload.OffloadRequest(self.repository, "hana", "busy", offload.NO_RESULT_FILE, (),
                                        owner="verify", target="mac", holder_session="fixture")
        mirror = offload.request_mirror(config, request, HANA)
        with mock.patch.dict(os.environ, self.environment), copies.remote_lease(mirror):
            result = self.command()
            self.assertEqual(result.returncode, 75, result.stdout)
            self.assertEqual(result.stdout, "mac_test: not running on the Mac (busy)\n")
            self.assert_wire("declined", "busy")
        self.assertGreater(float(path.read_text()), time.time())
        self.assertLessEqual(float(path.read_text()), time.time() + 120)
        result = self.command()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse(path.exists())
        self.fixture["run_status_reported"] = False
        self.fixture["run_ssh_status"] = copy_record.COPY_ERROR_STATUS
        self.fixture["run_lines"] = [{"stream": "stdout", "text": "copies: /mirror/hana: busy; held by session grep"}]
        self.add_mirror_refusal_result('    exit "$run_ssh_status"', "$remote", {"session": "grep"})
        self.sync_fixture()
        result = self.command(direct_placement=True)
        self.assertEqual(result.returncode, 75, result.stdout)
        self.assert_wire("declined", "busy")
        self.assertEqual(self.wire_result().get("holder"), "last recorded mirror session grep")
        self.assertNotIn("without a final status", result.stdout)
        self.assertTrue(path.exists())
        self.assertFalse(self.claim_file.exists())

        admission = caller_admission(self, self.root, self.environment)
        with admission.loop_turn():
            assigned = [saved for saved in admission.server.assignments.values()
                        if isinstance(saved.permission, placement.PermissionConsumed)]
            self.assertTrue(assigned)
            for saved in assigned:
                if isinstance(saved.state, placement.ClosedAssignment):
                    continue
                submitted = admission.server.placement_requests[saved.assignment.episode]
                key = admission.server.host_evidence_key(submitted, saved.assignment.destination)
                admission.server.publish_host_evidence(admission.server.host_probe(key))
        _ = admission.run_pass()
        with admission.loop_turn():
            self.assertTrue(all(isinstance(admission.server.assignments[execution_identity.attempt_key(
                saved.assignment.episode, saved.assignment.attempt)].state, placement.ClosedAssignment)
                for saved in assigned), assigned)

        with self.subTest(owner="retired owner"):
            staff_file = self.root / "private-staff.json"
            _ = staff_file.write_text('{"schema": 2, "rows": []}\n')
            before = self.events_for("rsync")
            with mock.patch.dict(self.environment, {"STAFF_FILE": str(staff_file)}), \
                    mock.patch.object(copies, "source_owner", return_value="00000000-0000-4000-8000-000000000001"):
                refused = self.command(direct_placement=True, separate_stderr=True)
            self.assertEqual(self.events_for("rsync"), before, refused.stderr)
            self.assertEqual(refused.returncode, 75, refused.stdout)
            self.assertIn("copy owner is absent from staff", refused.stdout)
            self.assertFalse(self.claim_file.exists())

        for change in ("session changes", "worktree moves", "owner retires after reuse", "owner retires after creation"):
            with self.subTest(change=change), mock.patch.dict(self.environment), ExitStack() as fixture_scope:
                from scripts.agents import remote

                self.fixture.update(run_status_reported=True, run_lines=[])
                self.sync_fixture()
                path.unlink(missing_ok=True)
                fixture = self.root / change
                fixture.mkdir()
                staff_file = fixture / "staff.json"
                mirror_path = fixture / "mirror"
                contents = mirror_path / "contents.txt"
                reused = change == "owner retires after reuse"
                fresh = change == "owner retires after creation"
                if reused:
                    mirror_path.mkdir()
                    _ = contents.write_text("existing mirror contents")
                _ = fixture_scope.enter_context(isolated_staff_file(staff_file, self.environment))
                parent = fixture_member("showrunner", name="offload-owner-parent")
                staff_before_owner = staff_file.read_bytes()
                owner = fixture_member("unit", name="offload-owner", parent=parent.id,
                                       runtime_id=fixture_runtime_id(f"offload-owner:{change}"),
                                       worktree=staff.PresentWorktree("natedev", self.repository))
                copy_tree = offload.copy_tree_with_key
                replacement = staff.native_id(fixture_runtime_id("offload-new-session"))

                def transfer(controller: offload.ProcessController, config: eligibility.OffloadConfig,
                             request: offload.OffloadRequest, repository: eligibility.KnownRepository
                             ) -> offload.CopiedTree | offload.TreeCopyFailed:
                    if fresh:
                        self.assertFalse(mirror_path.exists())
                    if change == "session changes":
                        with staff.slot_operation(owner.id, owner.name, join=False):
                            _ = staff.update_current_session(owner.current_session, replacement)
                    result = copy_tree(controller, config, request, repository)
                    self.assertIsInstance(result, offload.CopiedTree)
                    mirror_path.mkdir(exist_ok=True)
                    if fresh:
                        _ = contents.write_text("new mirror contents")
                    copies.mark_mirror(mirror_path, owner.id, repository.name, request.holder_session)
                    if change == "worktree moves":
                        _ = staff.set_worktree(owner.id, staff.PresentWorktree("mac", self.repository),
                                               expected=owner.worktree)
                    if reused or fresh:
                        _ = staff_file.write_bytes(staff_before_owner)
                    return result

                with (mock.patch.object(remote, "local_machine", return_value="natedev"),
                      mock.patch.object(copies, "source_owner", return_value=owner.id),
                      mock.patch.object(offload, "copy_tree_with_key", side_effect=transfer),
                      mock.patch.object(copies, "remove_remote_mirror") as remove_peer):
                    result = self.command(direct_placement=True)
                with mock.patch.dict(os.environ, self.environment):
                    if reused or fresh:
                        self.assertEqual(result.returncode, 75, result.stdout)
                        self.assertIn("copy owner is absent from staff", result.stdout)
                        self.assertEqual(contents.read_text(), "new mirror contents" if fresh else "existing mirror contents")
                        self.assertEqual(copies.owned_remote_mirrors(owner.id), [])
                        remove_peer.assert_not_called()
                    else:
                        self.assertEqual(result.returncode, 0, result.stdout)
                        if change == "session changes":
                            self.assertEqual(staff.authority_snapshot().by_id(owner.id),
                                             replace(owner, current_session=replacement))
                        else:
                            self.assertEqual(copies.owned_remote_mirrors(owner.id), [])
                self.assertFalse(self.claim_file.exists())


if __name__ == "__main__":
    _ = unittest.main()
