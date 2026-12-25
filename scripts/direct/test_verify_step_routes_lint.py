"""Real verify step routing: lint."""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import subprocess
import unittest
from typing import cast
from unittest import mock

from scripts.build_queue import admission_protocol as wire, admission_service as service, named_machines, placement
from scripts.build_queue.admission_test_support import caller_admission, caller_provider_controls
from scripts.build_queue.placement_test_support import write_mac_block
from scripts.build_queue.test_place_take import REPLACED, UNIT, run_number, unit_request
from scripts.direct.verify_step_routes_test_support import StepSequenceFixture
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_pressure_reading


class VerifyStepRoutesTests(StepSequenceFixture):
    def test_lint_formats_locally_and_judges_on_mac_without_fix_passes(self) -> None:
        result = self.run_verify("lint", "sample")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = self.mac_rows()
        verbs: list[str] = []
        for row in rows:
            words = cast(list[str], row["args"])
            verbs.append(words[words.index("--verb") + 1])
            self.assertNotIn("--fix", words)
        self.assertEqual(verbs, ["mend-check", "clippy"])
        local = [event["args"] for event in self.fixture.cargo_events() if event["args"][:1] != ["metadata"]]
        self.assertTrue(any("fmt" in words for words in local), local)
        self.assertFalse(any("mend" in words or "clippy" in words for words in local), local)
        self.assert_removed()

    def test_refused_replacement_stops_lint_check_at_the_first_request(self) -> None:
        (Path(self.fixture.environment["BUILD_HOLD_DIR"]) / "other").unlink()
        self.fixture.environment["BUILDLOG_UNIT"] = "queue"
        admission = caller_admission(self.fixture, self.fixture.root, self.fixture.environment)
        handle = admission.server.handle_request
        requests: list[wire.PlacementRequest] = []

        def observe(request: wire.Request,
                    connection: service.Connection | service.NoConnection = service.NO_CONNECTION) -> list[wire.Reply]:
            if isinstance(request, wire.PlacementRequest):
                requests.append(request)
            return handle(request, connection)

        with mock.patch.object(admission.server, "handle_request", side_effect=observe):
            result = self.run_verify("lint", "--check", "--replace", "20261225T082204-11-96dd")
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertEqual(len(requests), 1, output)
        self.assertEqual(output.count("--replace 20261225T082204-11-96dd names no waiting run"), 1, output)
        self.assertNotIn("admission service unavailable", output)
        self.assertNotIn("rustfmt start", output)
        self.assertNotIn("taplo start", output)
        self.assertFalse(self.mac_rows())

    def test_refused_held_judgment_returns_to_lint(self) -> None:
        _ = self.assert_refused_held_judgment_returns_to_lint("mend")

    def test_refused_held_clippy_after_a_passed_mend_returns_to_lint(self) -> None:
        _ = self.assert_refused_held_judgment_returns_to_lint("clippy")
        # The held mend passed on the Mac before the refusal.
        first = cast(list[str], self.mac_rows()[0]["args"])
        self.assertEqual(first[first.index("--verb") + 1], "mend-check")

    def test_refused_held_judgment_with_replace_returns_to_lint(self) -> None:
        self.assert_replacing_lint_returns_to_natedev(hold_ends_first=False)

    def test_hold_that_ends_before_the_first_request_with_replace_returns_to_lint(self) -> None:
        self.assert_replacing_lint_returns_to_natedev(hold_ends_first=True)

    def assert_replacing_lint_returns_to_natedev(self, *, hold_ends_first: bool) -> None:
        """The lint takes the place of a waiting run, also when the queue refuses its first request."""
        self.fixture.environment["BUILDLOG_UNIT"] = UNIT
        admission = caller_admission(self.fixture, self.fixture.root, self.fixture.environment)
        # The queue accepts the macos need of this caller only with proof. The end of the hold removes the proof.
        admission.caller_role = lambda _pid: named_machines.NotProducer("the unit queue")
        with admission.loop_turn():
            admission.hold_starts()
            run = admission.run_owner()
            waiting = unit_request(admission, run)
        handle = admission.server.handle_request
        entered: list[wire.AdmitRequest] = []
        first_replies: list[wire.Reply] = []
        accepted: list[wire.PlacementRequest] = []

        def observe(request: wire.Request,
                    connection: service.Connection | service.NoConnection = service.NO_CONNECTION) -> list[wire.Reply]:
            if not isinstance(request, wire.PlacementRequest) or accepted:
                return handle(request, connection)
            if not entered:
                # The run to replace waits in the repository of this lint, which the first request names.
                entered.append(replace(waiting, profile=replace(waiting.profile, repo=request.profile.repo,
                                                                repository=request.profile.repository)))
                first_replies.extend(handle(entered[0]))
            replies = handle(request, connection)
            if any(isinstance(reply, wire.Refused) for reply in replies):
                return replies
            accepted.append(request)
            # With no connection the pass runs now, so the lint has the place before memory is free.
            _ = handle(request)
            write_pressure_reading(admission.readings.pressure_path)
            return replies

        with mock.patch.object(admission.server, "handle_request", side_effect=observe):
            output = self.assert_refused_held_judgment_returns_to_lint(
                "mend", "--replace", run_number(run).text, hold_ends_first=hold_ends_first)
        self.assertIsInstance(first_replies[0], wire.Wait)
        self.assertIn("This run asks for macos, and the queue cannot prove it", output)
        self.assertNotIn("The queue refused the replacement.", output)
        with admission.loop_turn():
            self.assertEqual(handle(entered[0]), [REPLACED])

    def assert_refused_held_judgment_returns_to_lint(self, verb: str, *options: str, hold_ends_first: bool = False) -> str:
        """The service gets the held step of this verb, the Mac refuses it, and the hold ends.

        With hold_ends_first, the hold ends before the service reads the step, so the service itself refuses it.
        """
        holder = Path(self.fixture.environment["BUILD_HOLD_DIR"]) / "other"
        holder.unlink()
        reader = Path(self.fixture.environment["LINT_CONFIG_READER"])
        with reader.open("a") as stream:
            _ = stream.write("""
lint_config_enabled() {
    if [[ "$1" == mend && -z "${TEST_MEND_HOLD_STARTED:-}" ]]; then
        TEST_MEND_HOLD_STARTED=1
        printf 'test hold\n' > "$BUILD_HOLD_DIR/other"
    fi
    return 0
}
""")
        admission = caller_admission(self.fixture, self.fixture.root, self.fixture.environment)
        previous = admission.server.handle_request
        refused: list[placement.HostSelection] = []
        reasons = ["The fixture refused the held lint pass"]

        def refuse_judgment(request: wire.Request,
                            connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                            ) -> list[wire.Reply]:
            if (isinstance(request, wire.PlacementRequest) and not refused
                    and verb in request.constraints.command
                    and "--fix" not in request.constraints.command):
                refused.append(request.constraints.selection)
                if hold_ends_first:
                    holder.unlink()
                    replies = previous(request, connection)
                    reasons[:] = [reply.reason for reply in replies if isinstance(reply, wire.Refused)]
                    return replies
                reason, = reasons
                caller_provider_controls(self.fixture, admission).set_host("mac", placement.TemporaryExclusion("blocked"))
                # With no connection the pass runs now, so the run has its place before the refusal.
                _ = previous(request)
                # The queue reads the block record itself, so the later Mac steps are refused only with a real record.
                write_mac_block("other-session")
                holder.unlink()
                return [wire.DispatchStatus(placement.UnknownAssignment(request.episode, ""),
                    placement.ClosedAssignment(reason), placement.NoLaunchPermission(reason))]
            return previous(request, connection)

        # The queue and the lint read the same private block record.
        mac_state = {"MAC_TEST_STATE_DIR": self.fixture.environment["MAC_TEST_STATE_DIR"]}
        with (mock.patch.dict(os.environ, mac_state),
              mock.patch.object(admission.server, "handle_request", side_effect=refuse_judgment)):
            result = self.run_verify("lint", "sample", "--no-cache", *options)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        # List 2602: a held natedev sends the judgment to the Mac; the queue proves the need from the hold.
        self.assertEqual(refused, [placement.MacOnlyHost()])
        reason, = reasons
        # When the hold ends first, the held clippy step after the mend step gets the same refusal.
        self.assertEqual(output.count(f"verify.sh: this lint step did not go to the Mac ({reason}).\n"),
                         2 if hold_ends_first else 1, output)
        local = [event["args"] for event in self.fixture.cargo_events()]
        self.assertTrue(any(args[:1] == ["mend"] and "--fix" in args for args in local), local)
        self.assert_removed()
        return output

    def test_refused_internal_mac_pin_accepts_an_unset_caller_pin(self) -> None:
        verify = Path(__file__).with_name("verify.sh")
        script = shell_functions(verify, "placement_once") + r'''
set -eu
unset PINNED_TARGET
HOLD_WAIT_DIR=$PWD DOC_REPO_TOP=$PWD BUILDLOG_DIR=$PWD
BUILDLOG_MEM_ADMIT_SCRIPT=admission-client
PKG=sample CMD=lint PLACEMENT_SOURCE_KEY=source PLACEMENT_SESSION=session
PLACEMENT_EPISODE=lint-episode PLACEMENT_SINCE=123
PLACEMENT_ASSIGNMENT_FILE=$PWD/assignment PLACEMENT_GRANT_FILE=$PWD/grant
PLACEMENT_COMMAND=(cargo clippy)
STEP_FORCE_MAC=1 LINT_MAC_FIX=1 LINT_LEFT_QUEUE_STATUS=79
verify_helper() { printf 'refused\tThe fixture refused lint\n'; }
placement_failed() { :; }
status=0
placement_once || status=$?
[[ "$status" == "$LINT_LEFT_QUEUE_STATUS" ]]
[[ "$LAST_TARGET_OUTCOME" == declined && "$LAST_TARGET_REASON" == 'The fixture refused lint' ]]
'''
        result = subprocess.run(["bash", "--noprofile", "--norc", "-c", script], cwd=self.fixture.root,
                                env={"PATH": os.environ["PATH"]}, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_refused_mac_lint_step_leaves_the_queue(self) -> None:
        verify = Path(__file__).with_name("verify.sh")
        script = shell_functions(verify, "placement_once") + r'''
set -eu
unset PINNED_TARGET
HOLD_WAIT_DIR=$PWD DOC_REPO_TOP=$PWD BUILDLOG_DIR=$PWD
BUILDLOG_MEM_ADMIT_SCRIPT=admission-client
PKG=sample CMD=lint PLACEMENT_SOURCE_KEY=source PLACEMENT_SESSION=session
PLACEMENT_EPISODE=lint-episode PLACEMENT_SINCE=123 PLACEMENT_OWNER_PID=4567
PLACEMENT_ASSIGNMENT_FILE=$PWD/assignment PLACEMENT_GRANT_FILE=$PWD/grant
PLACEMENT_COMMAND=(cargo clippy)
STEP_FORCE_MAC=1 LINT_LEFT_QUEUE_STATUS=79
verify_helper() {
    if [[ "$2" == cancel-placement ]]; then printf '%s\n' "$*" >> "$PWD/cancelled"; return 0; fi
    printf 'refused\tblocked\n'
    return 2
}
placement_failed() { :; }
status=0
placement_once 2>/dev/null || status=$?
printf 'status %s\n' "$status"
cat "$PWD/cancelled"
'''
        for fix_pass, status, reason in (("1", 79, "the Mac refused the fix pass"), ("0", 2, "the Mac refused the lint step")):
            with self.subTest(fix_pass=fix_pass):
                (self.fixture.root / "cancelled").unlink(missing_ok=True)
                result = subprocess.run(["bash", "--noprofile", "--norc", "-c", script], cwd=self.fixture.root,
                                        env={"PATH": os.environ["PATH"], "LINT_MAC_FIX": fix_pass}, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.stdout, f"status {status}\nadmission-client cancel-placement "
                                 + f"--episode lint-episode --pid 4567 --reason {reason}\n")

    def test_only_a_refused_replacement_fails_the_check(self) -> None:
        verify = Path(__file__).with_name("verify.sh")
        script = shell_functions(verify, "placement_once", "placement_failed") + r'''
set -eu
unset PINNED_TARGET
HOLD_WAIT_DIR=$PWD DOC_REPO_TOP=$PWD BUILDLOG_DIR=$PWD
BUILDLOG_MEM_ADMIT_SCRIPT=admission-client
PKG=sample CMD=lint PLACEMENT_SOURCE_KEY=source PLACEMENT_SESSION=session
PLACEMENT_EPISODE=lint-episode PLACEMENT_SINCE=123
PLACEMENT_ASSIGNMENT_FILE=$PWD/assignment PLACEMENT_GRANT_FILE=$PWD/grant
PLACEMENT_COMMAND=(cargo mend)
STEP_FORCE_MAC=1 LINT_LEFT_QUEUE_STATUS=79
VERIFY_REPLACE_ARGS=(--replace 20261225T082204-11-96dd)
build_check_record_failure() { printf 'failure: %s\n' "$1"; }
verify_helper() { printf '%b' "$TEST_REPLY"; return 2; }
status=0
placement_once || status=$?
printf 'status %s, placement failed %s, next step sends: %s\n' "$status" "$PLACEMENT_FAILED" "${VERIFY_REPLACE_ARGS[*]}"
'''
        refused = "verify.sh: this lint step did not go to the Mac (The fixture refused lint).\n"
        left = "status 2, placement failed 1, next step sends: --replace 20261225T082204-11-96dd\n"
        for reply, expected in (("refused\\tThe fixture refused lint\\n", refused + left),
                                ("", "failure: The queue refused the replacement.\n" + left)):
            with self.subTest(reply=reply):
                result = subprocess.run(["bash", "--noprofile", "--norc", "-c", script], cwd=self.fixture.root,
                                        env={"PATH": os.environ["PATH"], "TEST_REPLY": reply}, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual((result.returncode, result.stdout), (0, expected))

    def test_refused_mac_judgment_with_no_return_to_natedev_prints_the_reason(self) -> None:
        verify = Path(__file__).with_name("verify.sh")
        script = shell_functions(verify, "placement_once", "placement_failed", "judge_formatted_mac_fix",
                                 "lint_compile_judgment", "finish_formatted_coverage_mend",
                                 "finish_formatted_coverage_clippy") + r'''
set -eu
unset PINNED_TARGET
HOLD_WAIT_DIR=$PWD DOC_REPO_TOP=$PWD BUILDLOG_DIR=$PWD
BUILDLOG_MEM_ADMIT_SCRIPT=admission-client
PKG=sample CMD=lint PLACEMENT_SOURCE_KEY=source PLACEMENT_SESSION=session
PLACEMENT_EPISODE=lint-episode PLACEMENT_SINCE=123
PLACEMENT_ASSIGNMENT_FILE=$PWD/assignment PLACEMENT_GRANT_FILE=$PWD/grant
PLACEMENT_COMMAND=(cargo clippy)
LINT_LEFT_QUEUE_STATUS=79 FEATURE_FLAGS=()
verify_helper() { printf 'refused\tThe fixture refused lint\n'; return 2; }
start_coverage_watch() { :; }
finish_coverage_watch() { :; }
record_formatted_mac_fix() { echo 'the lint passed'; }
invoke_mend() { :; }
invoke_clippy() { placement_once; }
judge_formatted_mac_fix source
'''
        result = subprocess.run(["bash", "--noprofile", "--norc", "-c", script], cwd=self.fixture.root,
                                env={"PATH": os.environ["PATH"]}, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertEqual(output.count("verify.sh: this lint step did not go to the Mac (The fixture refused lint).\n"), 1, output)
        self.assertNotIn("the lint passed", output)

    def test_new_hold_during_formatting_keeps_noncompiling_work_protected(self) -> None:
        (Path(self.fixture.environment["BUILD_HOLD_DIR"]) / "other").unlink()
        cargo = self.fixture.bin_directory / "cargo"
        source = cargo.read_text().replace('arguments = sys.argv[1:]', '''arguments = sys.argv[1:]
if "fmt" in arguments:
    with open(Path.home() / ".claude/scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
    from scripts.direct.step_row_test_support import read_step_row
    record = read_step_row(os.environ["BUILDLOG_CALL_ID"])
    (Path(os.environ["PACKAGE_ROOT"]) / "fmt-state").write_text(record["state"])
    (Path(os.environ["BUILD_HOLD_DIR"]) / "other").write_text("new hold")
''')
        _ = cargo.write_text(source)
        self.fixture.write_executable(self.fixture.bin_directory / "taplo", '''
import os
from pathlib import Path
with open(Path.home() / ".claude/scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
from scripts.direct.step_row_test_support import read_step_row
record = read_step_row(os.environ["BUILDLOG_CALL_ID"])
(Path(os.environ["PACKAGE_ROOT"]) / "taplo-state").write_text(record["state"])
''')
        result = self.run_verify("lint", "sample")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.fixture.root / "fmt-state").read_text(), "local_noncompiling")
        self.assertEqual((self.fixture.root / "taplo-state").read_text(), "local_noncompiling")
        self.assertTrue(self.mac_rows())
        self.assert_removed()

if __name__ == "__main__":
    _ = unittest.main()
