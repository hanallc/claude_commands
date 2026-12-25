"""Test admission at the after-merge gate caller."""

from collections.abc import Generator
from contextlib import contextmanager, nullcontext, redirect_stdout
import io
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Literal, cast
import unittest
from unittest import mock

from scripts.copies import copies
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.lib import build_folders
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message.courier_result_test_support import CourierResult, FAILED, HELD, UNCERTAIN, UNKNOWN
from scripts.production import after_merge_gate, checkpoint_gate, land_queue, staff


GATE = ["python3", "scripts/production/gate.py", "--tests-only"]


def urgent_record(root: Path) -> checkpoint_gate.AfterMergeGateRecord:
    return {
        "tip": "tip", "checkpoint": "checkpoint", "production_doc": str(root / "plan.md"),
        "owner_id": "owner", "unit_id": "unit", "name": "production", "merge_branch": "main",
        "checkout": str(root), "production_log": "production.log", "zone": "UTC", "unit": "unit",
        "delivered_to": [], "paths": [], "merge_tests": [GATE], "flakes": [], "flaky_tests": [],
        "started": "", "pid": 0, "proc_start": "", "result": "pending", "detail": "", "log": str(root / "gate.log"),
    }


class AfterMergeGateTests(unittest.TestCase):
    def test_urgent_result_omits_the_test_binary_for_both_recipients(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "bump-gate.json"
            record = urgent_record(root)
            record["result"] = "red"
            checkpoint_gate.save_record(path, record)
            members = {name: SimpleNamespace(name=name, id=name) for name in ("unit", "owner")}
            with (mock.patch.dict(os.environ, {"HERDR_BIN": MISSING_HERDR_BIN}, clear=True),
                  mock.patch.object(staff, "snapshot", return_value=SimpleNamespace(rows_by_id=members)),
                  mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as send):
                checkpoint_gate.send_result(path, record)
                self.assertEqual(os.environ["HERDR_BIN"], MISSING_HERDR_BIN)
            self.assertEqual(checkpoint_gate.read_record(path)["delivered_to"], ["unit", "showrunner"])
            self.assertEqual(send.call_count, 2)
            for call in send.call_args_list:
                self.assertNotIn("HERDR_BIN", cast(dict[str, str], call.kwargs["env"]))

    def test_only_an_uncertain_result_stops_the_second_try_and_a_later_delivery_sends_again(self) -> None:
        members = {name: SimpleNamespace(name=name, id=name) for name in ("unit", "owner")}
        sent = subprocess.CompletedProcess([], 0, "SENT: delivered\n", "")
        for reply, tries in ((UNCERTAIN, 1), (UNKNOWN, 2), (FAILED, 2), (HELD, 2), (CourierResult(5, "PENDING: active\n"), 2),
                             (CourierResult(1, "QUEUED: offline\n"), 2), (CourierResult(1, ""), 2)):
            failed = subprocess.CompletedProcess([], reply.exit_code, reply.text, "")
            with (self.subTest(text=reply.text), TemporaryDirectory() as temporary,
                  redirect_stdout(io.StringIO()) as output,
                  mock.patch.object(staff, "snapshot", return_value=SimpleNamespace(rows_by_id=members)),
                  mock.patch.object(subprocess, "run", side_effect=[*[failed] * tries, sent]) as send):
                path = Path(temporary) / "gate.json"
                record = urgent_record(Path(temporary))
                record["result"] = "green"
                checkpoint_gate.save_record(path, record)
                checkpoint_gate.send_result(path, record)
                self.assertEqual(send.call_count, tries)
                self.assertEqual(checkpoint_gate.read_record(path)["delivered_to"], [])
                stopped = "no second try: " + " ".join(reply.text.splitlines())
                self.assertEqual(output.getvalue().count(stopped), 1 if reply is UNCERTAIN else 0)
                checkpoint_gate.send_result(path, record)
                self.assertEqual(send.call_count, tries + 1)
                self.assertEqual(checkpoint_gate.read_record(path)["delivered_to"], ["showrunner"])

    def test_a_bypass_failure_reaches_all_three_sessions_once(self) -> None:
        for result in ("red", "blocked"):
            with TemporaryDirectory() as temporary:
                root = Path(temporary)
                path = root / "gate.json"
                record = urgent_record(root)
                record["bypass"] = checkpoint_gate.BypassMerge(
                    commit="abc", producer="producer", commands="git revert --no-edit -m 1 abc")
                record["result"] = result
                record["detail"] = "merge test 1 failed"
                checkpoint_gate.save_record(path, record)
                members = {name: SimpleNamespace(name=name, id=name) for name in ("unit", "owner", "producer")}
                with (mock.patch.object(staff, "snapshot", return_value=SimpleNamespace(rows_by_id=members)),
                      mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as send):
                    checkpoint_gate.send_result(path, record)
                    checkpoint_gate.send_result(path, record)
                commands = [cast(list[str], call.args[0]) for call in send.call_args_list]
                self.assertEqual([command[command.index("--to") + 1] for command in commands],
                                 ["staff:unit", "staff:owner", "staff:producer"])
                for command in commands:
                    self.assertIn("--urgent", command)
                    for text in ("merge test 1", "tip tip", str(root / "gate.log"), "git revert --no-edit -m 1 abc"):
                        self.assertIn(text, command[command.index("--text") + 1])

    def test_missing_producer_retries_the_saved_item_without_an_empty_address(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "gate.json"
            record = urgent_record(root)
            record["bypass"] = checkpoint_gate.BypassMerge(commit="abc", producer="", item="L9", commands="revert")
            record["result"] = "red"
            checkpoint_gate.save_record(path, record)
            members = {name: SimpleNamespace(name=name, id=name) for name in ("unit", "owner", "producer")}
            with (mock.patch.object(staff, "snapshot", return_value=SimpleNamespace(rows_by_id=members)),
                  mock.patch.object(land_queue, "order_producer", side_effect=["missing", "missing", "", "", "producer"]) as lookup,
                  mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as send):
                checkpoint_gate.send_result(path, record, land_queue.order_producer)
                self.assertIn("L9", checkpoint_gate.read_record(path)["detail"])
                self.assertEqual(send.call_count, 2)
                checkpoint_gate.send_result(path, record, land_queue.order_producer)
                self.assertIn("L9", checkpoint_gate.read_record(path)["detail"])
                self.assertEqual(send.call_count, 2)
                checkpoint_gate.send_result(path, record, land_queue.order_producer)
                self.assertEqual(send.call_count, 3)
                self.assertEqual(lookup.call_args_list, [mock.call("L9")] * 5)
                self.assertIn("staff:producer", str(send.call_args))

    def test_only_the_first_verify_command_receives_the_copy_assignment(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            verify = root / "verify.sh"
            _ = verify.write_text(
                'printf "%s %s %s %s %s %s\\n" "$2" "${3:-initial}" "$BUILDLOG_RUN" '
                + '"${BUILDLOG_FIRST_STEP_ASSIGNMENT:--}" "${BUILDLOG_FIRST_STEP_ROUTE:--}" '
                + '"${BUILDLOG_FIRST_STEP_SINCE:--}"\n'
                + 'if [[ "$2" == merge && "$#" == 2 ]]; then\n'
                + '    echo "        FAIL [   0.001s] (1/1) bin checks::flaky"\n'
                + '    echo "     Summary [   0.001s] 1 test run: 0 passed, 1 failed, 0 skipped"\n'
                + '    echo "        FAIL [   0.001s] (1/1) bin checks::flaky"\n'
                + '    exit 1\n'
                + 'fi\n'
            )
            _ = (root / "Cargo.toml").write_text('[package]\nname = "package"\nversion = "0.1.0"\n')
            (root / "src").mkdir()
            (root / "src/lib.rs").touch()
            record_path = root / "bump-gate.json"
            record = urgent_record(root)
            record.update(paths=["src/lib.rs"], merge_tests=[["bash", str(verify), "test", "merge"]],
                          flaky_tests=["checks::flaky"])
            checkpoint_gate.save_record(record_path, record)

            @contextmanager
            def prepared_tree() -> Generator[Path]:
                with mock.patch.dict(os.environ, {
                    "BUILDLOG_RUN": "owner:123",
                    "BUILDLOG_FIRST_STEP_ASSIGNMENT": "package-assignment.json",
                    "BUILDLOG_FIRST_STEP_ROUTE": "package-route",
                    "BUILDLOG_FIRST_STEP_SINCE": "123.25",
                }):
                    yield root

            with (mock.patch.dict(os.environ, {"MERGE_CHECKPOINT_VERIFY": str(verify)}),
                  mock.patch.object(copies, "requested_source", return_value=nullcontext(root)),
                  mock.patch.object(copies, "command_tree", return_value=prepared_tree()),
                  mock.patch.object(after_merge_gate, "complete_gate", return_value=False)):
                self.assertEqual(after_merge_gate.run_gate(record_path), 0)

            lines = Path(record["log"]).read_text().splitlines()
            self.assertIn("package initial owner:123 package-assignment.json package-route 123.25", lines)
            self.assertIn("merge initial owner:123 - - -", lines)
            self.assertIn("merge --filter owner:123 - - -", lines)

    def test_package_tests_prepare_one_joined_verify_call(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            verify = str(root / "verify.sh")
            record_path = root / "bump-gate.json"
            record = urgent_record(root)
            record["merge_tests"] = []
            record["paths"] = ["crates/alpha/src/lib.rs", "crates/beta/src/lib.rs"]
            _ = (root / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/*"]\n')
            for name in ("alpha", "beta"):
                package = root / "crates" / name
                (package / "src").mkdir(parents=True)
                _ = (package / "Cargo.toml").write_text(f'[package]\nname = "{name}"\nversion = "0.1.0"\n')
                (package / "src/lib.rs").touch()

            command = ["bash", verify, "test", "alpha,beta"]
            rows = "verify.sh: step result: test alpha exit=0\nverify.sh: step result: test beta exit=0\n"
            checkpoint_gate.save_record(record_path, record)
            with (mock.patch.dict(os.environ, {"MERGE_CHECKPOINT_VERIFY": verify}),
                  mock.patch.object(copies, "requested_source", return_value=nullcontext(root)),
                  mock.patch.object(copies, "command_tree", return_value=nullcontext(root)) as tree,
                  mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(command, 0, "", rows)) as run,
                  mock.patch.object(after_merge_gate, "complete_gate")):
                self.assertEqual(after_merge_gate.run_gate(record_path), 0)

            tree.assert_called_once_with("owner", root, copies.CommittedSource("HEAD"), command, step="integrate")
            run.assert_called_once_with(command, cwd=root, capture_output=True, text=True, check=False, pass_fds=())
            self.assertIn(rows, Path(record["log"]).read_text())

    def test_after_merge_gate_prepares_its_copy_for_the_gate(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            record_path = root / "bump-gate.json"
            with (mock.patch.object(copies, "requested_source", return_value=nullcontext(root)),
                  mock.patch.object(copies, "command_tree", return_value=nullcontext(root)) as tree,
                  mock.patch.object(after_merge_gate, "run_checkpoint_test_steps", return_value="passed") as test_steps,
                  mock.patch.object(after_merge_gate, "complete_gate") as complete):
                checkpoint_gate.save_record(record_path, urgent_record(root))
                self.assertEqual(after_merge_gate.run_gate(record_path), 0)
                tree.assert_called_once_with("owner", root, copies.CommittedSource("HEAD"), GATE, step="integrate")
                test_steps.assert_called_once()
                self.assertEqual(test_steps.call_args.args[2], (("env", f"{checkpoint_gate.MAIN_GATE_ENV}=1", *GATE),))
                complete.assert_called_once()

    def test_a_green_gate_releases_the_holds_of_its_red_fix(self) -> None:
        """linus, Dec 13 (List 2467): the green gate of a red fix frees the rows held on its item."""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            record_path = root / "bump-gate.json"
            for saved, destination in ((True, "different"), (True, ""), (False, "different")):
                with (self.subTest(saved=saved, destination=destination),
                      mock.patch.object(copies, "requested_source", return_value=nullcontext(root)),
                      mock.patch.object(copies, "command_tree", return_value=nullcontext(root)),
                      mock.patch.object(after_merge_gate, "run_checkpoint_test_steps", return_value="passed"),
                      mock.patch.object(after_merge_gate, "complete_gate", return_value=saved),
                      mock.patch.object(land_queue, "release_red_fix_holds", return_value="L7") as release):
                    record = urgent_record(root)
                    if destination:
                        record["destination"] = destination
                    checkpoint_gate.save_record(record_path, record)
                    self.assertEqual(after_merge_gate.run_gate(record_path), 0)
                    expected = mock.call(destination or "production", "checkpoint")
                    self.assertEqual(release.call_args_list, [expected] if saved else [])

    def test_after_merge_gate_with_an_invalid_registry_records_and_sends_blocked(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            record_path = root / "bump-gate.json"
            checkpoint_gate.save_record(record_path, urgent_record(root))
            _ = write_config_fixture(root / "build_targets.conf",
                "targets=mac-linux,natedev\nkind.natedev=invalid\n")
            members = {
                "owner": SimpleNamespace(name="showrunner", id="owner-id"),
                "unit": SimpleNamespace(name="unit", id="unit-id"),
            }
            with (mock.patch.dict(os.environ, {"CONF_DIR": str(root)}),
                  mock.patch.object(build_folders, "repo_word", return_value="claude"),
                  mock.patch.object(copies, "requested_source", return_value=nullcontext(root)),
                  mock.patch.object(copies, "command_tree") as tree,
                  mock.patch.object(after_merge_gate, "run_checkpoint_test_steps") as tests,
                  mock.patch.object(staff, "snapshot", return_value=SimpleNamespace(rows_by_id=members)),
                  mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as send):
                self.assertEqual(after_merge_gate.run_gate(record_path), 1)
            tree.assert_not_called()
            tests.assert_not_called()
            record = checkpoint_gate.read_record(record_path)
            self.assertEqual(record["result"], "blocked")
            self.assertIn("kind.natedev", record["detail"])
            self.assertEqual(record["delivered_to"], ["unit", "showrunner"])
            notices = [cast(list[str], call.args[0]) for call in send.call_args_list]
            self.assertEqual([argv[argv.index("--to") + 1] for argv in notices],
                             ["staff:unit-id", "staff:owner-id"])
            for argv in notices:
                notice = argv[argv.index("--text") + 1]
                self.assertIn("After-merge gate blocked: unit; tip tip; test:", notice)
                self.assertIn("kind.natedev", notice)


class RetryPlacementTests(unittest.TestCase):
    """List 2467: a after-merge gate that ran no tests because placement failed can run once more."""

    def blocked_record(self, root: Path, detail: str) -> Path:
        record = urgent_record(root)
        record.update(result="blocked", detail=f"test: merge test 1 {detail}. Gate status 79. Log x",
                      delivered_to=["unit", "showrunner"], pid=7, proc_start="1")
        path = root / "bump-gate.json"
        checkpoint_gate.save_record(path, record)
        return path

    def retry(self, path: Path) -> tuple[int, mock.MagicMock]:
        from scripts.production import merge_checkpoint

        item = copies.submitted_item("L2467")
        with (mock.patch.object(merge_checkpoint, "resolved_job_item", return_value=item),
              mock.patch.object(merge_checkpoint, "launch_gate", return_value="") as launch):
            return after_merge_gate.retry_placement(path), launch

    def test_a_placement_fault_starts_the_gate_once_more_in_a_new_scope(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = self.blocked_record(root, checkpoint_gate.PLACEMENT_FAULT)
            code, launch = self.retry(path)
            self.assertEqual(code, 0)
            launch.assert_called_once()
            launched_path, record, merge_head, checkout, environment = cast(
                tuple[Path, checkpoint_gate.AfterMergeGateRecord, str, Path, dict[str, str]], launch.call_args.args)
            self.assertEqual((launched_path, merge_head, checkout), (path, "tip", root))
            self.assertEqual((record["result"], record["detail"], record["delivered_to"], record["pid"],
                              record.get("placement_retry")), ("pending", "", [], 0, True))
            for key, value in copies.item_environment(copies.submitted_item("L2467")).items():
                self.assertEqual(environment[key], value)

    def test_a_second_placement_fault_starts_no_run(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = self.blocked_record(root, checkpoint_gate.PLACEMENT_FAULT)
            record = checkpoint_gate.read_record(path)
            record["placement_retry"] = True
            checkpoint_gate.save_record(path, record)
            code, launch = self.retry(path)
            self.assertEqual(code, 2)
            launch.assert_not_called()
            self.assertEqual(checkpoint_gate.read_record(path)["result"], "blocked")

    def run_failed_gate(self, root: Path, error: Exception, *, at_tests: bool) -> Path:
        """Run an after-merge gate that raises error in copy preparation, or in its test steps when at_tests is True."""
        path = root / "bump-gate.json"
        checkpoint_gate.save_record(path, urgent_record(root))
        steps = mock.Mock(side_effect=error) if at_tests else mock.Mock(return_value="passed")
        tree = mock.Mock(return_value=nullcontext(root)) if at_tests else mock.Mock(side_effect=error)
        with (mock.patch.object(copies, "requested_source", return_value=nullcontext(root)),
              mock.patch.object(copies, "command_tree", tree),
              mock.patch.object(after_merge_gate, "run_checkpoint_test_steps", steps),
              mock.patch.object(checkpoint_gate, "send_result")):
            self.assertEqual(after_merge_gate.run_gate(path), 1)
        return path

    def test_an_admission_prepare_failure_runs_once_more_and_only_once(self) -> None:
        # L2915: the cargo-liner gate of 7783a78e1d failed before its first test step and was kept as a red.
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            error = copies.CopyError("the first verify step could not prepare its admission request")
            path = self.run_failed_gate(root, error, at_tests=False)
            record = checkpoint_gate.read_record(path)
            self.assertEqual((record["result"], record.get("tests_started")), ("blocked", False))
            self.assertEqual(record["detail"],
                             "gate failed before completion: the first verify step could not prepare its admission request")
            code, launch = self.retry(path)
            self.assertEqual(code, 0)
            launch.assert_called_once()
            # launch_gate saves the record it starts; the mock does not, so read the record from the call.
            again = cast(checkpoint_gate.AfterMergeGateRecord, launch.call_args.args[1])
            self.assertEqual((again["result"], again.get("placement_retry"), "tests_started" in again),
                             ("pending", True, False))
            again.update(result="blocked", detail=record["detail"], tests_started=False)
            checkpoint_gate.save_record(path, again)
            code, launch = self.retry(path)
            self.assertEqual(code, 2)
            launch.assert_not_called()

    def test_a_failure_in_the_test_steps_stays_red(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            for error in (checkpoint_gate.Stop("test", "failed", "merge test 1 red", "fix it"), OSError("test step")):
                with self.subTest(error=error):
                    path = self.run_failed_gate(root, error, at_tests=True)
                    record = checkpoint_gate.read_record(path)
                    self.assertEqual((record["result"], record.get("tests_started")), ("red", True))
                    code, launch = self.retry(path)
                    self.assertEqual(code, 2)
                    launch.assert_not_called()

    def test_an_older_red_runs_once_more_only_when_its_log_shows_no_test_step(self) -> None:
        # A record from before tests_started has no flag; the log that the gate wrote is the proof.
        detail = "gate failed before completion: the first verify step could not prepare its admission request"
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name, log, started in (("no test step", f"nix_env: blocked\n{detail}\n", True),
                                       ("a test step ended", f"merge_test_1_EXIT=1\n{detail}\n", False),
                                       ("no log", None, False)):
                with self.subTest(log=name):
                    record = urgent_record(root)
                    record.update(result="red", detail=detail, pid=7, proc_start="1")
                    path = root / "bump-gate.json"
                    checkpoint_gate.save_record(path, record)
                    gate_log = Path(record["log"])
                    if log is None:
                        gate_log.unlink(missing_ok=True)
                    else:
                        _ = gate_log.write_text(log)
                    code, launch = self.retry(path)
                    self.assertEqual(code, 0 if started else 2)
                    self.assertEqual(launch.call_count, 1 if started else 0)

    def test_a_gate_with_a_test_result_starts_no_run(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            cases: tuple[tuple[Literal["blocked", "red", "green"], str], ...] = (
                ("blocked", "could not start"), ("red", checkpoint_gate.PLACEMENT_FAULT),
                ("green", checkpoint_gate.PLACEMENT_FAULT))
            for result, detail in cases:
                with self.subTest(result=result):
                    path = self.blocked_record(root, detail)
                    record = checkpoint_gate.read_record(path)
                    record["result"] = result
                    checkpoint_gate.save_record(path, record)
                    code, launch = self.retry(path)
                    self.assertEqual(code, 2)
                    launch.assert_not_called()
                    self.assertEqual(checkpoint_gate.read_record(path)["result"], result)
