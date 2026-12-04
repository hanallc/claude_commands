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
import time
import unittest
from pathlib import Path
from typing import cast, final, override
from unittest import mock

from scripts.build_queue import admission_client, admission_protocol as wire, admission_service as service, placement
from scripts.build_queue.admission_test_support import caller_admission, caller_provider_controls
from scripts.buildlog.mac_outcome import OffloadDeclined, offload_record
from scripts.direct import verify_mac_offload_test_support
from scripts.direct.verify_mac_offload_test_support import (
    CARGO_STUB, VERIFY, VerifyMacOffloadFixture, install_fixed_cargo,
)
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_supervisor import ManagedProcess
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.build_folders_test_support import tool_folders
from scripts.lint.memory_test_support import write_config_fixture


_CARGO_REFERENCE = compile(CARGO_STUB, "cargo-reference", "exec")


@final
class VerifyMacOnlyTests(VerifyMacOffloadFixture):
    @override
    def build_fixture(self) -> None:
        super().build_fixture()
        # The class owns the bytecode cache. Each test restores source at the same path.
        self.environment["PYTHONPYCACHEPREFIX"] = str(self.root.parent / "bytecode")
        _ = self.environment.pop("PYTHONDONTWRITEBYTECODE", None)
        _ = (self.root / "direct.conf").write_text(
            "# whole: 1..\nverify_token_hold_seconds=3600\n"
            + "# whole: 1..\nverify_token_renew_seconds=60\n"
            + "# whole: 1..\ntoken_guard_attempts=200\n"
            + "# whole: 1..\ntoken_guard_delay_ms=50\n"
            + "verify_result_env_names=NO_COLOR CLICOLOR CLICOLOR_FORCE FORCE_COLOR CI TZ LANG "
            + "LC_ALL LC_COLLATE LC_CTYPE LC_MESSAGES LC_MONETARY LC_NUMERIC LC_TIME LC_ADDRESS "
            + "LC_IDENTIFICATION LC_MEASUREMENT LC_NAME LC_PAPER LC_TELEPHONE\n"
            + "verify_result_env_prefixes=HANA_ WGPU_ BEVY_ INSTA_ TRACE_\n"
            + "verify_test_fixed_env=TERM=xterm-256color COLORTERM=truecolor TERM_PROGRAM=verify COLUMNS=80 LINES=24\n",
            encoding="utf-8",
        )
        mac_settings = (
            "offload=on\nhost=mac\n"
            + "# range: 5e-324..\nconnect_timeout_s=6\n"
            + "# range: 5e-324..\nleftover_timeout_s=10\n"
            + "# range: 5e-324..\nprobe_timeout_s=15\n"
            + "# range: 5e-324..\nunreachable_backoff_s=300\n"
            + "# range: 5e-324..\nfree_floor_gib=100\n"
            + "# range: 5e-324..\nmirror_busy_backoff_s=120\n"
            + "# whole: 1..\nabandoned_session_minutes=60\n"
            + f"mac_budget_gib=24\nlinux_only.{self.root.name}=\n"
        )
        for path in (self.root / "mac_test.conf", Path(self.environment["MAC_TEST_CONFIG"])):
            _ = write_config_fixture(path, mac_settings, template="mac_test")
        _ = write_config_fixture(self.root / "build_folders.conf",
                                 "# range: 0.001..60\nlocks.probe_wait_seconds=0.25\n"
                                 + "# range: 0.001..1\nlocks.probe_retry_seconds=0.005\n")
        _ = write_config_fixture(self.root / "build_admission.conf",
                                 "running_pass_seconds=1\nrequest_max_bytes=1048576\n")

        repository = self.root / "parser-repository"
        git = shutil.which("git")
        assert git is not None
        _ = subprocess.run([git, "init", "-q", str(repository)], env=self.environment,
                           check=True, timeout=TEST_HANG_GUARD_SECS)
        _ = (repository / ".gitignore").write_text("target/\n")

    @override
    def setUp(self) -> None:
        super().setUp()
        self.environment.update({
            "ROSTER_RUN_ROOT": str(self.root / "roster-runs"),
            "UNIT_RUN_ROOT": str(self.root / "unit-runs"),
            "SCRATCH_ROOT": str(self.root / "scratch"),
        })

    def parser_results(self, cases: list[tuple[str, ...]]) -> list[subprocess.CompletedProcess[str]]:
        repository = self.root / "parser-repository"
        git = shutil.which("git")
        assert git is not None
        output = self.root / "parser-results"
        output.mkdir(exist_ok=True)
        commands = ["set -u", shell_functions(VERIFY, "verify_option_takes_value", "parse_routing_arguments")]
        for index, arguments in enumerate(cases):
            commands.append(
                f"( CMD={shlex.quote(arguments[0])}; VERIFY_CALL_ENVIRONMENT=(); "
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

    def mac_result(self, *, extra: dict[str, str], fetch: str = "") -> subprocess.CompletedProcess[str]:
        """Run the same result rows through queue placement."""
        words = ["test", "sample", "--mac", "why", "--no-cache"]
        if fetch:
            words.extend(("--fetch", fetch))
        return self.verify(*words, extra=extra)

    def routing_result(self) -> subprocess.CompletedProcess[str]:
        """Check caller routing through the real placement command."""
        return self.verify("test", "sample", "--mac", "needs macOS", "--no-cache")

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
        self.assertIn("verify.sh: test --mac refused: the Mac is blocked (/build:status names the holder and when it lifts); nothing ran on natedev.\n", errors)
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
        self.assertIn("Mac only (needs macOS)", errors)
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
        self.assertEqual(result.stderr, 'verify.sh: --env and --fetch need --mac "<why>".\n')
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(self.cargo_events(), [])
        self.assertEqual(self.call_records(), [])
        cases = (
            (("final", "--saved", "--mac"), '--mac needs a reason: --mac "<why this command must run on macOS>".'),
            (("lint", "--mac", "  "), '--mac needs a reason: --mac "<why this command must run on macOS>".'),
            (("example", "--name", "sample", "--mac", "--filter"), '--mac needs a reason: --mac "<why this command must run on macOS>".'),
            (("test", "sample", "--test", "case", "--mac", "why", "--local", "requires Linux"), '--mac and --local cannot be used together.'),
            (("test", "sample", "--fetch", "target/shots"), '--env and --fetch need --mac "<why>".'),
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

    def refusal_texts(self, reasons: list[str]) -> dict[str, str]:
        """Read the mac_only_refuse text of each reason in one shell process."""
        output = self.root / "refusal-texts"
        output.mkdir(exist_ok=True)
        script = shell_functions(VERIFY, "mac_only_refuse") + "note_event() { :; }\nCMD=test PKG=sample\n" + "".join(
            f"( mac_only_refuse {shlex.quote(reason)} ) 2>{shlex.quote(str(output / reason))}\n" for reason in reasons)
        _ = subprocess.run(["bash", "-c", script], cwd=self.root, env=self.environment, check=False,
                           timeout=TEST_HANG_GUARD_SECS)
        return {reason: (output / reason).read_text() for reason in reasons}

    def test_runner_refusals_stay_on_the_mac_and_unreachable_retries(self) -> None:
        reasons = {
            "blocked": "the Mac is blocked (/build:status names the holder and when it lifts)",
            "unreachable": "the Mac cannot be reached (/build:status --probe)",
            "backoff": "the Mac was unreachable a short time ago (retry backoff)",
            "disk": "the Mac is below its free-space floor", "off": "Mac offload is off",
            "repo": "this repository has no Mac setting", "linux_only": "the step covers a package that is Linux only on the Mac",
            "state": "the Mac claim state cannot be read", "copy": "the tree copy to the Mac failed",
            "no_tests": "no test matched on the Mac", "lost": "the link to the Mac dropped during the run",
            "runner": "the Mac runner gave no usable result",
        }
        texts = self.refusal_texts(list(reasons))
        for reason, text in reasons.items():
            with self.subTest(reason=reason):
                self.assertEqual(texts[reason], f"verify.sh: test --mac refused: {text}; nothing ran on natedev.\n")
        for reason in ("off", "blocked", "lost", "runner"):
            text = reasons[reason]
            with self.subTest(reason=reason, run="full"):
                self.clear_observations()
                mode = "lost" if reason == "lost" else "none" if reason == "runner" else "declined"
                result = self.mac_result(extra={
                    "TEST_RUNNER_MAC": mode, "TEST_RUNNER_REASON": reason, "TEST_RUNNER_STATUS": "75"})
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f"verify.sh: test --mac refused: {text}; nothing ran on natedev.\n", result.stderr)
                self.assertEqual(len(self.runner_events()), 1)
                self.assertEqual(self.local_runs(), [])
                self.assertEqual(self.routing_record()["target"], "")
                self.assertEqual(self.last_call()["outcome"], "failed")
                self.assertEqual(self.last_call()["status"], 2)
                self.assertEqual(self.last_call()["local_reason"], "")

        with self.subTest(reason="unreachable", run="full"):
            self.clear_observations()
            self.route_waits_through_sleep()
            admission = caller_admission(self, self.root, self.environment)
            admission.configure(remote_decline_wait_seconds=10)
            controls = caller_provider_controls(self, admission)
            self.set_mac_answer("declined", "unreachable", 75)
            process = self.start_verify("test", "sample", "--mac", "why", "--no-cache", extra={
                "TEST_PROVIDER_ALLOW_RUNNER_REFUSALS": "1",
                "TEST_ROUTE_SLEEP_AFTER_RUNNER": "1", "TEST_PAUSE_ROUTING_SLEEP": "1",
            })
            self.wait_for_path(self.runner_state / "routing-sleep", (process,))
            self.assertEqual(len(self.runner_events()), 1)
            refusal = cast(dict[str, object], json.loads((self.runner_state / "placement-refusal.json").read_text()))
            self.assertEqual(refusal, {"reason": "unreachable", "attempt": 1, "target": "mac"})

            self.set_mac_answer("passed", "", 0)
            controls.advance(10)
            (self.runner_state / "continue-sleep").touch()
            result = self.finish_verify(process)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("verify.sh: test --mac refused:", result.stderr)
            events = self.runner_events()
            self.assertEqual(len(events), 2)
            files = {event["args"][event["args"].index("--assignment-file") + 1] for event in events}
            self.assertEqual(len(files), 1, files)
            self.assertEqual(self.local_runs(), [])
            self.assertEqual(self.routing_record()["target"], "mac")
            self.assertEqual(self.last_call()["outcome"], "ran")
            self.assertEqual(self.last_call()["status"], 0)
            self.assertEqual(self.last_call()["local_reason"], "")

    def start_verify_while_mac_is_offline(self, *arguments: str) -> tuple[ManagedProcess[str], Path]:
        ssh = self.bin_directory / "ssh"
        reachable = self.runner_state / "mac-reachable"
        _, _, script = ssh.read_text().partition("\n")
        self.write_executable(ssh, r"""#!/bin/sh
if [ ! -f "$TEST_RUNNER_STATE/mac-reachable" ]; then
    printf '%s\n' "$*" >> "$TEST_RUNNER_STATE/failed-ssh-probes"
    exit 255
fi
""" + script)
        steps = Path(self.environment["VERIFY_STEPS_DIR"])
        steps.mkdir(exist_ok=True)
        process = self.start_verify(*arguments, extra={"TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"})

        def waiting_for_mac() -> bool:
            return any(path.read_text() == "waiting_mac\n" for path in steps.glob("*.state"))

        self.wait_until(waiting_for_mac, "Verify to wait for the Mac", (process,), directory=steps)
        return process, reachable

    def test_eligibility_waits_for_the_mac_before_starting_the_runner(self) -> None:
        process, reachable = self.start_verify_while_mac_is_offline("test", "sample", "--mac", "needs macOS", "--no-cache")
        self.assertEqual(self.runner_events(), [])
        reachable.touch()
        result = self.finish_verify(process)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("the Mac cannot be reached (/build:status --probe)", result.stderr)
        self.assertEqual(len(self.runner_events()), 1)
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.last_call()["mac"], "passed_full")
        self.assertEqual(self.last_call()["mac_reason"], "")
        self.assertEqual(self.last_call()["mac_s"], 3.25)
        self.assertEqual(self.routing_record()["target"], "mac")

    def write_backoff(self) -> Path:
        """Mark the Mac as unreachable a short time ago, as a failed probe does."""
        state = Path(self.environment["MAC_TEST_STATE_DIR"])
        state.mkdir(parents=True, exist_ok=True)
        _ = (state / "failed_probe").write_text("failed\n")
        backoff = state / "unreachable_until"
        _ = backoff.write_text(f"{time.time() + 300:.6f}\n")
        return backoff

    def test_backoff_takes_one_fresh_probe_and_a_reached_mac_runs_the_step(self) -> None:
        backoff = self.write_backoff()
        result = self.verify("test", "sample", "--mac", "needs macOS", extra={
            "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("mac_test: the Mac is reachable again", result.stderr)
        self.assertFalse(backoff.exists())
        self.assertEqual(len(self.runner_events()), 1)
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.routing_record()["target"], "mac")

    def test_backoff_waits_after_a_failed_probe_until_the_mac_answers(self) -> None:
        backoff = self.write_backoff()
        process, reachable = self.start_verify_while_mac_is_offline("test", "sample", "--mac", "needs macOS", "--no-cache")
        self.assertTrue(backoff.exists())
        failed_probes = (self.runner_state / "failed-ssh-probes").read_text().splitlines()
        self.assertIn(["mac", "true"], [probe.split()[-2:] for probe in failed_probes])
        self.assertEqual(self.runner_events(), [])
        reachable.touch()
        write_text_atomic(backoff, "0\n")
        result = self.finish_verify(process)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("the Mac cannot be reached (/build:status --probe)", result.stderr)
        self.assertEqual(len(self.runner_events()), 1)
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.last_call()["mac_reason"], "")

    def test_mac_failure_keeps_runner_status(self) -> None:
        result = self.mac_result(extra={
            "TEST_RUNNER_MAC": "failed", "TEST_RUNNER_STATUS": "42"})
        self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.last_call()["mac"], "failed")
        self.assertEqual(self.last_call()["status"], 42)
        self.assertEqual(self.routing_record()["target"], "mac")

    def test_only_mac_pass_answers_a_mac_only_call(self) -> None:
        local = self.verify("test", "sample", "--local", "needs Linux")
        self.assertEqual(local.returncode, 0, local.stdout + local.stderr)
        self.clear_observations()
        remote = self.verify("test", "sample", "--mac", "needs macOS", extra={
            "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"})
        self.assertEqual(remote.returncode, 0, remote.stdout + remote.stderr)
        self.assertEqual(len(self.runner_events()), 1)
        self.assertEqual(self.local_runs(), [])
        self.clear_observations()
        reused = self.verify("test", "sample", "--mac", "another reason")
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        self.assertIn("PASS (recorded)", reused.stdout)
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(self.local_runs(), [])

    def test_current_eligibility_waits_before_reusing_a_cached_mac_pass(self) -> None:
        passed = self.verify("test", "sample", "--mac", "why", extra={
            "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"})
        self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
        self.clear_observations()
        process, reachable = self.start_verify_while_mac_is_offline("test", "sample", "--mac", "why")
        self.assertEqual(self.runner_events(), [])
        reachable.touch()
        reused = self.finish_verify(process)
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        self.assertNotIn("the Mac cannot be reached", reused.stderr)
        self.assertIn("PASS (recorded)", reused.stdout)
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.last_call()["outcome"], "reused")

    def test_mac_pass_published_during_placement_takes_no_run_slot(self) -> None:
        passed = self.verify("test", "sample", "--mac", "why", extra={
            "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"})
        self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
        cached, = self.saved_results()
        contents = cached.read_bytes()
        cached.unlink()
        self.clear_observations()
        fixture = caller_admission(self, self.root, self.environment)
        handle = fixture.server.handle_request
        requests: list[wire.VerifyRunSlotRequest] = []

        def publish(request: wire.Request, connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                    ) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest) and not cached.exists():
                _ = cached.write_bytes(contents)
            if isinstance(request, wire.VerifyRunSlotRequest):
                requests.append(request)
            return handle(request, connection)

        with mock.patch.object(fixture.server, "handle_request", side_effect=publish):
            reused = self.verify("test", "sample", "--mac", "why")
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        self.assertIn("PASS (recorded)", reused.stdout)
        self.assertFalse(requests)
        self.assertEqual(self.runner_events(), [])

    def test_local_first_target_is_skipped_for_mac_only(self) -> None:
        config = self.root / "build_targets.conf"
        _ = config.write_text(config.read_text().replace("targets=mac,natedev", "targets=natedev,mac"))
        self.environment.update({"TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"})
        result = self.routing_result()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self.runner_events()), 1)
        self.assertEqual(self.local_runs(), [])

    def test_forwarding_and_fetch_strip_flags_and_bypass_cache(self) -> None:
        passed = {"TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0", "TEST_RUNNER_FETCH": "fetched", "SHOTS": "", "OTHER_SHOTS": "a secret\nvalue"}
        first = self.verify("test", "sample", extra=passed)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        cache = {path: path.read_bytes() for path in self.saved_results()}
        for arguments, forwarded in (
            (("--env", "SHOTS", "sample", "--mac", "why", "--env", "OTHER_SHOTS", "--env", "SHOTS"), ["--env", "SHOTS", "--env", "OTHER_SHOTS", "--env", "SHOTS"]),
            (("sample", "--fetch", "target/shots/", "--mac", "why"), ["--fetch", "target/shots"]),
        ):
            with self.subTest(arguments=arguments):
                self.clear_observations()
                result = self.verify("test", *arguments, extra=passed)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                event = self.runner_events()[0]
                index = event["args"].index(forwarded[0])
                self.assertEqual(event["args"][index:index + len(forwarded)], forwarded)
                self.assertNotIn("a secret\nvalue", event["args"])
                self.assertNotIn("--mac", event["args"])
                self.assertEqual(self.last_call()["command"], "test sample")
                self.assertEqual({path: path.read_bytes() for path in self.saved_results()}, cache)
                self.assertEqual(self.local_runs(), [])

    def test_missing_fetch_result_fails_pass_but_not_mac_failure(self) -> None:
        # verify.sh prints a fetch word as the runner wrote it, so one written word and an absent word cover it.
        for word in ("missing", "absent"):
            with self.subTest(word=word):
                self.clear_observations()
                result = self.mac_result(fetch="target/shots", extra={
                    "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0",
                    **({"TEST_RUNNER_FETCH": word} if word != "absent" else {})})
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                expected = "failed" if word == "absent" else word
                self.assertIn(f"--fetch target/shots brought nothing back ({expected}).", result.stderr)
                self.assertEqual(self.last_call()["mac"], "passed_full")
                self.assertEqual(self.last_call()["outcome"], "failed")
                self.assertEqual(self.last_call()["status"], 2)
                self.assertEqual(self.local_runs(), [])
                self.assertEqual(self.saved_results(), [])
        result = self.mac_result(fetch="target/shots", extra={
            "TEST_RUNNER_MAC": "failed", "TEST_RUNNER_STATUS": "42", "TEST_RUNNER_FETCH": "missing"})
        self.assertEqual(result.returncode, 42, result.stdout + result.stderr)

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

    def test_missing_runner_refuses_instead_of_running_locally(self) -> None:
        self.runner.unlink()
        result = self.mac_result(extra={})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("the Mac runner gave no usable result", result.stderr)
        self.assertEqual(self.runner_events(), [])
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.last_call()["mac_reason"], "runner")

    def test_fixture_reports_and_reaps_a_marked_process_that_outlives_the_test(self) -> None:
        ready = self.runner_state / "leaked-child-ready"
        child = subprocess.Popen(
            [sys.executable, "-c",
             "import signal, sys; from pathlib import Path; Path(sys.argv[1]).touch(); signal.pause()",
             str(ready)],
            env=self.environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.wait_for_path(ready, (child,))
            # Expire the leak wait while the real marked child remains alive.
            with mock.patch.object(verify_mac_offload_test_support, "TEST_HANG_GUARD_SECS", 0):
                with self.assertRaisesRegex(AssertionError, "processes outlived the test"):
                    self.assert_nothing_outlives()
            output, errors = child.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(child.returncode, -signal.SIGKILL, output + errors)
        finally:
            if child.poll() is None:
                child.kill()
            _ = child.communicate(timeout=TEST_HANG_GUARD_SECS)


if __name__ == "__main__":
    _ = unittest.main()
