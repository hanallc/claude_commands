"""Exercise the plan writer with a saved job and real plan files."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import cast, override
from unittest import mock
from uuid import uuid4

from scripts.astra import astra_work
from scripts.lib import file_lock
from scripts.production import plan_write, staff


class PlanWriteTests(unittest.TestCase):
    def test_codex_approves_plan_tools(self) -> None:
        self.assertIn('default_tools_approval_mode="approve"', plan_write.codex_config(Path("job")))

    def test_only_an_active_designer_can_write_listed_plans(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        folder = root / "job"
        plan = root / "plan.md"
        new = root / "new.md"
        other = root / "other.md"
        link = root / "link.md"
        linked_parent = root / "link"
        hard_link = root / "hard.md"
        _ = plan.write_text("Start\r\nrepeat repeat\r\n")
        plan.chmod(0o640)
        _ = other.write_text("Keep this.")
        link.symlink_to(other)
        linked_parent.symlink_to(root, target_is_directory=True)
        hard_link.hardlink_to(other)
        paths = (plan, new, link, linked_parent / other.name, hard_link)
        brief = astra_work.DocumentBrief("caller", "request", "designer", "", str(root),
                                        "Edit the plan.", (), tuple(map(str, paths)))
        job = astra_work.reserve_document_job(folder, brief, astra_work.JobProfile("codex", "fixture", "high", "", "codex1"))
        for path, old, expected in (
            (plan, "Start", "Wrote 23 bytes."),
            (plan, "missing", "no match"),
            (plan, "repeat", "more than one match"),
            (plan, "", "empty"),
            (new, None, "Wrote 4 bytes."),
            (other, None, "saved plan list"),
            (link, None, "symbolic links"),
            (linked_parent / other.name, None, "symbolic links"),
            (hard_link, None, "one link"),
            (plan, None, "finished"),
        ):
            with self.subTest(path=path, old=old):
                if path == plan and old is None:
                    outcome = astra_work.DocumentJobOutcome("completed", "Done", "notice")
                    astra_work.write_document_job(folder, replace(job, outcome=outcome))
                arguments = {"text": "Plan"} if old is None else {"old_text": old, "new_text": "Début"}
                params = {"name": "write_plan" if old is None else "edit_plan",
                          "arguments": {"path": str(path), **arguments}}
                reply = plan_write.answer(folder, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
                assert reply is not None
                result = cast(dict[str, object], reply["result"])
                message = cast(list[dict[str, str]], result["content"])[0]["text"]
                self.assertIn(expected, message)
                if expected.startswith("Wrote"):
                    self.assertFalse(result["isError"])
                else:
                    self.assertTrue(result["isError"])
                    self.assertIn(str(path), message)
                self.assertEqual(plan.read_bytes(), "Début\r\nrepeat repeat\r\n".encode())
                self.assertEqual(plan.stat().st_mode & 0o777, 0o640)
                self.assertEqual(other.read_text(), "Keep this.")
        self.assertEqual(new.read_text(), "Plan")


class MessageTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.folder: Path = Path()
        self.record: mock.Mock = mock.Mock()
        self.send: mock.Mock = mock.Mock()
        self.caller: staff.StaffRow = self.member("producer", "caller")
        self.target: staff.StaffRow = self.member("test_unit", "desk")
        brief = astra_work.DocumentBrief(self.caller.id, "request", "designer", "", str(self.folder),
                                         "Edit the plan.", (), ())
        profile = astra_work.JobProfile("codex", "fixture", "high", "", "codex1")
        job = astra_work.DocumentJob(astra_work.document_job_id(brief.caller, brief.request_id), brief, profile)
        launch = astra_work.JobLaunchProved("host", "start", "session", "home", "native", "pane", "term", "store", 1)
        self.job: astra_work.DocumentJob = replace(job, launch=launch)

    @override
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        astra_work.write_document_job(self.folder, self.job)
        self.record.return_value = staff.StaffSnapshot((self.caller, self.target))
        self.send.return_value = subprocess.CompletedProcess([], 0, "SENT: socket\nextra line\n", "")
        _ = self.enterContext(mock.patch.object(staff, "snapshot", self.record))
        _ = self.enterContext(mock.patch.object(subprocess, "run", self.send))

    @staticmethod
    def member(kind: staff.Kind, name: str) -> staff.StaffRow:
        identity = staff.StaffId(str(uuid4()))
        return staff.StaffRow(identity, kind, name, staff.StaffRoot(), current_session=identity)

    def tools(self) -> dict[str, dict[str, object]]:
        reply = plan_write.answer(self.folder, {"id": 1, "method": "tools/list"})
        assert reply is not None
        result = cast(dict[str, list[dict[str, object]]], reply["result"])
        return {str(tool["name"]): tool for tool in result["tools"]}

    def message(self, recipient: str = "desk", *, error: bool = True, **options: object) -> str:
        result = plan_write.call(self.folder, "send_message", {"to": recipient, "text": "Hello", **options})
        content = cast(list[dict[str, str]], result["content"])[0]["text"]
        self.assertEqual(result["isError"], error, content)
        return content

    def test_only_producer_reviewers_can_write_the_saved_paths(self) -> None:
        plan = self.folder.resolve() / "review.md"
        link = plan.with_name("link")
        link.symlink_to(plan)
        brief = replace(self.job.brief, role="reviewer", plan_paths=(str(plan), str(link)))
        job = replace(self.job, brief=brief)
        astra_work.write_document_job(self.folder, job)

        def write(path: Path) -> dict[str, object]:
            return plan_write.call(self.folder, "write_plan", {"path": str(path), "text": "Draft"})

        self.assertFalse(write(plan)["isError"])
        self.assertFalse(plan_write.call(self.folder, "edit_plan", {
            "path": str(plan), "old_text": "Draft", "new_text": "Review"})["isError"])
        self.assertTrue(write(plan.with_name("other"))["isError"])
        self.assertTrue(write(link)["isError"])
        for kind in ("unit", "showrunner", "test_unit", "test_showrunner"):
            self.record.return_value = staff.StaffSnapshot((replace(self.caller, kind=kind),))
            self.assertTrue(write(plan)["isError"])
        self.record.return_value = staff.StaffSnapshot((self.caller,))
        outcome = astra_work.DocumentJobOutcome("completed", "Done", "notice")
        astra_work.write_document_job(self.folder, replace(job, outcome=outcome))
        self.assertTrue(write(plan)["isError"])
        self.assertEqual(plan.read_text(), "Review")

    def test_producer_sends_as_the_saved_job_without_the_job_lock(self) -> None:
        def deliver(command: list[str], *, env: dict[str, str], **options: object) -> subprocess.CompletedProcess[str]:
            with file_lock.exclusive(self.folder / "document-job.lock", wait=False) as lock:
                self.assertEqual(lock, file_lock.LockResult.ACQUIRED)
            self.assertEqual(env["CODEX_THREAD_ID"], "native")
            self.assertNotIn("CLAUDE_CODE_SESSION_ID", env)
            self.assertTrue(options["capture_output"])
            return subprocess.CompletedProcess(command, 0, "SENT: socket\nextra line\n", "")

        self.send.side_effect = deliver
        scripts = Path(__file__).resolve().parents[1]
        command = [str(scripts / "lib/py"), str(scripts / "message/send.py"), "--to", self.target.id,
                   "--recipient-kind", self.target.kind, "--from", self.job.name, "--text", "Hello"]
        with mock.patch.dict(os.environ, CODEX_THREAD_ID="parent", CLAUDE_CODE_SESSION_ID="parent"):
            self.assertEqual(self.message(error=False), "SENT: socket")
            self.assertEqual(self.send.call_args.args[0], command)
            self.assertEqual(self.message(self.target.id, error=False, urgent=True), "SENT: socket")
            self.assertEqual(self.send.call_args.args[0], [*command, "--urgent"])
        self.assertEqual(self.send.call_count, 2)

    def test_test_producer_gets_the_message_schema_and_can_send(self) -> None:
        self.record.return_value = staff.StaffSnapshot((replace(self.caller, kind="test_producer"), self.target))
        self.assertEqual(self.tools()["send_message"]["inputSchema"], {
            "type": "object", "properties": {"to": {"type": "string"}, "text": {"type": "string"},
                                             "urgent": {"type": "boolean", "default": False}},
            "required": ["to", "text"], "additionalProperties": False})
        self.assertEqual(self.message(error=False), "SENT: socket")

    def test_other_callers_keep_only_plan_tools(self) -> None:
        for kind in ("unit", "showrunner", "test_unit", "test_showrunner"):
            with self.subTest(kind=kind):
                self.record.return_value = staff.StaffSnapshot((replace(self.caller, kind=kind), self.target))
                self.assertEqual(set(self.tools()), {"edit_plan", "write_plan"})
                self.assertIn("producer", self.message())
        self.send.assert_not_called()

    def test_only_current_names_and_staff_ids_select_recipients(self) -> None:
        former = replace(self.target, worktree=staff.RemovedWorktree("mac", self.folder))
        current = self.member("showrunner", former.name)
        self.record.return_value = staff.StaffSnapshot((self.caller, former, current))
        self.assertIn("unknown", self.message(former.id).lower())
        self.assertEqual(self.message(current.name, error=False), "SENT: socket")
        self.assertEqual(self.send.call_args.args[0][3], current.id)
        self.assertEqual(self.message(self.caller.id, error=False), "SENT: socket")

    def test_refuse_invalid_recipients(self) -> None:
        self.record.return_value = staff.StaffSnapshot((self.caller, self.target, self.member("worker", "helper"),
                                                       self.member("unit", "same"), self.member("producer", "same")))
        for name, reason in (("user", "user"), ("worker:id/name", "reserved"), ("SESSION:id", "reserved"),
                             ("staff:id", "reserved"), ("uds:/path", "reserved"), ("codex:id", "reserved"),
                             ("helper", "worker"), ("absent", "unknown"), ("same", "ambiguous")):
            with self.subTest(name=name):
                self.assertIn(reason, self.message(name).lower())
        self.send.assert_not_called()

    def test_refuse_finished_and_non_codex_jobs(self) -> None:
        outcome = astra_work.DocumentJobOutcome("completed", "Done", "notice")
        for job, reason in ((replace(self.job, outcome=outcome), "finished"),
                            (replace(self.job, profile=replace(self.job.profile, family="claude")), "Codex")):
            with self.subTest(reason=reason):
                astra_work.write_document_job(self.folder, job)
                self.assertNotIn("send_message", self.tools())
                message = self.message()
                self.assertIn(reason, message)
                self.assertNotIn("path", message)
        self.send.assert_not_called()

    def test_refuse_missing_native_id_and_invalid_urgency(self) -> None:
        with self.subTest(field="urgent"):
            self.assertIn("boolean", self.message(urgent="false"))
        astra_work.write_document_job(self.folder, replace(self.job, launch=astra_work.JobLaunchNotStarted()))
        self.assertIn("native ID", self.message())
        self.send.assert_not_called()

    def test_return_send_failure_as_a_tool_error(self) -> None:
        self.send.return_value = subprocess.CompletedProcess([], 2, "", "REFUSED: unavailable\nextra line\n")
        self.assertEqual(self.message(), "REFUSED: unavailable")
        self.send.side_effect = OSError("sender missing")
        self.assertIn("sender missing", self.message())
