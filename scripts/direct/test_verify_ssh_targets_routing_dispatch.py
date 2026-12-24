"""Check SSH routing with private verification processes."""
from __future__ import annotations

from dataclasses import replace
from typing import cast
from unittest import mock
import json

from scripts.build_queue import admission_protocol as wire, admission_service as service, placement
from scripts.build_queue.admission_records import HeadAdmissionStatus
from scripts.direct import verify_ssh_targets_test_support as support
from scripts.direct.verify_routing_test_support import VerifySshRoutingFixture
from scripts.lib.helper_tree_test_support import copy_helpers


class VerifySshRoutingTests(VerifySshRoutingFixture):
    def test_hana_gpu_local_lint_waits_for_its_cargo_folder(self) -> None:
        from scripts.build_queue.placement_test_support import local_candidate, placement_request

        helper, proof = self.gpu_lint_fixture()
        directory = self.root / "shared-target"
        folder = placement.CargoFolder(directory)
        initial = placement_request(self.admission)
        local = replace(initial, constraints=replace(initial.constraints,
            candidates=(local_candidate(self.admission),), cargo_folder=folder),
            prerequisite=placement.TokenNotRequired())
        with self.admission.loop_turn():
            holder, = self.admission.connect(local).replies()
        assert isinstance(holder, wire.LocalPlacementGranted), holder
        process = self.start_verify("lint", "--check", "--target", "hana-gpu", "--no-cache",
            extra={"BUILD_TARGETS_SCRIPT": str(helper), "CARGO_TARGET_DIR": str(directory)})

        def waits_for_folder() -> bool:
            with self.admission.loop_turn():
                for waiting in self.admission.server.waiters.values():
                    reply = waiting.last_reply
                    if isinstance(reply, wire.Wait):
                        cause = reply.reason.cause if isinstance(reply.reason, HeadAdmissionStatus) else reply.reason
                        if isinstance(cause, placement.CargoFolderWait):
                            return True
                return False

        try:
            self.wait_until(lambda: waits_for_folder() or proof.exists() or process.poll() is not None,
                            "local lint admission", directory=self.admission.state_dir)
            self.assertTrue(waits_for_folder(), "Local lint did not wait for its occupied Cargo folder")
            self.assertFalse(proof.exists())
        finally:
            self.admission.release(holder.grant)
        result = self.finish_verify(process)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(proof.read_text().splitlines(), ["local mend False", "box clippy "])

    def test_pinned_gpu_sends_the_joined_filter_to_the_box(self) -> None:
        self.configure_hana_gpu()
        _ = copy_helpers(self.home, "scripts/for_you", "scripts/style")
        with (self.root / "build_targets.conf").open("a") as settings:
            _ = settings.write("gpu_test_filter=group(=gpu) | group(/^gpu-/)\ngpu_test_targets=mac natedev hana-gpu\n")
        self.write_executable(self.bin_directory / "aws", "raise AssertionError('The fixture must not call AWS')\n")
        git_stub = self.bin_directory / "git"
        self.write_executable(git_stub, git_stub.read_text().replace("    wanted='HEAD^{tree}'",
            """    if [[ "$*" == 'rev-parse HEAD' ]]; then printf '%s\\n' "$TEST_ROOT_COMMIT"; exit 0; fi
    wanted='HEAD^{tree}'"""))
        helper = self.root / "gpu-targets.py"
        self.write_executable(helper, r'''
import json
import os
from pathlib import Path
import sys

source = Path(os.environ["TEST_SOURCE_REPO"])
with open(source / "scripts/lib/package_root.py") as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
''' + support.BUILD_TARGETS_STATUS + r'''
def main():
    if sys.argv[1] != "run-hana-gpu":
        return build_targets_status()
    from scripts.aws_target import gpu_size_trial

    words = sys.argv[sys.argv.index("--") + 1:]
    with (Path(os.environ["TEST_RUNNER_STATE"]) / "gpu-commands.jsonl").open("a") as commands:
        print(json.dumps(words), file=commands)
    kind = sys.argv[sys.argv.index("--kind") + 1]
    if kind == "test":
        assert words[:2] in (["env", "HANA_GPU_TEST_MODE=only"], ["env", "HANA_GPU_TEST_MODE=none"]), words
        cargo = words[2:]
        assert cargo[:3] == ["cargo", "nextest", "run"], cargo
        gpu_size_trial.check_nextest_pass("", "warning: no tests to run\n", cargo[3:])
    else:
        assert kind == "check" and words[:2] == ["cargo", "check"], words
    Path(sys.argv[sys.argv.index("--result-file") + 1]).write_text("outcome=passed\nseconds=1\n")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
''')
        requests: list[wire.PlacementRequest] = []
        rule = self.admission.server._machine_rule  # pyright: ignore[reportPrivateUsage]

        def record_placement(request: wire.Request, connection: service.Connection | service.NoConnection
                             ) -> wire.Request | wire.Refused | wire.PlacementWait:
            # The queue applies the producer's pin, so the test reads the request that the queue made (L2602 part a).
            ruled = rule(request, connection)
            if isinstance(ruled, wire.PlacementRequest):
                requests.append(ruled)
            return ruled

        commands_path = self.runner_state / "gpu-commands.jsonl"
        for invocation, mode, expected_filter in (
            (("test", "sample"), "only", "package(sample) & (group(=gpu) | group(/^gpu-/))"),
            (("test", "sample"), "none", "package(sample) & not (group(=gpu) | group(/^gpu-/))"),
            (("final",), "none", "not (group(=gpu) | group(/^gpu-/))"),
        ):
            with self.subTest(invocation=invocation, mode=mode):
                requests.clear()
                commands_path.unlink(missing_ok=True)
                with mock.patch.object(self.admission.server, "_machine_rule", side_effect=record_placement):
                    result = self.verify(*invocation, "--gpu-tests", mode, "--target", "hana-gpu",
                                         extra={"BUILD_TARGETS_SCRIPT": str(helper)})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                commands = [tuple(cast(list[str], json.loads(line))) for line in commands_path.read_text().splitlines()]
                queued = [request.constraints.command for request in requests
                          if request.constraints.selection == placement.PinnedHost("hana-gpu")]
                self.assertEqual(list(dict.fromkeys(queued)), commands)
                self.assertEqual(len(commands), 2 if invocation[0] == "final" else 1)
                self.assertEqual(commands[-1][:2], ("env", f"HANA_GPU_TEST_MODE={mode}"))
                arguments = commands[-1][5:]
                expression = arguments.index("-E")
                self.assertEqual(arguments[expression + 1], expected_filter)
                self.assertIn("--no-tests=warn", arguments)
                if invocation[0] == "test":
                    # List 6154: the record names the machine that ran the tests.
                    newest = max(self.saved_results(), key=lambda path: path.stat().st_mtime_ns).read_text()
                    self.assertIn("passed on hana-gpu", newest)
                    self.assertIn("host=hana-gpu\n", newest)

    def test_pinned_gpu_prints_the_placement_exclusion_once(self) -> None:
        self.configure_hana_gpu()
        settings = self.root / "cloud_gate.conf"
        _ = settings.write_text(settings.read_text().replace("team/hana", "team/other"))
        previous = self.admission.server.handle_request

        def block_wait_cleanup(request: wire.Request,
                               connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                               ) -> list[wire.Reply]:
            replies = previous(request, connection)
            if isinstance(request, wire.PlacementRequest) and any(
                    isinstance(reply, wire.DispatchStatus) for reply in replies):
                reply_path, = (self.root / "tmp").glob("verify*/placement-reply")
                reply_path.with_name(f"placement-{request.episode}.json.wait").mkdir()
            return replies

        for cleanup_error in (False, True):
            with self.subTest(cleanup_error=cleanup_error):
                handler = block_wait_cleanup if cleanup_error else previous
                with mock.patch.object(self.admission.server, "handle_request", side_effect=handler):
                    result = self.verify("test", "sample", "--test", "shader_variants", "--target", "hana-gpu")
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 2, output)
                self.assertEqual([line for line in output.splitlines() if line.startswith("verify.sh: target hana-gpu refused:")],
                                 ["verify.sh: target hana-gpu refused: This target requires the Hana repository"], output)
                if cleanup_error:
                    self.assertRegex(result.stderr, r"(?m)^\[Errno 21\] Is a directory: .*placement-.+-step-1\.json\.wait'")
                self.assertEqual(self.local_runs(), [])

    def test_pinned_gpu_prints_the_service_error_once(self) -> None:
        self.configure_hana_gpu()
        reason = "The fixture cannot place this step"
        previous = self.admission.server.handle_request

        def reject_request(request: wire.Request,
                           connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                           ) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest):
                return [wire.Refused(reason)]
            return previous(request, connection)

        with mock.patch.object(self.admission.server, "handle_request", side_effect=reject_request):
            result = self.verify("test", "sample", "--test", "shader_variants", "--target", "hana-gpu")
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertEqual([line for line in output.splitlines() if reason in line],
                         [f"verify.sh: target hana-gpu refused: admission service unavailable: {reason}"], output)
        self.assertEqual(self.local_runs(), [])
