"""Mac-only verify routing through the existing offload fixture."""

from __future__ import annotations
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from typing import cast, final
from unittest import mock
from scripts.build_queue import admission_client, admission_protocol as wire, admission_service as service, placement
from scripts.build_queue.admission_test_support import caller_admission, caller_provider_controls
from scripts.buildlog.mac_outcome import OffloadDeclined, offload_record
from scripts.direct.verify_mac_offload_test_support import CARGO_STUB, VERIFY, install_fixed_cargo
from scripts.direct.verify_machine_pin_test_support import (ENV_NEEDS_MAC_PIN, FIXTURE_PIN_READER, FIXTURE_PRODUCER,
                                                            PARSER_FUNCTIONS, PIN_ENVIRONMENT, machine_pin)
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.build_folders_test_support import tool_folders
from scripts.direct.verify_mac_only_test_support import VerifyMacOnlyFixture


_CARGO_REFERENCE = compile(CARGO_STUB, "cargo-reference", "exec")


@final
class VerifyMacOnlyTests(VerifyMacOnlyFixture):
    def parser_results(self, cases: list[tuple[str, ...]]) -> list[subprocess.CompletedProcess[str]]:
        repository = self.root / "parser-repository"
        git = shutil.which("git")
        assert git is not None
        output = self.root / "parser-results"
        output.mkdir(exist_ok=True)
        commands = ["set -u", shell_functions(VERIFY, *PARSER_FUNCTIONS) + FIXTURE_PIN_READER]
        for index, case in enumerate(cases):
            arguments, pin = machine_pin(case)
            commands.append(
                f"( CMD={shlex.quote(arguments[0])}; VERIFY_CALL_ENVIRONMENT=(); "
                + f"{PIN_ENVIRONMENT}={shlex.quote(pin[PIN_ENVIRONMENT])}; "
                + f"parse_routing_arguments {shlex.join(arguments[1:])} ) "
                + f">{shlex.quote(str(output / f'{index}.out'))} "
                + f"2>{shlex.quote(str(output / f'{index}.err'))}; "
                + f"printf '%s' \"$?\" >{shlex.quote(str(output / f'{index}.status'))}"
            )
        environment = {**self.environment, "PATH": str(Path(git).parent) + os.pathsep + self.environment["PATH"]}
        _ = subprocess.run(["bash", "-c", "\n".join(commands)], cwd=repository, env=environment,
                           check=True, timeout=TEST_HANG_GUARD_SECS)
        return [
            subprocess.CompletedProcess(
                arguments, int((output / f"{index}.status").read_text()),
                (output / f"{index}.out").read_text(), (output / f"{index}.err").read_text(),
            )
            for index, arguments in enumerate(cases)
        ]

    def isolate_automatic_environment(self) -> dict[str, str]:
        selected_names = {
            "NO_COLOR", "CLICOLOR", "CLICOLOR_FORCE", "FORCE_COLOR", "CI", "TZ", "LANG",
            "LC_ALL", "LC_COLLATE", "LC_CTYPE", "LC_MESSAGES", "LC_MONETARY", "LC_NUMERIC",
            "LC_TIME", "LC_ADDRESS", "LC_IDENTIFICATION", "LC_MEASUREMENT", "LC_NAME",
            "LC_PAPER", "LC_TELEPHONE",
            "RUST_LOG", "RUST_BACKTRACE", "RUST_LIB_BACKTRACE",
        }
        self.environment = {
            name: value for name, value in self.environment.items()
            if name not in selected_names
            and not name.startswith(("HANA_", "WGPU_", "BEVY_", "INSTA_", "TRACE_"))
        }
        return {
            "TERM": "xterm-256color", "COLORTERM": "truecolor", "TERM_PROGRAM": "verify",
            "COLUMNS": "80", "LINES": "24",
        }

    def _cargo_reference(self, arguments: tuple[str, ...], environment: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
        argv = ["cargo-reference", *arguments]
        stdout, stderr = io.StringIO(), io.StringIO()
        admission = caller_admission(self, self.root, self.environment)
        with (admission.loop_turn(), mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.object(sys, "argv", argv), redirect_stdout(stdout), redirect_stderr(stderr)):
            try:
                exec(_CARGO_REFERENCE, {"__name__": "__main__"})
            except SystemExit as exit_status:
                status = cast(int, exit_status.code)
            except OSError as error:
                print(error, file=sys.stderr)
                status = 1
            else:
                status = 0
        return subprocess.CompletedProcess(argv, status, stdout.getvalue().encode(), stderr.getvalue().encode())

    def test_fixed_cargo_replies_match_python_events(self) -> None:
        reference = self.bin_directory / "cargo-reference"
        cargo = self.bin_directory / "cargo"
        install_fixed_cargo(cargo)
        token = Path(self.environment["TEST_TOKEN_RECORD"])
        token.parent.mkdir(parents=True, exist_ok=True)
        self.environment["BUILDLOG_HOLD_PID"] = "owned"
        for token_held in (False, True):
            if token_held:
                _ = token.write_text("owned\n")
            else:
                token.unlink(missing_ok=True)
            for arguments in (
                ("check", "with space", 'double"quote', "back\\slash", ""),
                ("check", "with space", 'double"quote', "back\\slash", "é", ""),
                ("metadata", "--format-version", "1"),
                ("mend", "--version"), ("+nightly", "fmt", "--version"),
                ("clippy", "--version"), ("nextest", "--version"),
            ):
                with self.subTest(arguments=arguments, token_held=token_held):
                    events: list[bytes] = []
                    replies: list[subprocess.CompletedProcess[bytes]] = []
                    for executable in (reference, cargo):
                        self.cargo_events_path.unlink(missing_ok=True)
                        reply = self._cargo_reference(arguments, self.environment) if executable == reference else subprocess.run(
                            [str(executable), *arguments], env=self.environment,
                            capture_output=True, timeout=TEST_HANG_GUARD_SECS,
                        )
                        replies.append(reply)
                        events.append(self.cargo_events_path.read_bytes() if self.cargo_events_path.exists() else b"")
                    self.assertEqual(events[1], events[0])
                    self.assertEqual(replies[1].returncode, replies[0].returncode)
                    self.assertEqual(replies[1].stdout, replies[0].stdout)
                    self.assertEqual(replies[1].stderr, replies[0].stderr)
                    if arguments[0] == "metadata":
                        self.assertEqual(replies[1].stdout, (self.environment["TEST_METADATA"] + "\n").encode())
                    elif arguments in (("mend", "--version"), ("+nightly", "fmt", "--version"), ("clippy", "--version")):
                        self.assertEqual(events[1], b"")
                    if events[1]:
                        self.assertEqual(cast(dict[str, object], json.loads(events[1]))["token_held"], token_held)

        for executable in (reference, cargo):
            with self.subTest(executable=executable.name, event_output="/dev/full"):
                arguments = ("metadata", "--format-version", "1")
                environment = {**self.environment, "TEST_CARGO_EVENTS": "/dev/full"}
                result = self._cargo_reference(arguments, environment) if executable == reference else subprocess.run(
                    [str(executable), *arguments], env=environment,
                    capture_output=True, timeout=TEST_HANG_GUARD_SECS,
                )
                self.assertNotEqual(result.returncode, 0)

    def test_readonly_exports_reach_runner_without_shell_assignment(self) -> None:
        automatic_environment = self.isolate_automatic_environment()
        # Both names are read-only in bash; one run forwards both, and one control run forwards neither.
        values = {"SHELLOPTS": "braceexpand:errexit:hashall:interactive-comments:nounset:pipefail",
                  "UID": str(os.getuid())}
        passed = {**values, "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"}
        self.clear_observations()
        result = self.verify("test", "sample", "--mac", "why", "--env", "SHELLOPTS", "--env", "UID", extra=passed)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        observed = cast(dict[str, str], json.loads((self.runner_state / "forwarded-environment.json").read_text()))
        self.assertEqual(observed, {**automatic_environment, **values})
        self.assertEqual(len(self.runner_events()), 1)
        self.assertEqual(self.local_runs(), [])
        self.clear_observations()
        control = self.verify("test", "sample", "--mac", "why", "--no-cache", extra=passed)
        self.assertEqual(control.returncode, 0, control.stdout + control.stderr)
        self.assertEqual(len(self.runner_events()), 1)
        self.assertEqual(json.loads((self.runner_state / "forwarded-environment.json").read_text()), automatic_environment)

    def test_int_during_long_busy_poll_stops_every_child(self) -> None:
        if signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
            self.skipTest("The caller ignores SIGINT.")
        real_sleep = shutil.which("sleep")
        assert real_sleep is not None
        self.route_waits_through_sleep('#!/bin/sh\n'
            + 'printf "sleeping\\n" > "$TEST_RUNNER_STATE/routing-sleep"\n'
            + f'exec {shlex.quote(real_sleep)} "$1"\n')
        process = self.start_verify("test", "sample", "--mac", "why", extra={
            "TEST_RUNNER_MAC": "declined", "TEST_RUNNER_REASON": "busy",
            "BUILD_TARGETS_POLL_S": "3600"})
        self.addCleanup(self.stop_verify, process)
        self.wait_for_path(self.runner_state / "routing-sleep", (process,))
        process.send_signal(signal.SIGINT)
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 130, output + errors)
        self.assertEqual(self.last_call()["outcome"], "interrupted")
        self.assertEqual(self.last_call()["status"], 130)
        self.assertEqual(self.local_runs(), [])
        self.assert_nothing_outlives(guardian=process.session_id)

    def test_busy_then_blocked_refuses_instead_of_polling(self) -> None:
        admission = caller_admission(self, self.root, self.environment)
        controls = caller_provider_controls(self, admission)
        previous = admission.server.handle_request
        busy_published = False

        def publish_busy(request: wire.Request,
                         connection: service.Connection | service.NoConnection = service.NO_CONNECTION) -> list[wire.Reply]:
            nonlocal busy_published
            if (isinstance(request, wire.ExecutionReport) and not busy_published
                    and request.outcome == placement.PrelaunchRefused("busy")):
                controls.set_host("mac", placement.TemporaryExclusion("busy"))
                busy_published = True
            return previous(request, connection)

        _ = self.enterContext(mock.patch.object(admission.server, "handle_request", side_effect=publish_busy))
        process = self.start_verify("test", "sample", "--mac", "why", extra={
            "TEST_RUNNER_BUSY_UNTIL": str(self.runner_state / "never-free"),
            "TEST_PROVIDER_ALLOW_RUNNER_REFUSALS": "1"})
        self.addCleanup(self.stop_verify, process)

        def busy_wait_delivered() -> bool:
            if not busy_published:
                return False
            for path in (queued for hold in tool_folders(self.root / "tmp", "verify", pid=process.pid)
                         for queued in hold.glob("placement-*.json.queued")):
                try:
                    queued = wire.parse_record(path.read_text(), admission_client.QueuedPlacementEpisode)
                except (OSError, ValueError):
                    continue
                if queued.episode == self.runner_episode():
                    return True
            return False

        self.wait_until(busy_wait_delivered, "the client queue wait after the busy refusal", (process,))
        _ = (self.runner_state / "busy-reason").write_text("blocked\n")
        controls.set_host("mac", placement.AllowedHost())
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 2, output + errors)
        self.assertIn("verify.sh: test on the Mac refused: the Mac is blocked (/build:status names the holder and when it lifts); nothing ran on natedev.\n", errors)
        self.assertEqual(len(self.runner_events()), 2)
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.last_call()["mac_reason"], "blocked")

    def test_forwarded_environment_uses_callers_values_despite_shell_bindings(self) -> None:
        automatic_environment = self.isolate_automatic_environment()
        names = ("name", "PKG", "MAC_REASON", "ARGS")
        # Each name is a verify.sh shell binding; one run forwards all of them with a value of its own.
        values = {name: f"original '{name}'\nwith trailing newline\n" for name in names}
        self.clear_observations()
        result = self.verify("test", "sample", "--mac", "why", *(word for name in names for word in ("--env", name)),
                             extra={**values, "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        observed = cast(dict[str, str], json.loads((self.runner_state / "forwarded-environment.json").read_text()))
        self.assertEqual(observed, {**automatic_environment, **values})
        self.clear_observations()
        previous_calls = self.call_records()
        results = self.parser_results([("test", "sample", "--mac", "why", "--env", name) for name in names])
        for name, refused in zip(names, results, strict=True):
            with self.subTest(unset=name):
                self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
                self.assertEqual(refused.stderr, f"verify.sh: --env {name}: not set here; set it on the call (NAME=value verify.sh …).\n")
                self.assertEqual(self.runner_events(), [])
                self.assertEqual(self.cargo_events(), [])
                self.assertEqual(self.call_records(), previous_calls)

    def test_busy_then_pass_never_runs_on_natedev(self) -> None:
        self.route_waits_through_sleep()
        free = self.runner_state / "mac-free"
        process = self.start_verify("test", "sample", "--mac", "needs macOS", extra={
            "TEST_RUNNER_BUSY_UNTIL": str(free), "TEST_RUNNER_MAC": "passed",
            "TEST_RUNNER_STATUS": "0", "TEST_FREE_NOW_FREE": "1",
            "TEST_PAUSE_ROUTING_SLEEP": "1",
        })
        self.addCleanup(self.stop_verify, process)
        self.wait_for_path(self.runner_state / "routing-sleep", (process,))
        _ = free.write_text("free\n")
        _ = (self.runner_state / "continue-sleep").write_text("continue\n")
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertEqual(self.local_runs(), [])
        self.assertGreaterEqual(sum(key.destination.provider == "mac" for key in self.provider_observations), 2)
        self.assertEqual(len(self.runner_events()), 1)
        self.assertIn(f"Mac only (producer {FIXTURE_PRODUCER}: needs macOS)", errors)
        self.assertEqual(self.last_call()["mac"], "passed_full")
        self.assertEqual(self.routing_record()["target"], "mac")
        self.assertGreater(self.routing_record()["hold_wait_s"], 0)

    def test_pinned_mac_busy_decline_waits_in_its_episode_and_then_runs(self) -> None:
        # The queue sees a free Mac, but another run takes the claim first. The pinned run waits.
        free = self.runner_state / "mac-free"
        process = self.start_verify("test", "sample", "--target", "mac", extra={
            "TEST_RUNNER_BUSY_UNTIL": str(free), "TEST_RUNNER_MAC": "passed",
            "TEST_RUNNER_STATUS": "0", "TEST_FREE_NOW_FREE": "1",
            "TEST_PROVIDER_ALLOW_RUNNER_REFUSALS": "1",
        })
        self.addCleanup(self.stop_verify, process)
        self.wait_for_path(self.runner_state / "placement-refusal.json", (process,))
        busy = cast(dict[str, object], json.loads((self.runner_state / "placement-refusal.json").read_text()))
        self.assertEqual(busy["reason"], "busy")
        _ = free.write_text("free\n")
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertNotIn("target mac refused", errors)
        self.assertEqual(self.local_runs(), [])
        events = self.runner_events()
        self.assertGreaterEqual(len(events), 2)
        # The assignment file name holds the episode, so the run kept its queue place.
        files = {event["args"][event["args"].index("--assignment-file") + 1] for event in events}
        self.assertEqual(len(files), 1, files)
        self.assertEqual(self.last_call()["mac"], "passed_full")
        self.assertEqual(self.routing_record()["target"], "mac")

    def test_policy_refusals_start_nothing(self) -> None:
        result, = self.parser_results([("test", "sample", "--env", "SHOTS")])
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stderr, f"verify.sh: {ENV_NEEDS_MAC_PIN}\n")
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(self.cargo_events(), [])
        self.assertEqual(self.call_records(), [])
        cases = (
            (("test", "sample", "--fetch", "target/shots"), ENV_NEEDS_MAC_PIN),
            (("test", "sample", "--mac", "why", "--env"), '--env : not a variable name.'),
            (("test", "sample", "--mac", "why", "--env", "1SHOTS"), '--env 1SHOTS: not a variable name.'),
            (("test", "sample", "--mac", "why", "--env", "UNSET_SHOTS"), '--env UNSET_SHOTS: not set here; set it on the call (NAME=value verify.sh …).'),
            (("test", "sample", "--mac", "why", "--fetch"), '--fetch needs a folder relative to the repository root, such as target/shots.'),
            (("test", "sample", "--mac", "why", "--fetch", ""), '--fetch needs a folder relative to the repository root, such as target/shots.'),
            (("test", "sample", "--mac", "why", "--fetch", "target/a", "--fetch", "target/b"), '--fetch is given twice; name one folder.'),
            (("test", "sample", "--mac", "why", "--fetch", "src/shots"), '--fetch src/shots: git does not ignore it; name a folder the tests write, such as one under target/.'),
        )
        results = self.parser_results([case[0] for case in cases])
        for (arguments, message), result in zip(cases, results, strict=True):
            with self.subTest(arguments=arguments):
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(result.stderr, "verify.sh: " + message + "\n")
                self.assertEqual(self.runner_events(), [])
                self.assertEqual(self.cargo_events(), [])
                self.assertEqual(self.call_records(), [])

    def test_fetch_asks_git_about_the_link_above_the_folder(self) -> None:
        repository = self.root / "parser-repository"
        ignore = repository / ".gitignore"
        self.addCleanup(ignore.write_text, ignore.read_text())
        output = self.root / "build-output"
        output.mkdir()
        for name in ("target", "linked"):
            link = repository / name
            link.symlink_to(output, target_is_directory=True)
            self.addCleanup(link.unlink)
        folders = ("target", "target/shots", "linked/shots", "src/shots")
        # A line with an end slash matches a folder only, so Git does not ignore the link.
        for line, accepted in (("/target\n", ("target", "target/shots")), ("target/\n", ())):
            _ = ignore.write_text(line)
            results = self.parser_results([("test", "sample", "--mac", "why", "--fetch", folder) for folder in folders])
            for folder, result in zip(folders, results, strict=True):
                with self.subTest(line=line, folder=folder):
                    refusal = (f"verify.sh: --fetch {folder}: git does not ignore it; "
                               + "name a folder the tests write, such as one under target/.\n")
                    self.assertEqual((result.returncode, result.stderr),
                                     (0, "") if folder in accepted else (2, refusal))

    def test_forwarding_rejects_reserved_names_and_nonplain_folders(self) -> None:
        names = (
            "PATH", "HOME", "MACOSX_DEPLOYMENT_TARGET", "RUSTFLAGS", "RUSTDOCFLAGS",
            "BUILDLOG_X", "LINT_X", "CARGO_X", "RUSTC", "RUSTC_WRAPPER", "NEXTEST_X",
            "DYLD_X", "MAC_TEST_X", "VERIFY_X",
        )
        folders = (
            "/tmp/shots", "-shots", ".", "..", "target/../shots", "target/./shots",
            "target//shots", "target/shots//", "target/shots x", "target/$shots",
        )
        results = self.parser_results(
            [("test", "sample", "--mac", "why", "--env", name) for name in names]
            + [("test", "sample", "--mac", "why", "--fetch", folder) for folder in folders]
        )
        for name, result in zip(names, results[:len(names)], strict=True):
            with self.subTest(name=name):
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(result.stderr, f"verify.sh: --env {name}: the runner sets it, or it changes what Cargo builds; it is not forwarded.\n")
        for folder, result in zip(folders, results[len(names):], strict=True):
            with self.subTest(folder=folder):
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(result.stderr, f"verify.sh: --fetch {folder.removesuffix('/')}: not a plain relative folder.\n")
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(self.cargo_events(), [])
        self.assertEqual(self.call_records(), [])

    def test_term_during_busy_wait_stops_every_child(self) -> None:
        self.route_waits_through_sleep()
        admission = caller_admission(self, self.root, self.environment)
        controls = caller_provider_controls(self, admission)
        filter_reply = admission.server.reply_filter

        def give_outage_refusal(reply: wire.Reply) -> wire.Reply:
            # The queue can close an offer with the same reason when it records an outage.
            if (isinstance(reply, wire.PlacementWait) and isinstance(reply.wait, wire.PlacementResourceWait)
                    and reply.wait.reason == placement.MAC_OUTAGE_WAIT):
                reason = reply.wait.reason
                return wire.DispatchStatus(placement.UnknownAssignment(reply.episode, ""),
                    placement.ClosedAssignment(reason), placement.NoLaunchPermission(reason), reason,
                    placement.RetryAt(0))
            return filter_reply(reply)

        with mock.patch.object(admission.server, "reply_filter", new=give_outage_refusal):
            for refusal, expected in (("busy", "busy"), ("retry deadline has not passed", "busy"),
                                      (placement.MAC_OUTAGE_WAIT, "unreachable")):
                with self.subTest(refusal=refusal):
                    self.clear_observations()
                    sleeping = self.runner_state / "routing-sleep"
                    sleeping.unlink(missing_ok=True)
                    if refusal != "busy":
                        controls.set_host("mac", placement.TemporaryExclusion(refusal))
                    process = self.start_verify("test", "sample", "--mac", "why", extra={
                        "TEST_RUNNER_MAC": "declined", "TEST_RUNNER_REASON": "busy",
                        "TEST_PAUSE_ROUTING_SLEEP": "1"})
                    self.addCleanup(self.stop_verify, process)
                    self.wait_for_path(sleeping, (process,))
                    process.send_signal(signal.SIGTERM)
                    output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(process.returncode, 143, output + errors)
                    call = self.last_call()
                    self.assertEqual(call["outcome"], "interrupted")
                    self.assertEqual(call["status"], 143)
                    self.assertEqual(self.local_runs(), [])
                    self.assert_nothing_outlives(guardian=process.session_id)
                    if refusal != "busy":
                        self.assertEqual(self.runner_events(), [])
                        self.assertEqual(call["mac_reason"], expected)
                        parsed = offload_record(call["mac"], call["mac_reason"], call["local_reason"],
                                               call["mac_s"], call["outcome"])
                        self.assertIsInstance(parsed, OffloadDeclined)


if __name__ == "__main__":
    _ = unittest.main()
