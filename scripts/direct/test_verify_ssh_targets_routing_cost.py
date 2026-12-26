"""Check SSH routing with private verification processes."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import cast
import json

from scripts.direct import verify_ssh_targets_test_support as support
from scripts.direct.verify_routing_test_support import VerifySshRoutingFixture
from scripts.lib.helper_tree_test_support import copy_helpers


class VerifySshRoutingTests(VerifySshRoutingFixture):
    def gpu_cost_helper(self) -> Path:
        """Write a Hana GPU fixture whose build_targets.py runs no box and books a fixture cost."""
        self.configure_hana_gpu()
        self.add_hana_binary()
        _ = self.hold_memory()
        _ = copy_helpers(self.home, "scripts/for_you", "scripts/style")
        self.write_executable(self.bin_directory / "aws", "raise AssertionError('The fixture must not call AWS')\n")
        self.write_executable(self.bin_directory / "vulkaninfo", "print('deviceType = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU')\n")
        self.write_executable(self.bin_directory / "guest-cargo", '''
import json
import os

names = ("TERM_PROGRAM", "HANA_FIXTURE_SELECTION")
print("fixture guest environment: " + json.dumps({name: os.environ.get(name) for name in names}))
''')
        git_stub = self.bin_directory / "git"
        self.write_executable(git_stub, git_stub.read_text().replace("    wanted='HEAD^{tree}'",
            """    if [[ "$*" == 'rev-parse HEAD' ]]; then printf '%s\\n' "$TEST_ROOT_COMMIT"; exit 0; fi
    wanted=--show-toplevel
    if has "$@"; then
        wanted='HEAD^{tree}'
        if has "$@"; then printf '%s\\nfixed-tree\\n' "$PACKAGE_ROOT"; exit 0; fi
    fi
    wanted='HEAD^{tree}'"""))
        helper = self.root / "gpu-targets.py"
        self.write_executable(helper, r'''
from dataclasses import replace
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import mock

source = Path(os.environ["TEST_SOURCE_REPO"])
with open(source / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
''' + support.BUILD_TARGETS_STATUS + r'''

now = 1768480200

def main():
    if sys.argv[1] == "hana-gpu-cost":
        with mock.patch("time.time", return_value=now):
            return build_targets_status()
    if sys.argv[1] != "run-hana-gpu":
        return build_targets_status()

    from scripts.aws_target import ledger
    from scripts.build_queue import admission_client, admission_protocol as wire, execution_identity, placement
    from scripts.aws_target.config import gpu_trial_root
    from scripts.build_targets import target_config
    from scripts.copies import copies

    assignment_file = Path(sys.argv[sys.argv.index("--assignment-file") + 1])
    saved = wire.parse_reply(assignment_file.read_text())
    assert isinstance(saved, wire.Assignment)
    assignment = saved.assignment
    trial = execution_identity.assigned_claim_id(assignment.episode, assignment.attempt)
    book = ledger.CostLedger(target_config.ssh_target_state_directory("aws"))
    case = os.environ["TEST_GPU_COST_CASE"]
    states = {"estimate": ledger.GateRunning("i-fixture"), "no box": ledger.GateAbsent(now - 1800)}
    state = states.get(case, ledger.GateTerminated(now - 900, "i-fixture"))
    booking = ledger.GateReservation("fixture-attempt", now - 1800, now + 3600,
        Decimal("2.40"), Decimal("0.07"), state=state, instance_type="g6.2xlarge",
        rate=ledger.BoxRate(Decimal("1.20"), ledger.SAVED_SPOT_PRICE), region="eu-west-3",
        booked_allowance=ledger.GateAllowance(Decimal("0.05"), "fixture"), mode="gpu-size-trial",
        trial=ledger.GateTrialBudget(trial, Decimal("4")), root_gib=80)
    bookings = [booking]
    if case in ("reserved only", "reserved and launched"):
        reserved = replace(booking, attempt="fixture-reservation", state=ledger.GateLaunchPending(),
                           instance_type="g4dn.2xlarge", region="us-east-1")
        bookings = [reserved] if case == "reserved only" else [reserved, booking]
        boxes = gpu_trial_root() / trial / "boxes"
        for row in bookings:
            box = boxes / row.instance_type
            box.mkdir(parents=True)
            (box / "request.json").write_text(json.dumps({"attempt": row.attempt}))
            if isinstance(row.state, ledger.GateTerminated):
                (box / "launch.json").write_text(json.dumps({"region": row.region, "zone": row.region + "a"}))
    with book.transaction() as evidence:
        evidence.gate_reservations[:] = bookings
    if case == "unreadable":
        book.path.write_text("{")
    result = Path(sys.argv[sys.argv.index("--result-file") + 1])
    status = {"estimate": 100, "unreadable": 100, "compiler signal": 101}.get(case, 0)
    arguments = sys.argv[sys.argv.index("--") + 1:]
    print("fixture GPU step result: " + " ".join(arguments[:3]), flush=True)
    if case in ("final", "test environment") and arguments[:3] == ["cargo", "nextest", "run"]:
        from scripts.aws_target import gpu_size_trial

        def run_guest(repo, commit, request, *, launch):
            tools = Path(os.environ["PACKAGE_ROOT"]) / "bin"
            with TemporaryDirectory(dir=os.environ["TEST_RUNNER_STATE"]) as directory:
                guest_environment = {"PATH": os.environ["PATH"], "GPU_TRIAL_CARGO": str(tools / "guest-cargo")}
                manifest = {"commit": commit, "tree": "fixture-tree", "hana_nextest": request.fields()}
                guest = gpu_size_trial.run_hana_nextest(Path(directory), repo, manifest,
                    {"attempt": launch.trial, "progress_seconds": 1}, guest_environment, steps={})
            return gpu_size_trial.HanaGpuNextestResult(launch.trial, commit, "fixture-tree",
                guest["exit_code"], guest["stdout"], guest["stderr"])

        def authorize(request):
            return wire.FirstAuthorization(request.assignment, request.claim)

        def settle(report):
            return wire.DispatchStatus(report.assignment, placement.ClosedAssignment("completed"),
                                       placement.PermissionConsumed(0))

        with (mock.patch.object(gpu_size_trial, "run_nextest", new=run_guest),
              mock.patch.object(copies, "capture_source", return_value="fixture-commit"),
              mock.patch.object(admission_client, "consume_permission", new=authorize),
              mock.patch.object(admission_client, "report_execution", new=settle)):
            return build_targets_status()
    if case in ("no box", "reserved only"):
        result.write_text("outcome=declined\nreason=The fixture found no Spot capacity\n")
        status = 125
    else:
        result.write_text(f"outcome={'failed' if status else 'passed'}\nseconds=1\n")
    if case == "compiler signal":
        print("process didn't exit successfully: `rustc` (signal: 9, SIGKILL: kill)", file=sys.stderr, flush=True)
    return status

if __name__ == "__main__":
    raise SystemExit(main())
''')
        return helper

    def test_a_routed_hana_check_prints_its_cost_line(self) -> None:
        """List 132: a run with no pin that the queue sends to hana-gpu prints the cost line too."""
        helper = self.gpu_cost_helper()
        result = self.verify("check", "sample", "--no-cache",
            extra={"BUILD_TARGETS_SCRIPT": str(helper), "TEST_GPU_COST_CASE": "reserved and launched"})
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        lines = [line for line in output.splitlines() if line.startswith("verify.sh: hana-gpu cost: ")
                 or line.startswith("fixture GPU step result: ")]
        self.assertEqual(lines[:1], ["fixture GPU step result: cargo check --workspace"], output)
        self.assertEqual(len(lines), 2, output)
        self.assertRegex(lines[1], r"^verify\.sh: hana-gpu cost: 0\.350* USD, g6\.2xlarge in eu-west-3, 15(?:\.0+)? min")

    def test_pinned_gpu_prints_the_cost_from_its_ledger(self) -> None:
        helper = self.gpu_cost_helper()
        test = ("test", "sample", "--test", "shader_variants")
        cases = (
            ("final", ("final",), 0, Decimal("0.35"), 15,
             ("cargo check --workspace", "cargo nextest run")),
            ("test environment", ("test",), 0, Decimal("0.35"), 15, ("cargo nextest run",)),
            ("build", ("build", "sample"), 0, Decimal("0.35"), 15, ("cargo build --workspace",)),
            ("estimate", test, 100, Decimal("0.67"), 30, ("cargo nextest run",)),
            ("no box", test, 2, Decimal(0), 0, ("cargo nextest run",)),
            ("reserved only", test, 2, Decimal(0), 0, ("cargo nextest run",)),
            ("reserved and launched", test, 0, Decimal("0.35"), 15, ("cargo nextest run",)),
            ("compiler signal", ("lint",), 101, Decimal("0.35"), 15, ("cargo clippy --workspace",)),
            ("unreadable", test, 100, Decimal(0), 0, ("cargo nextest run",)),
        )
        prefix = "verify.sh: hana-gpu cost: "
        result_prefix = "fixture GPU step result: "
        for case, arguments, status, usd, minutes, commands in cases:
            with self.subTest(case=case):
                if case == "compiler signal":
                    self.clear_observations()
                    _ = Path(self.environment["LINT_CONFIG_READER"]).write_text(
                        'lint_config_enabled() { [[ "$1" == clippy ]]; }\n'
                        + 'lint_config_skip_notice() { :; }\n'
                        + '_lint_config_raw() { echo 1; }\n')
                result = self.verify(*arguments, "--target", "hana-gpu", "--no-cache",
                    extra={"BUILD_TARGETS_SCRIPT": str(helper), "TEST_GPU_COST_CASE": case,
                           "TERM_PROGRAM": "caller", "HANA_FIXTURE_SELECTION": "selected value = fixture"})
                output = result.stdout + result.stderr
                if case == "compiler signal":
                    self.assertIn("signal: 9, SIGKILL", output)
                    repairs = [event["args"] for event in self.cargo_events() if "--fix" in event["args"]]
                    self.assertEqual(repairs, [], output)
                self.assertEqual(result.returncode, status, output)
                self.assertNotIn("waiting for memory", output)
                self.assertFalse(any(event["args"][:1] in (["check"], ["build"]) for event in self.cargo_events()))
                self.assertEqual(self.local_runs(), [])
                if case in ("final", "test environment"):
                    env_prefix = "fixture guest environment: "
                    guest_environment = [cast(object, json.loads(line.removeprefix(env_prefix)))
                                         for line in output.splitlines() if line.startswith(env_prefix)]
                    self.assertEqual(guest_environment,
                                     [{"TERM_PROGRAM": "verify", "HANA_FIXTURE_SELECTION": "selected value = fixture"}],
                                     output)
                lines = [line for line in output.splitlines() if line.startswith((prefix, result_prefix))]
                self.assertEqual(len(lines), 2 * len(commands), output)
                for command, response, line in zip(commands, lines[::2], lines[1::2], strict=True):
                    self.assertEqual(response, result_prefix + command)
                    if case in ("no box", "reserved only"):
                        self.assertEqual(line, prefix + "0 USD, no box launched")
                    elif case == "unreadable":
                        self.assertRegex(line, r"^verify\.sh: hana-gpu cost: unknown \(.+\)$")
                    else:
                        self.assertTrue(line.startswith(prefix), output)
                        amount, detail = line.removeprefix(prefix).split(" USD, ")
                        self.assertEqual(Decimal(amount), usd)
                        basis = "estimate" if case == "estimate" else "final"
                        self.assertRegex(detail, rf"^g6\.2xlarge in eu-west-3, {minutes}(?:\.0+)? min box time \({basis}\)$")
