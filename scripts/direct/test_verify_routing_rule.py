"""Check the routing rule and the commands that remote runners receive."""

from __future__ import annotations

import json
import os
import shlex
from itertools import pairwise
from pathlib import Path
import subprocess
import tempfile
import unittest
from typing import cast, override
from unittest import mock

from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.build_queue import admission_client, admission_protocol as wire, admission_service as service, named_machines, placement
from scripts.build_queue.admission_test_support import caller_admission, caller_provider_controls
from scripts.build_targets import build_targets, targets
from scripts.mac_test import eligibility, offload
from scripts.direct.verify_ssh_targets_test_support import VerifySshTargetsFixture
from scripts.direct.verify_step_routes_test_support import VerifyStepRoutesFixture
from scripts.direct.verify_mac_offload_test_support import (
    CARGO_STUB, RUNNER_STUB, VERIFY, VerifyMacOffloadFixture,
)
from scripts.direct.test_verify_result_environment import FIXED_ENVIRONMENT
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

from scripts.direct.step_selection import Pinned, ROUTED


class RoutingRuleTests(unittest.TestCase):
    def test_retired_routing_flags_name_the_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for retired, replacement in (("--mac", "--macos"), ("--local", "--this-host")):
                with self.subTest(retired=retired):
                    result = subprocess.run(
                        ["bash", str(VERIFY), "test", "sample", retired, "fixture"],
                        cwd=directory, env=verify_test_environment(), capture_output=True, text=True,
                        check=False, timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(result.stderr, f"verify.sh: use {replacement} in place of {retired}.\n")

    def test_placement_names_step_facts_without_a_target(self) -> None:
        script = shell_functions(VERIFY, "verify_option_takes_value", "read_gpu_test_options",
                                 "parse_routing_arguments", "placement_once") + r'''
set -eu
CMD=$1
read_gpu_test_options "$@"
shift
parse_routing_arguments "$@"
DOC_REPO_TOP=$PWD PKG=sample
PLACEMENT_EPISODE=fixture PLACEMENT_SINCE=1 PLACEMENT_SOURCE_KEY=tree PLACEMENT_SESSION=fixture
PLACEMENT_ASSIGNMENT_FILE=assignment PLACEMENT_GRANT_FILE=grant BUILDLOG_PEAK=''
BUILDLOG_MEM_ADMIT_SCRIPT=admission_client.py BUILDLOG_FIRST_STEP_REQUEST=request
PLACEMENT_COMMAND=(cargo nextest run)
verify_helper() { printf '%s\n' "$@"; }
placement_once
'''
        cases = (
            (("test", "--macos", "uses AppKit"), ("macos",)),
            (("test", "--this-host", "needs a local file"), ("this-host",)),
            (("test", "--gpu-tests", "only"), ("gpu",)),
            (("test", "--macos", "uses AppKit", "--gpu-tests", "only"), ("gpu", "macos")),
            (("final", "--gpu-tests", "only"), ("gpu",)),
            (("final",), ()),
        )
        with tempfile.TemporaryDirectory() as directory:
            for words, facts in cases:
                with self.subTest(words=words):
                    result = subprocess.run(["bash", "-c", script, "verify-placement", *words],
                        env=verify_test_environment(), cwd=directory, capture_output=True, text=True,
                        check=False, timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    arguments = result.stdout.splitlines()
                    self.assertEqual(arguments[:2], ["admission_client.py", "place-step"])
                    self.assertEqual(tuple(value for flag, value in pairwise(arguments) if flag == "--needs"),
                                     facts)
                    self.assertNotIn("--target", arguments)
                    self.assertNotIn("--local-only", arguments)
                    self.assertNotIn("--mac-only", arguments)
                    self.assertNotIn("--gpu-test-targets", arguments)

    def test_routing_flag_errors_describe_commands_and_configured_targets(self) -> None:
        parser = shell_functions(Path(__file__).with_name("verify.sh"),
                                 "verify_option_takes_value", "parse_routing_arguments")
        cases = (
            ("--target", "--target needs one configured target, including natedev."),
            ("--macos", '--macos needs a reason. Explain why the command needs macOS.'),
            ("--this-host", '--this-host needs a reason. Explain why the command needs this host.'),
        )
        with tempfile.TemporaryDirectory() as directory:
            for flag, message in cases:
                with self.subTest(flag=flag):
                    result = subprocess.run(["bash", "-c", parser + '\nCMD=build\nparse_routing_arguments "$@"',
                        "verify-parser", flag],
                        env=verify_test_environment(), cwd=directory, capture_output=True, text=True,
                        check=False, timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(message, result.stderr)

    def test_outside_daily_limit_needs_a_value_and_the_hana_gpu_target(self) -> None:
        parser = shell_functions(Path(__file__).with_name("verify.sh"),
                                 "verify_option_takes_value", "parse_routing_arguments")
        script = parser + '\nCMD=test\nparse_routing_arguments "$@"\nprintf "%s|" "${GPU_RUN_FLAGS[@]}" "${ARGS[@]}"'
        cases = (
            (("--outside-daily-limit",), 2, "--outside-daily-limit needs a value."),
            (("--outside-daily-limit", "nate allows it", "--target", "mac"), 2,
             "--outside-daily-limit needs --target hana-gpu."),
            (("pkg", "--target", "hana-gpu", "--outside-daily-limit", "nate allows it"), 0,
             "--outside-daily-limit|nate allows it|pkg|"),
        )
        with tempfile.TemporaryDirectory() as directory:
            for words, status, text in cases:
                with self.subTest(words=words):
                    result = subprocess.run(["bash", "-c", script, "verify-parser", *words],
                        env=verify_test_environment(), cwd=directory, capture_output=True, text=True,
                        check=False, timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertIn(text, result.stderr if status else result.stdout)

    def test_attached_is_a_build_flag_that_leaves_the_command_words(self) -> None:
        parser = shell_functions(Path(__file__).with_name("verify.sh"),
                                 "verify_option_takes_value", "parse_routing_arguments") + r'''
VERIFY_CALL_ENVIRONMENT=()
CMD=$1
shift
parse_routing_arguments "$@"
printf '%s\n' "${ARGS[@]}"
'''
        with tempfile.TemporaryDirectory() as directory:
            def parse(*words: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(["bash", "--noprofile", "--norc", "-c", parser, "verify-parser", *words],
                                      env=verify_test_environment(),
                                      cwd=directory, capture_output=True, text=True, check=False,
                                      timeout=TEST_HANG_GUARD_SECS)
            build = parse("build", "sample", "--release", "--attached")
            self.assertEqual(build.returncode, 0, build.stderr)
            self.assertEqual(build.stdout.splitlines(), ["sample", "--release"])
            lint = parse("lint", "sample", "--attached")
            self.assertEqual(lint.returncode, 2)
            self.assertIn("--attached is a build flag", lint.stderr)

    def test_each_command_uses_the_same_rule_and_accepts_each_pin(self) -> None:
        commands: tuple[build_targets.StepKind, ...] = ("check", "test", "doc", "lint", "example", "build", "final")
        for command in commands:
            for pin in ("", "--target", "--macos", "--this-host"):
                with self.subTest(command=command, pin=pin):
                    routing = targets.LocalRequired("local files") if pin == "--this-host" else targets.ANY_ELIGIBLE_TARGET
                    selection = Pinned("mac" if pin == "--macos" else "linux") if pin in ("--macos", "--target") else ROUTED
                    answer = build_targets.step_routing_rule(command, routing, selection)
                    local = pin == "--this-host" or command == "final" and not pin
                    self.assertIsInstance(answer, build_targets.NatedevOnly if local else build_targets.AnyTarget)
                    writing = build_targets.step_routing_rule(command, routing, selection, writes_tree=True)
                    self.assertIsInstance(writing, build_targets.NatedevOnly)

        parser = shell_functions(Path(__file__).with_name("verify.sh"),
                                 "verify_option_takes_value", "parse_routing_arguments") + r'''
VERIFY_CALL_ENVIRONMENT=()
for CMD in check test doc lint example build final; do
    for flag in --target --macos --this-host; do
        value=linux
        [[ "$flag" != --macos ]] || value='macOS API'
        [[ "$flag" != --this-host ]] || value='local files'
        parse_routing_arguments sample "$flag" "$value"
        printf '%s %s %s %s %s\n' "$CMD" "$flag" "$PINNED_TARGET" "$NEEDS_MACOS" "$NEEDS_THIS_HOST"
    done
done
'''
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(["bash", "--noprofile", "--norc", "-c", parser],
                                   env=verify_test_environment(), cwd=directory,
                                    capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            f"{command} {flag} {target} {mac} {local}"
            for command in commands
            for flag, target, mac, local in (("--target", "linux", 0, 0), ("--macos", "", 1, 0), ("--this-host", "", 0, 1))
        ])


class RemoteCommandTests(VerifySshTargetsFixture):
    def test_named_target_refusal_explains_the_producer_permission(self) -> None:
        self.configure("natedev,mac")
        self.enable_mac()
        self.admission.caller_role = lambda pid: named_machines.NotProducer("a test worker")
        result = self.verify("check", "sample", "--target", "mac")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('admission_client.py allow-machines <member> <machines> "<reason>"', result.stderr)
        self.assertIn("A producer can give the next run permission", result.stderr)
        self.assertEqual(self.ssh_events(), [])
        self.assertEqual(self.local_runs(), [])

    @override
    def setUp(self) -> None:
        super().setUp()
        source = self.runner.read_text().replace('request = offload.request_from_arguments(args)',
            'request = offload.request_from_arguments(args)\n'
            + 'import sys\n'
            + 'with (Path(os.environ["TEST_RUNNER_STATE"]) / "received-arguments").open("a") as output:\n'
            + '    output.write(json.dumps(sys.argv[1:]) + "\\n")')
        _ = self.runner.write_text(source)
        _ = self.runner.write_text(self.runner.read_text().replace(
            '    remote_output, remote_status = wire, status',
            '    if request.verb == "build":\n        wire = "build_target_directory=target\\n" + wire\n'
            + '    remote_output, remote_status = wire, status'))

    def received_arguments(self) -> list[list[str]]:
        return [cast(list[str], json.loads(line))
                for line in (self.runner_state / "received-arguments").read_text().splitlines()]

    def test_check_uses_the_first_eligible_mac_target(self) -> None:
        self.configure("mac,natedev")
        self.enable_mac()
        result = self.verify("check", "sample", "--no-cache")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([event["target"] for event in self.ssh_events()], ["mac"])
        self.assertIn("run", self.ssh_events()[0]["actions"])
        words, = self.received_arguments()
        self.assertEqual(words[words.index("--verb") + 1], "check")
        self.assertEqual(words[words.index("--kind") + 1], "check")
        self.assertEqual([event for event in self.cargo_events() if event["args"][:1] == ["check"]], [])

    def test_pinned_final_sends_both_steps_to_the_target_without_a_saved_pass(self) -> None:
        self.configure("mac,natedev")
        self.enable_mac()
        git = self.bin_directory / "git"
        _ = git.write_text(git.read_text().replace("wanted=ls-files", "wanted=HEAD\n"
            + "if has \"$@\"; then printf 'fixture-commit\\n'; exit 0; fi\nwanted=ls-files"))
        result = self.verify("final", "sample", "--target", "mac")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        arguments = self.received_arguments()
        self.assertEqual(len(arguments), 2)
        self.assertEqual([words[words.index("--kind") + 1] for words in arguments], ["check", "test"])
        self.assertEqual(arguments[0][arguments[0].index("--verb") + 1], "check")
        self.assertNotIn("--verb", arguments[1])
        self.assertEqual([event for event in self.cargo_events()
                          if event["args"][:1] == ["check"] or event["args"][:2] == ["nextest", "run"]], [])
        self.assertEqual([event["args"] for event in self.cargo_events()
                          if event["args"][:1] == ["nextest"]], [["nextest", "--version"]])
        state = Path(self.environment.get("VERIFY_STATE_DIR", str(Path(self.environment["HOME"]) / ".local/state/verify")))
        self.assertEqual(list((state / "final_pass").glob("*.json")), [])
        with (self.root / "build_targets.conf").open("a") as settings:
            _ = settings.write("gpu_test_filter=group(=gpu) | group(/^gpu-/)\ngpu_test_targets=mac natedev hana-gpu\n")
        selected = self.verify("final", "sample", "--target", "mac", "--gpu-tests", "only")
        self.assertEqual(selected.returncode, 0, selected.stdout + selected.stderr)
        check, nextest = self.received_arguments()[2:]
        self.assertEqual(check[check.index("--"):], arguments[0][arguments[0].index("--"):])
        self.assertEqual(nextest[nextest.index("-E") + 1], "package(sample) & (group(=gpu) | group(/^gpu-/))")
        self.assertIn("--no-tests=warn", nextest)

    def test_gpu_test_selection_filters_only_gpu_placement_candidates(self) -> None:
        self.configure("linux,mac,natedev")
        self.enable_mac()
        registry = self.root / "build_targets.conf"
        with registry.open("a") as settings:
            _ = settings.write("gpu_test_filter=group(=gpu) | group(/^gpu-/)\ngpu_test_targets=natedev mac hana-gpu\n")
        submitted: dict[str, wire.PlacementRequest] = {}
        previous = self.admission.server.handle_request

        def record_requests(request: wire.Request,
                            connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                            ) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest):
                _ = submitted.setdefault(request.episode, request)
            return previous(request, connection)

        for mode, expected in (("only", ["mac", "natedev"]), ("none", ["linux", "mac", "natedev"])):
            with self.subTest(mode=mode), mock.patch.object(self.admission.server, "handle_request", new=record_requests):
                submitted.clear()
                result = self.verify("test", "sample", "--gpu-tests", mode, "--no-cache")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                request, = submitted.values()
                self.assertEqual([candidate.destination.target for candidate in request.constraints.candidates], expected)
        refused = self.verify("test", "sample", "--gpu-tests", "only", "--target", "linux")
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(refused.stdout, "")
        self.assertEqual(refused.stderr.splitlines(),
            ["verify.sh: --gpu-tests only requires a GPU target. linux is outside gpu_test_targets."])

    def test_final_gpu_tests_use_an_eligible_gpu_after_the_check(self) -> None:
        self.configure("mac,natedev")
        self.enable_mac()
        with (self.root / "build_targets.conf").open("a") as settings:
            _ = settings.write("gpu_test_filter=group(=gpu) | group(/^gpu-/)\ngpu_test_targets=mac\n")

        result = self.verify("final", "sample", "--gpu-tests", "only")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len([event for event in self.cargo_events() if event["args"][:1] == ["check"]]), 1)
        nextest, = self.received_arguments()
        self.assertEqual(nextest[nextest.index("--kind") + 1], "test")
        self.assertEqual(nextest[nextest.index("-E") + 1], "package(sample) & (group(=gpu) | group(/^gpu-/))")

    def test_pinned_build_reports_the_remote_binary(self) -> None:
        self.configure("mac,natedev")
        self.enable_mac()
        metadata = cast(dict[str, object], json.loads(self.environment["TEST_METADATA"]))
        metadata["target_directory"] = str(self.root / "target")
        packages = cast(list[dict[str, object]], metadata["packages"])
        targets = cast(list[dict[str, object]], packages[0]["targets"])
        targets.append({"name": "sample-cli", "kind": ["bin"], "src_path": str(self.root / "src/main.rs")})
        self.environment["TEST_METADATA"] = json.dumps(metadata)
        result = self.verify("build", "sample", "--target", "mac", "--attached")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([event["target"] for event in self.ssh_events()], ["mac"])
        words, = self.received_arguments()
        self.assertEqual(words[words.index("--verb") + 1], "build")
        self.assertEqual(words[words.index("--kind") + 1], "build")
        self.assertIn("binary: mac:target/debug/sample-cli", result.stdout)
        self.assertEqual([event for event in self.cargo_events() if event["args"][:1] == ["build"]], [])

    def test_pinned_build_uses_the_runner_target_directory(self) -> None:
        self.configure("mac,natedev")
        self.enable_mac()
        metadata = cast(dict[str, object], json.loads(self.environment["TEST_METADATA"]))
        metadata["target_directory"] = str(self.root / "local-target")
        packages = cast(list[dict[str, object]], metadata["packages"])
        targets = cast(list[dict[str, object]], packages[0]["targets"])
        targets.append({"name": "sample-cli", "kind": ["bin"], "src_path": str(self.root / "src/main.rs")})
        self.environment["TEST_METADATA"] = json.dumps(metadata)
        _ = self.runner.write_text(self.runner.read_text().replace(
            'build_target_directory=target', 'build_target_directory=/remote/cargo output'))
        result = self.verify("build", "sample", "--target", "mac", extra={"BUILDLOG_RUN": "123:456"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        words, = self.received_arguments()
        self.assertEqual(words[words.index("--target") + 1], "mac")
        self.assertEqual(words[words.index("--run-id") + 1], "123:456")
        self.assertIn("binary: mac:/remote/cargo output/debug/sample-cli", result.stdout)
        self.assertEqual([event for event in self.cargo_events() if event["args"][:1] == ["build"]], [])


def add_peer_target(root: Path) -> None:
    """Register a second Mac target."""
    _ = write_config_fixture(root / "linux.conf", "host=fake-peer\nlinux_only.case=\nlinux_only.hana=\n",
                             template="mac_test")
    targets_file = root / "build_targets.conf"
    _ = targets_file.write_text(targets_file.read_text().replace("targets=mac,natedev", "targets=mac,natedev,peer")
        + f"kind.peer=ssh\nplatform.peer=macos\nsettings.peer=linux.conf\nenabled.peer=on\nlanes.peer.{root.name.lower()}=1\n")


class RemoteWaitStateTests(VerifyMacOffloadFixture):
    """The machine watch counts a waiting_ssh step only for the target that the state names."""

    def declined_states(self, mode: str, reason: str) -> list[str]:
        """Read the states for a check on an SSH peer with the given runner result."""
        settings = self.root / "peer.conf"
        registry = self.root / "build_targets.conf"
        _ = registry.write_text(registry.read_text().replace("targets=mac,natedev", "targets=mac,natedev,peer")
            + f"kind.peer=ssh\nplatform.peer=macos\nsettings.peer=peer.conf\nenabled.peer=on\nlanes.peer.{self.root.name.lower()}=1\n")
        states = self.root / "step-states"
        _ = (self.root / ".git/config").write_text("[remote \"origin\"]\nurl=https://example.com/team/hana\n")
        git = self.bin_directory / "git"
        _ = git.write_text(git.read_text().replace("wanted=ls-files",
            "wanted=get-url\nif has \"$@\"; then printf 'https://example.com/team/hana\\n'; exit 0; fi\nwanted=ls-files"))
        assigned = self.runner_state / "hana.assignment"
        admission = caller_admission(self, self.root, self.environment)
        caller_provider_controls(self, admission).set_host("peer", placement.AllowedHost())
        self.write_executable(self.runner, """
import os
from pathlib import Path
import sys

if os.environ["TEST_RUNNER_MAC"] == "declined":
    result = Path(sys.argv[sys.argv.index("--result") + 1])
    reason = os.environ["TEST_RUNNER_REASON"]
    result.write_text(f"outcome=declined\\ntarget=peer\\nreason={reason}\\nseconds=0\\n")
raise SystemExit(75)
""")
        with mock.patch.dict(os.environ, self.environment, clear=True):
            repository = eligibility.repository_identity(self.root)
            assert isinstance(repository, eligibility.KnownRepository), repository
            _ = write_config_fixture(settings, "host=fake-peer\n", template="mac_test")
            args = offload.parser().parse_args(["run", "--repo-root", str(self.root),
                "--package", "sample", "--settings", str(settings), "--target", "peer",
                "--verb", "check", "--kind", "check", "--call-id", f"fixture-{os.getpid()}-hana",
                "--result", str(assigned.with_suffix(".result"))], namespace=offload.CliArguments())
            request = offload.submit_direct_placement(offload.request_from_arguments(args), 1.0,
                                                       eligibility.read_config(settings, target="peer"))
            assert isinstance(request.placement, offload.AssignedOffloadRequest)
            admission_client.write_assignment(assigned, wire.Assignment(request.placement.assignment))
        result = self.call_mac_functions('step_state() { printf "%s\\n" "$*" >> "$TEST_STEP_STATES"; }\n'
            + 'PLACEMENT_ASSIGNMENT_FILE="$TEST_DIRECT_ASSIGNMENT"\n'
            + 'CMD=check MAC_VERB=check\n'
            + 'STEP_ASSIGNED_TARGET=peer STEP_ASSIGNED_PLATFORM=linux\n'
            + 'try_mac_test "$MAC_TEST_CONFIG" || true\n',
            extra={"MAC_TEST_CONFIG": str(settings), "TEST_DIRECT_ASSIGNMENT": str(assigned),
                   "TEST_STEP_STATES": str(states), "TEST_RUNNER_MAC": mode, "TEST_RUNNER_REASON": reason})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return states.read_text().splitlines()

    def test_a_declined_ssh_step_names_its_target_in_each_wait_state(self) -> None:
        self.assertEqual(self.declined_states("declined", "busy"),
                         ["waiting_ssh peer", "on_ssh peer", "waiting_ssh peer"])

    def test_an_unusable_runner_result_names_the_target_in_its_wait_state(self) -> None:
        """A runner that writes no result takes the runner-declined branch."""
        self.assertEqual(self.declined_states("none", ""), ["waiting_ssh peer", "on_ssh peer", "waiting_ssh peer"])


class FinalRemoteEnvironmentTests(VerifyMacOffloadFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        observe = f'''with open({str(VERIFY.parents[2] / "scripts/lib/package_root.py")!r}) as package_root: exec(package_root.read(), {{"__file__": package_root.name}})
from scripts.mac_test import eligibility, offload
parsed = offload.parser().parse_args(namespace=offload.CliArguments())
request = offload.request_from_arguments(parsed)
config = eligibility.read_config(Path(parsed.settings))
folder = offload.HeldOffloadFolder(Path(os.environ["TEST_RUNNER_STATE"]) / "build/hana/mac")
token = offload.offload_fixed_folder.set(folder)
try:
    command = offload.remote_test_command(config, request, eligibility.KnownRepository("hana"))
finally:
    offload.offload_fixed_folder.reset(token)
with Path(os.environ["TEST_RUNNER_STATE"], "remote-commands").open("a") as output:
    output.write(json.dumps({{"verb": request.verb, "environment": dict(request.environment),
                             "command": command, "copy": parsed.copy}}) + "\\n")
'''
        self.write_executable(self.runner, RUNNER_STUB.replace(
            'arguments = sys.argv[1:]', observe + '\narguments = sys.argv[1:]', 1))
        git = self.bin_directory / "git"
        _ = git.write_text(git.read_text().replace("wanted=ls-files", "wanted=HEAD\n"
            + "if has \"$@\"; then printf 'fixture-commit\\n'; exit 0; fi\nwanted=ls-files"))
        self.environment.update({"NO_COLOR": "1", "RUST_LOG": "sample=trace",
                                 **{name: "caller" for name in FIXED_ENVIRONMENT},
                                 "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0"})
        add_peer_target(self.root)

    def assert_remote_environment(self, *, copied: bool) -> None:
        rows = [cast(dict[str, object], json.loads(line))
                for line in (self.runner_state / "remote-commands").read_text().splitlines()]
        self.assertEqual([row["verb"] for row in rows], ["nextest"] if copied else ["check", "nextest"])
        if not copied:
            self.assertEqual(rows[0]["environment"], {})
        self.assertEqual(rows[-1]["copy"], copied)
        environment = cast(dict[str, str], rows[-1]["environment"])
        words = shlex.split(cast(str, rows[-1]["command"]))
        for name, value in {"NO_COLOR": "1", "RUST_LOG": "sample=trace", **FIXED_ENVIRONMENT}.items():
            self.assertEqual(environment[name], value)
            self.assertIn(name + "=" + value, words)
            self.assertNotIn(name + "=caller", words)
            if not copied:
                self.assertNotIn(name + "=" + value, shlex.split(cast(str, rows[0]["command"])))

    def test_pinned_final_forwards_the_test_environment_only_to_remote_nextest(self) -> None:
        for target in ("mac", "peer"):
            with self.subTest(target=target):
                (self.runner_state / "remote-commands").unlink(missing_ok=True)
                result = self.verify("final", "sample", "--target", target)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assert_remote_environment(copied=False)

    def test_unpinned_final_runner_calls_forward_the_environment_only_to_nextest(self) -> None:
        values = {"NO_COLOR": "1", "RUST_LOG": "sample=trace", **FIXED_ENVIRONMENT}
        entries = " ".join(shlex.quote(name + "=" + value) for name, value in values.items())
        for target, platform, settings in (("mac", "macos", self.environment["MAC_TEST_CONFIG"]),
                                           ("peer", "macos", str(self.root / "linux.conf"))):
            with self.subTest(target=target):
                (self.runner_state / "remote-commands").unlink(missing_ok=True)
                # Unpinned final stays local. Call its remote boundary without changing that rule.
                for verb in ("check", "nextest"):
                    assigned = self.assigned_remote(target, verb, "final")
                    result = self.call_mac_functions('CMD=final MAC_FINISH_CALL=0 CACHE_DIR=""\n'
                        + f'VERIFY_TEST_ENVIRONMENT=({entries})\n'
                        + 'PLACEMENT_ASSIGNMENT_FILE="$TEST_DIRECT_ASSIGNMENT"\n'
                        + f'STEP_ASSIGNED_TARGET={shlex.quote(target)} STEP_ASSIGNED_PLATFORM={platform}\n'
                        + f'MAC_VERB={verb}\ntry_mac_test "$MAC_TEST_CONFIG"\n',
                        extra={"MAC_TEST_CONFIG": settings, "TEST_DIRECT_ASSIGNMENT": str(assigned)})
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assert_remote_environment(copied=False)

    def test_final_exports_the_test_environment_to_a_copy_runner(self) -> None:
        # The Cargo consumer starts a real copy runner with the final step's environment.
        copy = f'''    with open({str(VERIFY.parents[2] / "scripts/lib/package_root.py")!r}) as package_root: exec(package_root.read(), {{"__file__": package_root.name}})
    from scripts.mac_test import copy_watch
    request = copy_watch.WatchRequest(
        info=root / "info", result=root / "copy-result",
        runner=Path(os.environ["VERIFY_MAC_RUNNER"]),
        settings=Path(os.environ["MAC_TEST_CONFIG"]),
        repo_root=Path(os.environ["PACKAGE_ROOT"]), package="sample",
        call_id=os.environ["BUILDLOG_CALL_ID"], call_started=0,
        filter_run=False, nextest_words=tuple(arguments[2:]))
    running = copy_watch.start_copy(request, root / "copy-result", Path(os.environ["TEST_COPY_ASSIGNMENT"]))
    raise SystemExit(running.process.wait())
'''
        source = CARGO_STUB.replace('if arguments[:1] == ["metadata"]:',
            'root = Path(os.environ["TEST_RUNNER_STATE"])\n'
            + 'if arguments[:1] == ["check"]:\n'
            + '    (root / "check-environment").write_text(json.dumps(dict(os.environ)))\n'
            + 'if arguments[:1] == ["metadata"]:', 1)
        source = source.replace('if arguments[:2] == ["nextest", "run"]:\n',
                                'if arguments[:2] == ["nextest", "run"]:\n' + copy, 1)
        self.write_executable(self.bin_directory / "cargo", source)
        for flags in ((), ("--target", "natedev")):
            with self.subTest(flags=flags):
                (self.runner_state / "remote-commands").unlink(missing_ok=True)
                assigned = self.assigned_remote("mac", "nextest")
                result = self.verify("final", "sample", *flags,
                    extra={"TEST_COPY_MAC": "passed", "TEST_COPY_STATUS": "0", "TEST_COPY_ASSIGNMENT": str(assigned)})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assert_remote_environment(copied=True)
                checked = cast(dict[str, str], json.loads((self.runner_state / "check-environment").read_text()))
                self.assertEqual({name: checked[name] for name in FIXED_ENVIRONMENT},
                                 {name: "caller" for name in FIXED_ENVIRONMENT})


class PinnedLintTests(VerifyStepRoutesFixture):
    def test_natedev_pin_waits_for_a_hold_and_runs_only_locally(self) -> None:
        self.fixture.environment.update({"TEST_MAC_ALLOWED": "0", "TEST_ASSERT_LOCAL_HELD": "1"})
        result = self.run_verify("test", "sample", "--target", "natedev")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        commands = [cast(dict[str, object], json.loads(line))["command"]
                    for line in self.events.read_text().splitlines()]
        self.assertNotIn("wait-local", commands)
        self.assertEqual(len(self.fixture.local_runs()), 1)
        self.assertEqual(self.mac_rows(), [])

    def test_mac_lint_refusal_does_not_deny_the_local_repair(self) -> None:
        (Path(self.fixture.environment["BUILD_HOLD_DIR"]) / "other").unlink()
        runner = Path(self.fixture.environment["VERIFY_MAC_RUNNER"])
        _ = runner.write_text(runner.read_text().replace(
            'mac=passed\\nseconds=0\\n', 'mac=declined\\nreason=unreachable\\nseconds=0\\n'))
        result = self.run_verify("lint", "sample", "--macos", "macOS API")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertTrue(any("mend" in event["args"] and "--fix" in event["args"]
                            for event in self.fixture.cargo_events()))
        self.assertIn("lint requires macOS.", result.stderr)
        self.assertNotIn("nothing ran on natedev", result.stderr)

    def test_mac_pin_keeps_repairs_on_natedev_and_judges_on_the_mac(self) -> None:
        (Path(self.fixture.environment["BUILD_HOLD_DIR"]) / "other").unlink()
        result = self.run_verify("lint", "sample", "--macos", "macOS API")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        local = [event["args"] for event in self.fixture.cargo_events()]
        self.assertTrue(any("mend" in words and "--fix" in words for words in local), local)
        verbs: list[str] = []
        for row in self.mac_rows():
            words = cast(list[str], row["args"])
            self.assertNotIn("--fix", words)
            verbs.append(words[words.index("--verb") + 1])
        self.assertEqual(verbs, ["clippy"])
        self.assert_removed()


if __name__ == "__main__":
    _ = unittest.main()
