"""Check saved results and test environments through the real verify command."""

from __future__ import annotations

import json
from pathlib import Path
import shlex
from typing import cast, override

from scripts.direct.verify_mac_offload_test_support import (
    CARGO_STUB, RUNNER_STUB, VERIFY, VerifyMacOffloadFixture,
)
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_config_fixture


FIXED_ENVIRONMENT = {
    "TERM": "xterm-256color", "COLORTERM": "truecolor", "TERM_PROGRAM": "verify",
    "COLUMNS": "80", "LINES": "24",
}


class VerifyResultEnvironmentTests(VerifyMacOffloadFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        fixed = " ".join(f"{name}={value}" for name, value in FIXED_ENVIRONMENT.items())
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "direct.conf",
                                 f"verify_test_fixed_env={fixed}\nverify_result_env_names=NO_COLOR CLICOLOR RUST_LOG\n"
                                 + "verify_result_env_prefixes=\n")
        for name in ("NO_COLOR", "CLICOLOR"):
            _ = self.environment.pop(name, None)
        cargo = CARGO_STUB.replace(
            'if arguments[:1] == ["metadata"]:',
            'if arguments[:1] == ["check"]:\n'
            + '    Path(os.environ["TEST_RUNNER_STATE"], "check-environment.json").write_text(json.dumps(dict(os.environ)))\n'
            + 'if arguments[:1] == ["metadata"]:',
        ).replace(
            'if arguments[:2] == ["nextest", "run"]:\n    raise',
            'if arguments[:2] == ["nextest", "run"]:\n'
            + '    Path(os.environ["TEST_RUNNER_STATE"], "test-environment.json").write_text(json.dumps(dict(os.environ)))\n'
            + '    raise',
        )
        self.write_executable(self.bin_directory / "cargo", cargo)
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
Path(os.environ["TEST_RUNNER_STATE"], "remote-command").write_text(command)
'''
        self.write_executable(self.runner, RUNNER_STUB.replace(
            'arguments = sys.argv[1:]', observe + '\narguments = sys.argv[1:]', 1))

    def test_result_values_distinguish_unset_empty_and_changed_values_in_saved_passes(self) -> None:
        arguments = ("test", "sample", "--filter", "result_values", "--this-host", "Linux test")
        values = {"NO_COLOR": "1", "CLICOLOR": "1"}
        first = self.verify(*arguments, extra=values)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(len(self.local_runs()), 1)
        self.clear_observations()
        repeat = self.verify(*arguments, extra=values)
        self.assertEqual(repeat.returncode, 0, repeat.stdout + repeat.stderr)
        self.assertIn("PASS (recorded)", repeat.stdout)
        self.assertEqual(self.local_runs(), [])
        # Each result name reaches the key through the same policy list, so one name checks empty and unset values.
        self.clear_observations()
        values["NO_COLOR"] = ""
        empty = self.verify(*arguments, extra=values)
        self.assertEqual(empty.returncode, 0, empty.stdout + empty.stderr)
        self.assertEqual(len(self.local_runs()), 1)
        self.clear_observations()
        del values["NO_COLOR"]
        absent = self.verify(*arguments, extra=values)
        self.assertEqual(absent.returncode, 0, absent.stdout + absent.stderr)
        self.assertEqual(len(self.local_runs()), 1)

    def test_empty_environment_policy_reaches_cargo_and_passes(self) -> None:
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "direct.conf",
            "verify_result_env_names=\nverify_result_env_prefixes=\nverify_test_fixed_env=\n")
        result = self.verify("test", "sample", "--this-host", "Linux test")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self.local_runs()), 1)

    def test_terminal_values_are_fixed_at_local_cargo_and_do_not_invalidate_a_pass(self) -> None:
        first_values = {name: "caller-one" for name in FIXED_ENVIRONMENT}
        first = self.verify("test", "sample", "--this-host", "Linux test", extra=first_values)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        observed = cast(dict[str, str], json.loads((self.runner_state / "test-environment.json").read_text()))
        self.assertEqual({name: observed[name] for name in FIXED_ENVIRONMENT}, FIXED_ENVIRONMENT)
        self.clear_observations()
        second = self.verify("test", "sample", "--this-host", "Linux test",
                             extra={name: "caller-two" for name in FIXED_ENVIRONMENT})
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("PASS (recorded)", second.stdout)
        self.assertEqual(self.local_runs(), [])

    def test_changed_forwarded_value_reaches_the_mac_and_runs_again(self) -> None:
        for value in ("one", "two"):
            with self.subTest(value=value):
                self.clear_observations()
                result = self.verify("test", "sample", "--macos", "Mac test", "--env", "SNAPSHOT_MODE", extra={
                    "SNAPSHOT_MODE": value, "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0",
                })
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(len(self.runner_events()), 1)
                words = shlex.split((self.runner_state / "remote-command").read_text())
                self.assertIn("SNAPSHOT_MODE=" + value, words)

    def test_mac_routes_carry_result_values_and_fixed_terminal_values(self) -> None:
        # verify.sh sets the forwarded values before it picks a route, and each Mac route starts the runner in
        # try_mac_test. The --macos route has its own value check in test_changed_forwarded_value_reaches_the_mac.
        result = self.verify("test", "sample", "--no-cache", extra={
            "NO_COLOR": "1", "RUST_LOG": "sample=trace",
            **{name: "caller" for name in FIXED_ENVIRONMENT},
            "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0",
        })
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self.runner_events()), 1)
        words = shlex.split((self.runner_state / "remote-command").read_text())
        for name, value in {"NO_COLOR": "1", "RUST_LOG": "sample=trace", **FIXED_ENVIRONMENT}.items():
            self.assertIn(name + "=" + value, words)
            self.assertNotIn(name + "=caller", words)

    def test_ssh_route_carries_result_values_and_fixed_terminal_values(self) -> None:
        settings = self.root / "peer.conf"
        _ = write_config_fixture(settings, "host=fake-peer\nlinux_only.case=\nlinux_only.hana=\n",
                                 template="mac_test")
        _ = write_config_fixture(self.root / "build_targets.conf",
            "targets=peer,natedev\nkind.peer=ssh\nplatform.peer=macos\nsettings.peer=peer.conf\n"
            + "enabled.peer=on\nlanes.peer.case=1\n"
            + "kind.natedev=local\nplatform.natedev=linux\n" + UNREACHABLE_WAIT_FIXTURE)
        result = self.verify("test", "sample", "--target", "peer", extra={
            "NO_COLOR": "1", **{name: "caller" for name in FIXED_ENVIRONMENT},
            "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0",
        })
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        words = shlex.split((self.runner_state / "remote-command").read_text())
        for name, value in {"NO_COLOR": "1", **FIXED_ENVIRONMENT}.items():
            self.assertIn(name + "=" + value, words)
            self.assertNotIn(name + "=caller", words)

    def test_final_sets_terminal_values_only_for_its_test_step(self) -> None:
        result = self.verify("final", "sample", extra={name: "caller" for name in FIXED_ENVIRONMENT})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        checked = cast(dict[str, str], json.loads((self.runner_state / "check-environment.json").read_text()))
        self.assertEqual({name: checked[name] for name in FIXED_ENVIRONMENT},
                         {name: "caller" for name in FIXED_ENVIRONMENT})
        observed = cast(dict[str, str], json.loads((self.runner_state / "test-environment.json").read_text()))
        self.assertEqual({name: observed[name] for name in FIXED_ENVIRONMENT}, FIXED_ENVIRONMENT)
