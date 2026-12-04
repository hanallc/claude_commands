"""Test nightly notices and retries of the first notice for a red test on main."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext, redirect_stdout
from http.client import HTTPMessage
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import cast, final, override
import unittest
from unittest import mock
from urllib import request
from urllib.error import URLError

from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import send_budget
from scripts.notify import push_texts, review
from scripts.production import gate, nightly_run, showrunners


@final
class GateEntryTests(unittest.TestCase):
    def test_nightly_entry_consumes_the_checkpoint_marker_before_launch(self) -> None:
        command = [sys.executable, "-c", f"import os; print(os.getenv({gate.CHECKPOINT_GATE_ENV!r}, 'absent'))"]

        def launch(_args: gate.GateArguments) -> int:
            child = subprocess.run(command, capture_output=True, text=True, check=True)
            self.assertEqual(child.stdout, "absent\n")
            return 0

        with (mock.patch.dict(os.environ, {gate.CHECKPOINT_GATE_ENV: "1"}),
              mock.patch.object(gate, "launch_nightly", side_effect=launch) as start):
            self.assertEqual(gate.main(["--nightly", "--merge-branch", "main", "--production", "fixture"]), 0)
            start.assert_called_once()

    def test_gate_dispatcher_leaves_the_checkpoint_marker_for_main(self) -> None:
        args = gate.GateArguments(tests_only=True)
        with (mock.patch.dict(os.environ, {gate.CHECKPOINT_GATE_ENV: "1"}),
              mock.patch.object(gate, "gate_suite_target", return_value=nullcontext("natedev")),
              mock.patch.object(gate, "run_tests_only", return_value=0) as run):
            self.assertEqual(gate.run_gate_command(args, "natedev"), 0)
            self.assertEqual(os.environ.get(gate.CHECKPOINT_GATE_ENV), "1")
            run.assert_called_once_with(args, gate.SuiteMode.GATE, "natedev")


@final
class NightlyHerdrNoticeTests(unittest.TestCase):
    root: Path = Path()
    clone: Path = Path()
    rules = b'id = "claude"\nversion = "1"\n'
    args = gate.GateArguments(merge_branch="main", nightly_copy_commit="commit")

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.runner = mock.Mock()
        self.download = mock.Mock()
        self.push = mock.Mock()
        self.output = io.StringIO()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clone = self.root / "clone"
        manifest = self.clone / "scripts/herdr/saved_detection_rules"
        manifest.parent.mkdir(parents=True)
        _ = manifest.write_bytes(self.rules)
        self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(self.root), "USER_ZONE": "UTC"}))
        _ = write_config_fixture(self.root / "gate.conf")
        _ = self.enterContext(mock.patch.object(gate, "checked_git", side_effect=["commit", "tree"]))
        _ = self.enterContext(mock.patch.object(gate, "nightly_owner", return_value="fixture"))
        _ = self.enterContext(mock.patch.object(gate, "checked_gate_target", return_value="natedev"))
        _ = self.enterContext(mock.patch.object(gate, "gate_suite_target", return_value=nullcontext("natedev")))
        _ = self.enterContext(mock.patch.object(gate, "gate_state_dir", return_value=self.root / "state"))
        _ = self.enterContext(mock.patch.object(gate, "record_main_red"))
        _ = self.enterContext(mock.patch.object(gate, "_sweep_nightly_build_folders"))
        _ = self.enterContext(mock.patch.object(gate, "run_gate_suites", self.runner))
        _ = self.enterContext(mock.patch("urllib.request.urlopen", self.download))
        _ = self.enterContext(mock.patch.object(nightly_run, "send_push", self.push))
        _ = self.enterContext(redirect_stdout(self.output))

    def green(self) -> None:
        self.runner.return_value = gate.GateRun((gate.GateJobResult("fixture", "test_pass.py", 0, 0, ""),), 0, 0)
        self.assertEqual(gate.nightly(self.args, self.clone), 0)
        self.download.assert_called_once()
        self.push.assert_called_once()

    def push_title(self) -> str:
        _, template, values = cast(tuple[str, str, Callable[[], dict[str, str]]], self.push.call_args.args)
        return push_texts.render(template, **values()).title

    def test_nightly_omits_the_notice_when_herdr_rules_match(self) -> None:
        self.download.return_value = io.BytesIO(self.rules)
        self.green()
        self.assertNotIn("Nightly notice:", self.output.getvalue())
        self.assertEqual(self.push_title(), "Nightly check passed")

    def test_nightly_sends_the_herdr_difference_in_the_result(self) -> None:
        self.download.return_value = io.BytesIO(self.rules.replace(b'"1"', b'"2"'))
        self.green()
        self.assertIn("Nightly notice: Herdr detection rules differ", self.output.getvalue())
        self.assertEqual(self.push_title(), "Nightly check passed. Herdr rules changed.")

    def test_nightly_sends_the_download_failure_in_the_result(self) -> None:
        self.download.side_effect = URLError("fixture offline")
        self.green()
        self.assertIn("Nightly notice: could not download the Herdr detection rules", self.output.getvalue())
        self.assertEqual(self.push_title(), "Nightly check passed. Herdr download failed.")

    def test_nightly_keeps_its_verdict_with_a_malformed_herdr_redirect(self) -> None:
        headers = HTTPMessage()
        headers["Location"] = "http://["
        redirect = request.HTTPRedirectHandler()

        def malformed_redirect(url: str, *, timeout: int):
            del timeout
            return redirect.http_error_302(request.Request(url), io.BytesIO(), 302, "fixture redirect", headers)

        self.download.side_effect = malformed_redirect
        self.green()
        self.assertIn("Invalid IPv6 URL", self.output.getvalue())

    def test_red_nightly_saves_the_herdr_notice_for_its_assignment_push(self) -> None:
        self.runner.return_value = gate.GateRun((gate.GateJobResult("fixture", "test_fail.py", 1, 0, ""),), 0, 0)
        self.download.return_value = io.BytesIO(self.rules.replace(b'"1"', b'"2"'))
        with (mock.patch.object(gate, "_notify_nightly_type_authors", return_value=gate.NightlyTypeNotices(())),
              mock.patch.object(gate, "nightly_owner_name", return_value="fixture"),
              mock.patch.object(showrunners, "tell", return_value="fixture offline") as tell):
            self.assertEqual(gate.nightly(self.args, self.clone), 1)
        self.assertIn("Herdr rules changed.", cast(str, tell.call_args.args[2]))
        path, = (self.root / "state/nightly-red").glob("*.json")
        result = gate.read_nightly_red(path)
        with (mock.patch.object(review, "user_send_seconds", return_value=30),
              mock.patch.object(send_budget, "user_seconds", return_value=30),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="SENT: fixture\n")) as send):
            self.assertTrue(gate.send_nightly_red(path.parent, result, gate.NightlyFixAssigned("fixture", result.finished)))
        command = cast(list[str], send.call_args.args[0])
        self.assertIn("outcome=failed. Herdr rules changed.", command)


@final
class MainRedNoticeTests(unittest.TestCase):
    root: Path = Path()
    item = gate.MainRunRed("fixture/test_red.py", "builds", "Fixture change.", ("AssertionError: red",))
    run_result = gate.GateRun((gate.GateJobResult("fixture", "test_red.py", 1, 0, ""),), 0, 0)

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.output = io.StringIO()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        main = gate.MainRun("commit", "", "tree", (), (self.item,))
        self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(self.root)}))
        _ = write_config_fixture(self.root / "gate.conf", "nightly_assign_minutes=30\n")
        _ = self.enterContext(mock.patch.object(gate, "gate_state_dir", return_value=self.root))
        _ = self.enterContext(mock.patch.object(gate, "git", return_value=subprocess.CompletedProcess([], 0, stdout="commit\n")))
        _ = self.enterContext(mock.patch.object(gate, "checked_git", return_value=main.commit))
        _ = self.enterContext(mock.patch.object(gate, "_main_run", return_value=main))
        _ = self.enterContext(mock.patch.object(showrunners, "current_address", return_value="uds:/fixture/showrunner"))
        _ = self.enterContext(redirect_stdout(self.output))

    def record_main_run(self) -> Path:
        gate.record_main_red(self.root, self.run_result, kind=gate.MainRedRunKind.MAIN)
        path, = (self.root / "main-red").glob("*.json")
        return path

    def test_an_unsent_first_notice_retries_before_the_assignment_window(self) -> None:
        for trigger in ("another main run", "upkeep"):
            with (self.subTest(trigger=trigger), mock.patch.object(subprocess, "run", side_effect=[
                subprocess.CompletedProcess([], 3, stdout="FAILED: fixture offline\n", stderr=""),
                subprocess.CompletedProcess([], 0, stdout="SENT: fixture\n", stderr=""),
            ]) as tell):
                path = self.record_main_run()
                first_record = gate.read_main_red(path)
                tell.assert_called_once()

                if trigger == "another main run":
                    _ = self.record_main_run()
                else:
                    self.assertEqual(gate.check_nightly_assignments(), 0)
                self.assertEqual(tell.call_count, 2)
                self.assertEqual(tell.call_args_list[0], tell.call_args_list[1])
                failed = "could not tell builds: stdout: FAILED: fixture offline"
                self.assertEqual(first_record.notice, gate.MainRedNoticeNeedsDelivery(self.item.change, failed))
                self.assertEqual(gate.read_main_red(path).notice, gate.MainRedNoticeAccepted(failed))
                self.assertIn("Main red notice: told builds", self.output.getvalue())
                self.assertEqual(gate.check_nightly_assignments(), 0)
                _ = self.record_main_run()
                self.assertEqual(tell.call_count, 2)
                path.unlink()

    def test_a_send_survives_a_failed_acceptance_save_without_a_second_delivery(self) -> None:
        deliveries: list[str] = []

        def send(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            key = command[command.index("--key") + 1]
            if "--once-per-key" in command and key in deliveries:
                return subprocess.CompletedProcess(command, 0, stdout="SKIPPED: the earlier copy has durable acceptance\n")
            deliveries.append(key)
            return subprocess.CompletedProcess(command, 0, stdout="SENT: fixture\n")

        save = gate.save_main_red

        def fail_save(directory: Path, result: gate.MainRedResult) -> None:
            if deliveries:
                raise OSError("fixture could not save acceptance")
            save(directory, result)

        with mock.patch.object(subprocess, "run", side_effect=send) as sender:
            with mock.patch.object(gate, "save_main_red", side_effect=fail_save):
                path = self.record_main_run()
            first_record = gate.read_main_red(path)
            self.assertEqual(first_record.notice, gate.MainRedNoticeNeedsDelivery(self.item.change))
            self.assertIn("fixture could not save acceptance", self.output.getvalue())
            self.assertEqual(gate.check_nightly_assignments(), 0)
            self.assertEqual(sender.call_count, 2)
            self.assertEqual(deliveries, [f"main-red:{first_record.tree[:12]}:{first_record.module}"])
            self.assertEqual(gate.read_main_red(path).notice, gate.MainRedNoticeAccepted("told builds"))

    def test_main_red_reads_legacy_and_previous_notice_records(self) -> None:
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="SENT: fixture\n")):
            path = self.record_main_run()
        record = cast(dict[str, object], json.loads(path.read_text()))
        del record["notice"]
        _ = path.write_text(json.dumps(record))
        self.assertEqual(type(gate.read_main_red(path).notice).__name__, "MainRedNoticeLegacy")
        for old, expected in (
            (None, gate.MainRedNoticeLegacy()),
            ({"change": self.item.change, "first_outcome": "pending", "accepted": False},
             gate.MainRedNoticeNeedsDelivery(self.item.change)),
            ({"change": self.item.change, "first_outcome": "fixture offline", "accepted": False},
             gate.MainRedNoticeNeedsDelivery(self.item.change, "fixture offline")),
            ({"change": self.item.change, "first_outcome": "fixture offline", "accepted": True},
             gate.MainRedNoticeAccepted("fixture offline")),
        ):
            with self.subTest(old=old):
                _ = path.write_text(json.dumps({**record, "notice": old}))
                parsed = gate.read_main_red(path)
                self.assertEqual(parsed.notice, expected)
                gate.save_main_red(path.parent, parsed)
                self.assertEqual(gate.read_main_red(path), parsed)
