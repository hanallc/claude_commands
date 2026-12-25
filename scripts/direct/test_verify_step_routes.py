"""Real verify step routing: admission."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import unittest
from typing import cast
from unittest import mock

from scripts.build_queue import admission_protocol as wire, admission_records as records, admission_service as service, named_machines
from scripts.build_queue.admission_test_support import caller_admission
from scripts.build_targets import target_config

from scripts.direct.verify_step_routes_test_support import StepSequenceFixture, TARGETS as TARGETS, RUNNER as RUNNER
from scripts.lib.shell_test_support import shell_functions


class VerifyCallShellTests(unittest.TestCase):
    def run_shell(self, script: str) -> str:
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_clippy_repair_uses_the_clippy_position(self) -> None:
        scripts = Path(__file__).resolve().parents[1]
        script = shell_functions(scripts / "direct" / "verify.sh", "run_step")
        script += shell_functions(scripts / "lint" / "invoke.sh", "invoke_clippy", "invoke_clippy_fix")
        script += r'''
set -eu
CMD=lint
VERIFY_STEP_COUNT=2
BUILDLOG_FIRST_STEP_REQUEST=fixture
CLIPPY_FIX_JOBS=8
lint_config_enabled() { return 0; }
buildlog_step_compiles() { return 0; }
step_writes_tree() { return 0; }
route_compiling_step() { printf '%s of %s\n' "$BUILDLOG_VERIFY_POSITION" "$BUILDLOG_VERIFY_TOTAL"; }
run() { (run_step "$@"); }
invoke_clippy -p sample
invoke_clippy_fix -p sample
'''
        self.assertEqual(self.run_shell(script).splitlines(), ["2 of 2", "2 of 2"])

    def test_verify_call_omits_the_worker_session_directory(self) -> None:
        script = shell_functions(Path(__file__).with_name("verify.sh"), "format_verify_call")
        script += r'''
set -eu
format_verify_call --session-dir '/private/worker session' final sample --local 'creates a Linux install'
printf '%s\n' "$VERIFY_CALL_TEXT"
'''
        self.assertEqual(self.run_shell(script).strip(), "verify final sample --local 'creates a Linux install'")


class VerifyStepRoutesTests(StepSequenceFixture):
    def test_verb_list_runs_in_order_with_one_run_identity(self) -> None:
        self.prepare_repository()
        self.prepare_doc_checkout()
        admission = caller_admission(self.fixture, self.fixture.root, self.fixture.environment)
        previous = admission.server.handle_request
        requests: dict[str, wire.PlacementRequest] = {}

        def handle(request: wire.Request, connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                   ) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest):
                _ = requests.setdefault(request.identity.step, request)
            return previous(request, connection)

        self.fixture.environment["BUILDLOG_OFF"] = "0"
        with mock.patch.object(admission.server, "handle_request", side_effect=handle):
            result = self.run_verify("test,lint,doc", "sample")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(requests), ["nextest", "mend", "clippy", "doc"])
        run = requests["nextest"].run
        self.assertIsInstance(run, wire.RunIdentity)
        assert isinstance(run, wire.RunIdentity)
        self.assertEqual([requests[step].run for step in ("mend", "clippy")], [run, run])
        # Doc uses the same run identity for its queue rank.
        self.assertEqual(requests["doc"].run, run)
        rows = cast(list[dict[str, object]], self.fixture.call_records())
        self.assertEqual([row["verb"] for row in rows], ["test", "lint", "doc"])
        self.assertEqual([row.get("run_id") for row in rows], [f"{run.pid}:{run.start_time}"] * 3)
        self.assertEqual(len({row["id"] for row in rows}), 3)
        self.assert_removed()

    def test_verb_list_prepares_only_the_first_requested_step(self) -> None:
        request_path = self.fixture.root / "request.json"
        self.fixture.environment.update({
            "BUILDLOG_FIRST_STEP_REQUEST": str(request_path),
            "BUILDLOG_FIRST_STEP_EPISODE": "first-verb",
            "BUILDLOG_FIRST_STEP_SINCE": "1",
        })
        result = self.run_verify("test,lint", "sample")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        request = wire.parse_request(request_path.read_text())
        assert isinstance(request, wire.PlacementRequest)
        self.assertEqual((request.episode, request.identity.step), ("first-verb", "nextest"))
        self.assertEqual(self.mac_rows(), [])
        self.assert_removed()

    def test_verb_list_stops_at_the_first_failure_and_returns_its_status(self) -> None:
        self.fixture.environment.update({"TEST_MAC_ALLOWED": "0", "TEST_LOCAL_STATUS": "41"})
        result = self.run_verify("test,lint,doc", "sample")
        self.assertEqual(result.returncode, 41, result.stdout + result.stderr)
        steps = [event["args"] for event in self.fixture.cargo_events()]
        self.assertEqual(sum(args[:2] == ["nextest", "run"] for args in steps), 1)
        self.assertTrue(all(args[0] in ("metadata", "nextest") for args in steps), steps)
        self.assert_removed()

    def test_check_uses_mac_during_hold_and_removes_record(self) -> None:
        self.verify_placements("check", "sample", ("--keep-going",), ("check",))
        rows = self.mac_rows()
        self.assertEqual(len(rows), 1)
        record = cast(dict[str, object], rows[0]["record"])
        self.assertEqual((record["kind"], record["state"]), ("check", "on_mac"))
        self.assertEqual(record["runs_on"], {"kind": "any_target", "mac_targets": ["mac"]})
        self.assertEqual([event for event in self.fixture.cargo_events()
                          if event["args"][:1] != ["metadata"]], [])
        decisions = [cast(dict[str, object], json.loads(line)) for line in self.events.read_text().splitlines()
                     if cast(dict[str, object], json.loads(line))["command"] == "constraints"]
        self.assertTrue(decisions)
        self.assertTrue(all(row["call_id"] == "" for row in decisions))
        self.assert_removed()

    def test_natedev_only_waits_for_release_before_running(self) -> None:
        # A check is natedev_only only through a producer's natedev pin; linux_only never keeps a check off the Mac.
        self.fixture.environment["TEST_MAC_ALLOWED"] = "0"
        admission = caller_admission(self.fixture, self.fixture.root, self.fixture.environment)
        previous = admission.server.handle_request
        submitted: list[wire.PlacementRequest] = []

        def handle(request: wire.Request, connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                   ) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest):
                submitted.append(request)
            return previous(request, connection)

        with mock.patch.object(admission.server, "handle_request", side_effect=handle):
            result = self.run_verify("check", "sample", "--local", "creates a Linux install")
        self.assertTrue(submitted)
        # The request sends no route, and a natedev pin sends no fact: the queue takes the pin at the assignment (L2602).
        self.assertEqual({named_machines.field_route(request) for request in submitted}, {target_config.ANY_ELIGIBLE_TARGET})
        facts = records.VerifyCall("check", "verify check sample", 1, 1)
        self.assertTrue(all(request.identity.verify == facts for request in submitted))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        commands = [cast(dict[str, object], json.loads(line))["command"] for line in self.events.read_text().splitlines()]
        self.assertTrue(self.fixture.local_waits)
        self.assertEqual(commands.count("constraints"), 1)
        self.assertEqual(self.mac_rows(), [])
        self.assertTrue(any(event["args"][:1] == ["check"] for event in self.fixture.cargo_events()))
        self.assert_removed()

    def test_linux_only_check_uses_a_separate_natedev_placement_after_mac(self) -> None:
        self.prepare_linux_only_repository()
        admission = caller_admission(self.fixture, self.fixture.root, self.fixture.environment)
        previous = admission.server.handle_request
        requests: dict[str, wire.PlacementRequest] = {}

        def handle(request: wire.Request, connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                   ) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest):
                _ = requests.setdefault(request.episode, request)
            return previous(request, connection)

        with mock.patch.object(admission.server, "handle_request", side_effect=handle):
            result = self.run_verify("check", "cargo-tonnage")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr.count(
            "verify.sh: check passed on the Mac; natedev now runs it for the Linux-only code.\n"), 1, result.stderr)
        self.assertEqual(len(self.mac_rows()), 1)
        self.assertEqual(len(requests), 2, list(requests.values()))
        self.assertEqual(len([event for event in self.fixture.cargo_events() if event["args"][:1] == ["check"]]), 1)
        events = [cast(dict[str, object], json.loads(line)) for line in self.events.read_text().splitlines()]
        coverage, = [cast(list[str], row["args"]) for row in events if row["command"] == "natedev-coverage"]
        self.assertEqual(coverage[coverage.index("--settings") + 1], self.fixture.environment["MAC_TEST_CONFIG"])
        self.assertEqual(coverage[coverage.index("--package") + 1], "cargo-tonnage")
        mac, local = requests.values()
        self.assertEqual(local.constraints.command, mac.constraints.command)
        self.assertEqual(local.identity.verify, mac.identity.verify)
        # The client sends the linux-only fact and no route; the queue keeps the step on Linux machines (L2602 part a).
        self.assertIn("linux-only", local.identity.facts)
        self.assert_removed()

    def test_linux_only_check_reports_a_natedev_failure_after_mac(self) -> None:
        self.prepare_linux_only_repository()
        self.fixture.environment["TEST_LOCAL_CHECK_STATUS"] = "101"
        result = self.run_verify("check", "cargo-tonnage")
        self.assertEqual(result.returncode, 101, result.stdout + result.stderr)
        self.assertEqual(len(self.mac_rows()), 1)
        self.assertIn("check failed on natedev (exit 101)", result.stderr)
        self.assert_removed()

    def test_linux_only_check_rejects_an_edit_after_the_mac_copies_the_tree(self) -> None:
        self.prepare_linux_only_repository()
        self.fixture.environment["TEST_EDIT_AFTER_MAC_COPY"] = "1"
        result = self.run_verify("check", "cargo-tonnage")
        self.assertEqual(result.returncode, 77, result.stdout + result.stderr)
        self.assertIn("the tree changed between the Mac and natedev runs", result.stderr)
        self.assertNotIn("natedev now runs it", result.stderr)
        self.assertEqual(len(self.mac_rows()), 1)
        self.assertFalse(any(event["args"][:1] == ["check"] for event in self.fixture.cargo_events()))
        self.assert_removed()

    def test_check_reads_linux_only_settings_again_after_the_mac_passes(self) -> None:
        self.prepare_linux_only_repository()
        settings = Path(self.fixture.environment["MAC_TEST_CONFIG"])
        _ = settings.write_text(settings.read_text().replace("linux_only.cargo-liner=cargo-tonnage", "linux_only.cargo-liner="))
        self.fixture.environment["TEST_CHANGE_MAC_SETTINGS"] = "linux-only"
        result = self.run_verify("check", "cargo-tonnage")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self.mac_rows()), 1)
        self.assertEqual(sum(event["args"][:1] == ["check"] for event in self.fixture.cargo_events()), 1)
        self.assert_removed()

    def test_check_refuses_unreadable_linux_only_settings_after_the_mac_passes(self) -> None:
        self.prepare_linux_only_repository()
        self.fixture.environment["TEST_CHANGE_MAC_SETTINGS"] = "remove"
        result = self.run_verify("check", "cargo-tonnage")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("cannot check Linux-only package coverage after the Mac pass", result.stderr)
        self.assertIn("cannot read linux_only.cargo-liner", result.stderr)
        self.assertEqual(len(self.mac_rows()), 1)
        self.assertFalse(any(event["args"][:1] == ["check"] for event in self.fixture.cargo_events()))
        self.assert_removed()

    def test_portable_named_check_runs_only_on_mac(self) -> None:
        self.prepare_linux_only_repository()
        result = self.run_verify("check", "portable")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self.mac_rows()), 1)
        self.assertFalse(any(event["args"][:1] == ["check"] for event in self.fixture.cargo_events()))
        self.assert_removed()

    def test_linux_only_check_runs_once_when_natedev_runs_first(self) -> None:
        self.prepare_linux_only_repository()
        (Path(self.fixture.environment["BUILD_HOLD_DIR"]) / "other").unlink()
        config = self.fixture.root / "build_targets.conf"
        _ = config.write_text(config.read_text().replace("targets=mac,natedev", "targets=natedev,mac"))
        result = self.run_verify("check", "cargo-tonnage")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.mac_rows(), [])
        self.assertEqual(len([event for event in self.fixture.cargo_events() if event["args"][:1] == ["check"]]), 1)
        self.assert_removed()

    def test_linux_only_lint_runs_mend_and_clippy_on_both_machines(self) -> None:
        self.prepare_linux_only_repository()
        self.fixture.environment["TEST_HOLD_AFTER_MEND"] = "1"
        self.verify_placements("lint", "cargo-tonnage", ("--check", "--no-cache"), ("mend", "clippy"))
        self.assertEqual([cast(list[str], row["args"])[cast(list[str], row["args"]).index("--verb") + 1]
                          for row in self.mac_rows()], ["mend-check", "clippy"])
        self.assertEqual([event["args"][0] for event in self.fixture.cargo_events()
                          if event["args"][0] in ("mend", "clippy")], ["mend", "clippy"])
        self.assert_removed()

    def test_linux_only_lint_reports_a_natedev_clippy_failure_after_mac(self) -> None:
        self.prepare_linux_only_repository()
        self.fixture.environment.update({"TEST_HOLD_AFTER_MEND": "1", "TEST_LOCAL_CLIPPY_STATUS": "101"})
        result = self.run_verify("lint", "cargo-tonnage", "--check", "--no-cache")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        mac_commands = [cast(list[str], row["args"]) for row in self.mac_rows()]
        self.assertEqual([args[args.index("--verb") + 1] for args in mac_commands], ["mend-check", "clippy"])
        self.assertIn("clippy failed on natedev (exit 101)", result.stderr)
        self.assert_removed()

    def test_linux_only_final_runs_check_and_nextest_on_natedev(self) -> None:
        self.prepare_linux_only_repository()
        (Path(self.fixture.environment["BUILD_HOLD_DIR"]) / "other").unlink()
        self.verify_placements("final", "cargo-tonnage", (), ("check", "nextest"))
        self.assertEqual(self.mac_rows(), [])
        commands = [event["args"] for event in self.fixture.cargo_events()]
        self.assertEqual(sum(args[:1] == ["check"] for args in commands), 1)
        self.assertEqual(sum(args[:2] == ["nextest", "run"] and "--no-run" not in args for args in commands), 1, commands)
        self.assert_removed()

    def verify_placements(self, verb: records.VerifyVerb, package: str, flags: tuple[str, ...],
                          steps: tuple[str, ...]) -> None:
        admission = caller_admission(self.fixture, self.fixture.root, self.fixture.environment)
        previous = admission.server.handle_request
        submitted: list[wire.PlacementRequest] = []

        def handle(request: wire.Request, connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                   ) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest):
                submitted.append(request)
            return previous(request, connection)

        with mock.patch.object(admission.server, "handle_request", side_effect=handle):
            if verb == "doc":
                # Prepare the doc request before the caller takes its checkout lease.
                prepared = self.fixture.root / "doc-request.json"
                with mock.patch.dict(self.fixture.environment, {
                    "BUILDLOG_FIRST_STEP_REQUEST": str(prepared),
                    "BUILDLOG_FIRST_STEP_EPISODE": "doc-fixture",
                    "BUILDLOG_FIRST_STEP_SINCE": "1",
                }):
                    result = self.run_verify(verb, package, *flags)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                request = wire.parse_request(prepared.read_text())
                assert isinstance(request, wire.PlacementRequest)
                submitted.append(request)
            else:
                result = self.run_verify(verb, package, *flags)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        seen = list(dict.fromkeys(request.identity.step for request in submitted))
        self.assertEqual(seen, list(steps))
        for request in submitted:
            self.assertEqual(request.identity.verify, records.VerifyCall(
                verb, " ".join(("verify", verb, package, *flags)), steps.index(request.identity.step) + 1, len(steps)))

    def test_each_verify_verb_sends_its_call_and_step_position(self) -> None:
        metadata = cast(dict[str, object], json.loads(self.fixture.environment["TEST_METADATA"]))
        metadata["target_directory"] = str(self.fixture.root / "target")
        package, = cast(list[dict[str, object]], metadata["packages"])
        targets = cast(list[dict[str, object]], package["targets"])
        source = self.fixture.root / "src" / "main.rs"
        _ = source.write_text("fn main() {}\n")
        targets.append({"name": "sample", "kind": ["bin"], "test": True, "src_path": str(source)})
        self.fixture.environment["TEST_METADATA"] = json.dumps(metadata)
        cases: tuple[tuple[records.VerifyVerb, tuple[str, ...], tuple[str, ...]], ...] = (
            ("test", ("--no-cache",), ("nextest",)),
            ("doc", (), ("doc",)),
            ("example", (), ("clippy",)),
            ("build", ("--release",), ("build",)),
        )
        for verb, flags, steps in cases:
            with self.subTest(verb=verb):
                self.verify_placements(verb, "sample", flags, steps)

    def test_unreadable_record_refuses_before_local_or_mac_compile(self) -> None:
        script = Path(self.fixture.environment["BUILD_TARGETS_SCRIPT"])
        # Damage the record in a check that still reports the active hold.
        source = TARGETS.replace('    if command in ("constraints",', '''    if command == "assigned-info":
        for record in Path(os.environ["VERIFY_STEPS_DIR"]).glob("*.json"):
            record.write_text("{")
    if command in ("constraints",''')
        _ = script.write_text(source)
        result = self.run_verify("check", "sample")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("step refused", result.stderr)
        self.assertEqual(self.mac_rows(), [])
        self.assertFalse(any(event["args"][:1] == ["check"] for event in self.fixture.cargo_events()))
        self.assert_removed()

if __name__ == "__main__":
    _ = unittest.main()
