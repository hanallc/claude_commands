"""Shared fixtures for verify routing tests."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest import mock
import json
import os

from scripts.build_queue import admission_protocol as wire, placement
from scripts.direct import verify_ssh_targets_test_support as support
from scripts.direct.verify_mac_offload_test_support import CargoMetadata
from scripts.direct.verify_ssh_targets_test_support import VerifySshTargetsFixture
from scripts.lib import process_start
from scripts.lib.helper_tree_test_support import copy_helpers
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_config_fixture
from scripts.mac_test import claim_state, mac_test


class VerifySshRoutingFixture(VerifySshTargetsFixture):
    def configure_hana_gpu(self) -> None:
        _ = write_config_fixture(self.root / "build_targets.conf",
            "targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n"
            + "pinned_targets=hana-gpu\nkind.hana-gpu=ssh\nplatform.hana-gpu=linux\n"
            + "settings.hana-gpu=cloud_gate.conf\n" + UNREACHABLE_WAIT_FIXTURE)
        _ = (self.root / "cloud_gate.conf").write_text(
            "execution_transport=hana-gpu\n"
            + "hana_gpu_repository=https://example.com/team/hana\n"
            + "test_machines=g6.2xlarge gpu 8\n"
            + 'machines=c7a.4xlarge cpu 16\n'
            + "# range: 1..60\napi_timeout_s=3\n")
        account = self.target_state("aws")
        account.mkdir(parents=True, exist_ok=True)
        _ = (account / "gate-deployment.json").write_text(
            '{"gpu_instance_types":["g6.2xlarge"],"instance_types":["c7a.4xlarge"]}')

    def add_hana_binary(self) -> None:
        metadata = cast(CargoMetadata, json.loads(self.environment["TEST_METADATA"]))
        metadata["packages"][0]["targets"].append(
            {"name": "sample", "kind": ["bin"], "test": True, "src_path": str(self.root / "src/main.rs")})
        self.environment["TEST_METADATA"] = json.dumps({**metadata, "target_directory": str(self.root / "target")})

    def gpu_lint_fixture(self) -> tuple[Path, Path]:
        self.configure_hana_gpu()
        self.add_hana_binary()
        # The fixture service and Verify use different home directories.
        state = str(self.target_state("hana-gpu").parent)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": state})))
        self.environment["BUILD_TARGETS_STATE_DIR"] = state
        self.admission.configure(**{"waiting_pass_seconds": 1, "running_pass_seconds": 0.25,
                                    "program_first_peak_gib.test-affected": 4})
        _ = copy_helpers(self.home, "scripts/for_you", "scripts/style")
        git_stub = self.bin_directory / "git"
        self.write_executable(git_stub, git_stub.read_text().replace("    wanted='HEAD^{tree}'",
            """    if [[ "$*" == 'rev-parse HEAD' ]]; then printf '%s\\n' "$TEST_ROOT_COMMIT"; exit 0; fi
    wanted=--show-toplevel
    if has "$@"; then
        wanted='HEAD^{tree}'
        if has "$@"; then printf '%s\\nfixed-tree\\n' "$PACKAGE_ROOT"; exit 0; fi
    fi
    wanted='HEAD^{tree}'"""))
        _ = Path(self.environment["LINT_CONFIG_READER"]).write_text(
            "lint_config_enabled() { return 0; }\n_lint_config_raw() { echo 1; }\n")
        proof = self.runner_state / "gpu-lint"
        self.environment["TEST_CARGO_LINT_PROOF"] = "1"
        cargo = self.bin_directory / "cargo-python"
        _ = cargo.write_text(cargo.read_text().replace("arguments = sys.argv[1:]", r'''
arguments = sys.argv[1:]
if arguments[:1] in (["mend"], ["clippy"]) and "--version" not in arguments:
    assert os.environ.get("BUILDLOG_RESERVED_STEP"), "Cargo needs a reservation"
    state = Path(os.environ["TEST_RUNNER_STATE"])
    with (state / "gpu-lint").open("a") as proof:
        print("local", arguments[0], "--fix" in arguments, file=proof)
    if "--fix" in arguments:
        (Path(os.environ["PACKAGE_ROOT"]) / (arguments[0] + "-repair")).touch()
'''))
        helper = self.root / "gpu-lint-targets.py"
        self.write_executable(helper, r'''
import os
from pathlib import Path
import sys
from unittest import mock

source = Path(os.environ["TEST_SOURCE_REPO"])
with open(source / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
''' + support.BUILD_TARGETS_STATUS + r'''

def main():
    if sys.argv[1] != "run-hana-gpu":
        return build_targets_status()

    from scripts.aws_target import gpu_size_trial
    from scripts.copies import copies
    from scripts.production.gate import BuildHoldWait
    state = Path(os.environ["TEST_RUNNER_STATE"])

    def capture(repo):
        return ",".join(tool for tool in ("mend", "clippy") if (repo / (tool + "-repair")).exists())

    def judge(repo, commit, request, *, launch):
        with gpu_size_trial.preparation_place(repo, repo, BuildHoldWait()):
            pass
        launch.before_service()
        with (state / "gpu-lint").open("a") as proof:
            verb = request.step.verb if isinstance(request.step, gpu_size_trial.CargoStep) else "nextest"
            print("box", verb, commit, file=proof)
        code = 101 if verb == "clippy" and commit == "mend" else 0
        return gpu_size_trial.HanaGpuNextestResult(launch.trial, commit, "fixture-tree", code, "", "")

    with mock.patch.object(copies, "capture_source", new=capture), mock.patch.object(gpu_size_trial, "run_nextest", new=judge):
        return build_targets_status()

if __name__ == "__main__":
    raise SystemExit(main())
''')
        from scripts.aws_target.hana_placement_adapter import gpu_command_generation
        from scripts.build_queue.admission_test_support import caller_provider_controls, private_provider_evidence

        providers = caller_provider_controls(self, self.admission)
        provider = self.admission.server.host_probe

        def read_host(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            if key.destination.target != "hana-gpu":
                return provider(key)
            evidence = private_provider_evidence(self.admission, key, providers.claim_paths("hana-gpu"))
            return replace(evidence, generation=gpu_command_generation(key.command), eligibility=placement.AllowedHost())

        _ = self.enterContext(mock.patch.object(self.admission.server, "host_probe", side_effect=read_host))
        return helper, proof

    def assert_pinned_wait_keeps_its_live_record(self, kind: str) -> None:
        self.configure("natedev,mac")
        self.enable_mac()
        paths = claim_state.StatePaths(Path(self.environment["MAC_TEST_STATE_DIR"]), "mac", platform="macos")
        start = process_start.process_start(os.getpid())
        assert isinstance(start, process_start.Started)
        owner = "86c49103-6143-4766-a2d8-f8041f7a9174"
        paths.directory.mkdir(parents=True, exist_ok=True)
        mac_test.write_json(paths.run, {
            "claim_id": "fixture-busy-claim", "episode": "fixture-busy-episode", "attempt": "fixture-busy-attempt",
            "pid": os.getpid(), "proc_start": start.start, "submitting_session": owner, "holder_session": owner,
            "worktree": str(self.root), "what": "private fixture work", "since": "2026-11-01T00:00:01+00:00",
        })
        waiter = self.root / "capture-pinned-wait.py"
        self.write_executable(waiter, r'''
import json
import os
from pathlib import Path
import runpy

with open(Path.home() / ".claude/scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
from scripts.direct.step_row_test_support import read_step_row
snapshot = Path(os.environ["TEST_RUNNER_STATE"], "waiting-step.json")
if not snapshot.exists():
    records = list(Path(os.environ["VERIFY_STEPS_DIR"]).glob("*.json"))
    assert len(records) == 1
    row = read_step_row(records[0].stem)
    snapshot.write_text(json.dumps(row))
    Path(os.environ["TEST_BUSY_CLAIM"]).unlink()
runpy.run_path(str(Path(os.environ["TEST_SOURCE_REPO"]) / "scripts/direct/local_release_wait.py"), run_name="__main__")
''')
        result = self.verify(kind, "sample", "--target", "mac", extra={
            "TEST_BUSY_CLAIM": str(paths.run), "VERIFY_LOCAL_RELEASE_WAIT_SCRIPT": str(waiter)})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        replies = [wire.parse_reply(json.dumps(reply))
                   for line in (self.runner_state / "queue-events.jsonl").read_text().splitlines()
                   for reply in cast(list[dict[str, object]], cast(dict[str, object], json.loads(line))["replies"])]
        waits = [reply.wait for reply in replies if isinstance(reply, wire.PlacementWait)
                 and isinstance(reply.wait, wire.PlacementResourceWait)]
        self.assertTrue(waits)
        self.assertTrue(all(wait.resource == "mac" and wait.reason == "busy" for wait in waits))
        self.assertIn("busy: private fixture work since ", result.stderr)
        row = cast(dict[str, object], json.loads((self.runner_state / "waiting-step.json").read_text()))
        # List 2602: a producer's Mac pin is a Mac-only run; it waits in the hold state with no pinned target.
        self.assertEqual((row["pinned_target"], row["state"]), ("", "waiting_hold"))
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(self.admission.history(), [])
        self.assertEqual([event["target"] for event in self.ssh_events()], ["mac"])
