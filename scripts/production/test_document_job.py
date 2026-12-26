"""Exercise document job launch, recovery, and receipts."""
from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Literal, cast
from unittest.mock import Mock, patch
from uuid import uuid4

from scripts.astra import astra_work, host_diagnostics
from scripts.accounts import accounts, pane_moves, role_map
from scripts.agents import member_launch, remote, stop_results, stop_resume
from scripts.direct import assign
from scripts.herdr import pane_reader, herdr, turn_end, worker_panes
from scripts.hooks import codex_hooks
from scripts.lib import models_registry, process_start, unit_runs
from scripts.lib.agent_program import resolve_program
from scripts.lib.script_envelope import script_prompt
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import session_records
from scripts.production import document_job, hold_registry, plan_write, staff, worker_admission
from scripts.production.document_callers import SessionAddress, SessionCaller, StaffCaller
from scripts.production.cli_fixture import invoke_cli
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id, fixture_worker
from scripts.usage import collect
from scripts.usage.collect_test_support import CollectorFixture
from scripts.whoami import quota_state
from scripts.whoami.note_file import NumberedAccountLabel

def launched_job(folder: Path, _caller: staff.DocumentJobCaller) -> astra_work.DocumentJob:
    """Record a launch with no native client."""
    job = astra_work.read_document_job(folder)
    if isinstance(job.outcome, astra_work.JobStillRunning):
        job = replace(job, launch=astra_work.JobLaunchUnproved(remote.local_machine(), datetime.now(timezone.utc).isoformat(),
                                                              "fixture-herdr", str(folder)))
        astra_work.write_document_job(folder, job)
    return job


class DocumentJobCleanupTests(StaffTestCase):
    def test_verified_document_job_caller_is_a_staff_row_or_a_native_session(self) -> None:
        producer = fixture_member("producer", name="job-producer")
        showrunner = fixture_member("showrunner", name="job-showrunner")
        unit = fixture_member("unit", name="job-unit", parent=showrunner.id)
        worker = fixture_worker("job-worker", unit.id)
        current = staff.update_current_session(unit.current_session, staff.native_id(fixture_runtime_id("next-unit")))
        record = staff.snapshot()
        for caller in (producer, showrunner, current):
            with self.subTest(kind=caller.kind):
                self.assertEqual(document_job.verified_document_job_caller(record, caller.current_session), caller)
        families: tuple[tuple[staff.NativeFamily, bool], ...] = (("claude", False), ("codex", True))
        test_worker = fixture_worker("i1716-job-worker", fixture_member("test_showrunner", name="i1716-job-showrunner").id)
        others: tuple[tuple[staff.StaffRow, staff.Kind], ...] = (
            (unit, "session"), (worker, "session"), (test_worker, "test_worker"))
        for other, kind in others:
            for family, codex in families:
                with (self.subTest(name=other.name, family=family),
                      patch.dict(os.environ, {"CODEX_THREAD_ID": other.current_session if codex else ""})):
                    caller = document_job.verified_document_job_caller(staff.snapshot(), other.current_session)
                    self.assertEqual(caller, SessionCaller(SessionAddress(family, other.current_session), kind))
                    self.assertEqual(caller.id, other.current_session)
        with self.assertRaises(worker_admission.AdmissionRefused):
            _ = document_job.verified_document_job_caller(record, "")

    def test_document_job_caller_kind_admits_live_callers_and_keeps_their_job_rows_live(self) -> None:
        showrunner = fixture_member("showrunner", name="document-cutover-showrunner")
        director = fixture_member("unit", name="document-cutover-director", parent=showrunner.id)
        producer = fixture_member("producer", name="document-cutover-producer")
        test_caller = fixture_member("test_showrunner", name="i1716-document-cutover-showrunner")
        ordinary_worker = fixture_worker("document-cutover-worker", director.id)
        test_worker = fixture_worker("i1716-document-cutover-worker", test_caller.id)
        started = datetime.now(timezone.utc)
        proof = staff.NativeOwnerStart("codex", "natedev", started)
        home = self.root / "native"
        home.mkdir()

        for caller in (producer, showrunner, director, test_caller, ordinary_worker, test_worker):
            with self.subTest(caller=caller.kind):
                brief = astra_work.DocumentBrief(caller.id, "review", "reviewer", "", str(self.root),
                                                 "Review the plan.", (), ())
                job_id = astra_work.document_job_id(caller.id, brief.request_id)
                folder = astra_work.job_folder(job_id)
                native = staff.native_id(fixture_runtime_id(f"job-{job_id}"))
                admitted = caller in (test_caller, producer, showrunner, director)
                if not admitted:
                    with self.assertRaises(staff.StaffRefused):
                        _ = staff.reserve_document_job_host(caller, job_id, brief.digest, "natedev")
                    with self.assertRaises(staff.StaffRefused):
                        _ = staff.publish_document_job(caller, native, "cutover-job", staff.SessionHome(home),
                                                       proof, job_id, "reviewer")
                    continue

                self.assertEqual(staff.reserve_document_job_host(caller, job_id, brief.digest, "natedev"), "natedev")
                job = astra_work.reserve_document_job(folder, brief, astra_work.JobProfile("codex", "fixture", "high", "", "codex1"))
                row = staff.publish_document_job(caller, native, job.name, staff.SessionHome(home),
                                                 proof, job_id, "reviewer")
                self.assertEqual(staff.publish_document_job(caller, native, job.name, staff.SessionHome(home),
                                                            proof, job_id, "reviewer"), row)
                active = staff.resolve_document_job(staff.snapshot(), native)
                assert isinstance(active, staff.ActiveDocumentJob)
                self.assertEqual(active.owner.row, row)
                self.assertEqual(row.kind, "test_worker" if caller == test_caller else "worker")
                self.assertEqual(active.binding, staff.DocumentJobBinding(job_id, "reviewer", 1,
                                                                           live_worker=caller != test_caller))
                self.assertEqual(staff.bind_document_job(active.owner, job_id, "reviewer"), active)
                if caller != test_caller:
                    with self.assertRaisesRegex(staff.StaffRefused, "no active owner proof"):
                        _ = staff.reserve_delivery(active.owner, "unexpected delivery")
                    replacement = staff.native_id(fixture_runtime_id(f"{job.name}-other"))
                    with self.assertRaisesRegex(staff.StaffRefused, "already has a native owner"):
                        _ = staff.ensure_worker(replacement, job.name, caller.id)
                    self.assertNotIn("pending_deliveries", row.to_json())
                    self.assertNotIn("owner_receipts", row.to_json())
                self.assertFalse(staff.retire_document_job(native, "another-job"))

                launch = astra_work.JobLaunchProved("natedev", started.isoformat(), "fixture-herdr",
                                                   str(home), native, "w1:p1", "fixture-terminal", "", pid=123)
                astra_work.write_document_job(folder, replace(job, launch=launch))
                notice = f"document-job:{job_id}"
                pending = folder.parent / "pending" / job_id
                pending.parent.mkdir(exist_ok=True)
                _ = pending.write_text(str(folder) + "\n")
                reply = f"The review is complete.\nDONE {job_id}"
                sent = subprocess.CompletedProcess([], 0, "SENT: fixture\n", "")
                with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage"),
                                             member_launch.DOCUMENT_JOB_ENV: str(folder)}),
                      patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane(launch.pane)),
                      patch.object(process_start, "process_start", return_value=process_start.Gone()),
                      patch.object(subprocess, "run", return_value=sent) as relay):
                    self.assertEqual(turn_end.handle(turn_end.WorkerEvent(native, reply=reply)), turn_end.TurnOutcome.DONE)
                    document_job.retry_document_jobs()
                relay.assert_called_once()
                command = cast(list[str], relay.call_args.args[0])
                self.assertEqual(command[command.index("--to") + 1], caller.id)
                self.assertEqual(command[command.index("--key") + 1], notice)
                self.assertIn("--once-per-key", command)
                self.assertNotIn("--delivery-id", command)
                self.assertEqual(staff.document_job_reply(caller.id, job_id), staff.DocumentJobReply("completed", reply))
                self.assertEqual(astra_work.read_document_job(folder).outcome,
                                 astra_work.DocumentJobOutcome("completed", reply, notice, accepted=True, cleaned=True))
                self.assertFalse(pending.exists())
                final = staff.snapshot()
                self.assertIsNone(final.by_id(native))
                self.assertEqual(final.by_id(caller.id), caller)

    def test_retry_recovers_a_live_job_startup_interruption(self) -> None:
        caller = fixture_member("producer", name="document-cutover-startup")
        brief = astra_work.DocumentBrief(caller.id, "startup", "reviewer", "", str(self.root), "Review the plan.", (), ())
        job_id = astra_work.document_job_id(caller.id, brief.request_id)
        folder = astra_work.job_folder(job_id)
        self.assertEqual(staff.reserve_document_job_host(caller, job_id, brief.digest, "natedev"), "natedev")
        job = astra_work.reserve_document_job(folder, brief, astra_work.JobProfile("codex", "fixture", "high", "", "codex1"))
        started = datetime.now(timezone.utc).isoformat()
        launch = astra_work.JobLaunchUnproved("natedev", started, "fixture-herdr", str(self.root))
        astra_work.write_document_job(folder, replace(job, launch=launch))
        pending = folder.parent / "pending" / job_id
        pending.parent.mkdir()
        _ = pending.write_text(str(folder) + "\n")

        reply = staff.DocumentJobReply("interrupted", "The document job pane closed during startup.")
        self.assertFalse(staff.publish_document_job_reply(caller.id, staff.DocumentJobHostProof("mac", brief.digest),
                                                         job_id, reply))
        sent = subprocess.CompletedProcess([], 0, "SENT: fixture\n", "")
        with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage")}),
              patch.object(pane_reader.HerdrReader, "panes", return_value=[]),
              patch.object(subprocess, "run", return_value=sent) as relay):
            document_job.retry_document_jobs()
            document_job.retry_document_jobs()

        relay.assert_called_once()
        command = cast(list[str], relay.call_args.args[0])
        self.assertEqual(command[command.index("--to") + 1], caller.id)
        self.assertIn("Document job interrupted.", command[command.index("--text") + 1])
        self.assertEqual(staff.document_job_reply(caller.id, job_id), reply)
        self.assertEqual(astra_work.read_document_job(folder).outcome, astra_work.DocumentJobOutcome(
            "interrupted", reply.text, f"document-job:{job_id}", accepted=True, cleaned=True))
        self.assertFalse(pending.exists())

    def test_missing_caller_ends_pending_recovery_once(self) -> None:
        caller = fixture_runtime_id("missing-document-caller")
        brief = astra_work.DocumentBrief(caller, "missing", "reviewer", "", str(self.root), "Review.", (), ())
        folder = astra_work.job_folder(astra_work.document_job_id(caller, brief.request_id))
        job = astra_work.reserve_document_job(folder, brief, astra_work.JobProfile("codex", "fixture", "high", "", "codex1"))
        launch = astra_work.JobLaunchUnproved("natedev", datetime.now(timezone.utc).isoformat(), "fixture", str(self.root))
        astra_work.write_document_job(folder, replace(job, launch=launch))
        pending = folder.parent / "pending" / job.id
        pending.parent.mkdir(exist_ok=True)
        _ = pending.write_text(str(folder))
        pane = {"label": job.name, "pane_id": "w1:p1", "terminal_id": "terminal"}
        with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage")}),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())),
              patch.object(pane_reader.HerdrReader, "panes", return_value=[pane]),
              patch.object(herdr.Herdr, "close_terminal_pane", side_effect=[False, True]) as close,
              patch.object(document_job, "_deliver_document_job_notice") as notify):
            document_job.retry_document_jobs()
            self.assertTrue(pending.exists())
            document_job.retry_document_jobs()
            document_job.retry_document_jobs()
            self.assertEqual(close.call_count, 2)
            notify.assert_not_called()
        self.assertFalse(pending.exists())
        outcome = astra_work.read_document_job(folder).outcome
        assert isinstance(outcome, astra_work.DocumentJobOutcome)
        self.assertEqual(outcome.status, "interrupted")
        self.assertEqual(outcome.reply, "The document job caller no longer exists.")
        self.assertTrue(outcome.cleaned)

    def test_missing_caller_cleanup_preserves_the_transcript_and_retires_the_worker(self) -> None:
        caller = fixture_member("producer", name="missing-caller")
        brief = astra_work.DocumentBrief(caller.id, "cleanup", "reviewer", "", str(self.root), "Review.", (), ())
        folder = astra_work.job_folder(astra_work.document_job_id(caller.id, brief.request_id))
        job = astra_work.reserve_document_job(folder, brief, astra_work.JobProfile("claude", "opus", "high", "", "claude1"))
        now = datetime.now(timezone.utc)
        native = staff.native_id(fixture_runtime_id(job.name))
        _ = staff.reserve_document_job_host(caller, job.id, brief.digest, "natedev")
        row = staff.publish_document_job(caller, native, job.name, staff.SessionHome(self.root),
            staff.NativeOwnerStart("claude", "natedev", now), job.id, "reviewer")
        launch = astra_work.JobLaunchProved("natedev", now.isoformat(), "fixture", str(self.root), native,
                                           "w1:p1", "terminal", str(self.root), 123)
        astra_work.write_document_job(folder, replace(job, launch=launch))
        source = self.root / f"{native}.jsonl"
        _ = source.write_text("{}\n")
        pending = folder.parent / "pending" / job.id
        pending.parent.mkdir(exist_ok=True)
        _ = pending.write_text(str(folder))

        def close(pane: str, terminal: str) -> bool:
            self.assertEqual((pane, terminal), (launch.pane, launch.terminal))
            self.assertTrue(pending.exists())
            self.assertEqual((folder / "transcript" / source.name).read_text(), source.read_text())
            source.unlink()
            return True

        with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage")}),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value={"terminal_id": launch.terminal}),
              patch.object(herdr.Herdr, "close_terminal_pane", side_effect=close) as closed,
              patch.object(process_start, "process_start", return_value=process_start.Gone())):
            document_job.retry_document_jobs()
        closed.assert_called_once()
        self.assertIsNone(staff.snapshot().by_id(row.id))
        self.assertFalse(pending.exists())

    def test_one_nudge_and_timeout_save_the_reply_before_the_pane_closes(self) -> None:
        parent = fixture_member("test_showrunner", name=f"i1716-{uuid4().hex[:8]}-parent")
        brief = astra_work.DocumentBrief(parent.id, "nudge", "reviewer", "",
                                        str(self.root), "Review the plan.", (), ())
        folder = astra_work.job_folder(astra_work.document_job_id(brief.caller, brief.request_id))
        job = astra_work.reserve_document_job(folder, brief, astra_work.JobProfile("claude", "opus", "high", "", "claude1"))
        home = self.root / "account"
        home.mkdir()
        native = fixture_runtime_id(job.name)
        now = datetime.now(timezone.utc)
        begun = now - timedelta(hours=1)
        _ = staff.reserve_document_job_host(parent, job.id, brief.digest, "natedev")
        _ = staff.publish_document_job(parent, staff.native_id(native), job.name, staff.SessionHome(home),
            staff.NativeOwnerStart("claude", "natedev", begun), job.id, "reviewer")
        config = Path(os.environ["CONF_DIR"]) / "production.conf"
        _ = write_config_fixture(config, "document_job_idle_limit_minutes=2\n")
        launch = astra_work.JobLaunchProved("natedev", begun.isoformat(), "fixture-herdr", str(home), native,
                                           "w1:p1", "fixture-terminal", str(home), 123, "original-start")
        astra_work.write_document_job(folder, replace(job, launch=launch))
        _ = (folder / "brief.md").write_text(brief.prompt)
        source = home / f"{native}.jsonl"
        transcript = "\n".join(json.dumps(event) for event in (
            {"type": "user", "message": {"content": brief.prompt}},
            {"type": "assistant", "message": {"content": "Part of the review."}},
        )) + "\n"
        _ = source.write_text(transcript)
        recent = (now - timedelta(minutes=1)).timestamp()
        os.utime(source, (recent, recent))
        pane: pane_reader.PaneIdentity = {"pane_id": launch.pane, "workspace_id": "w1", "terminal_id": launch.terminal,
                                    "session_id": native}
        prompts: list[str] = []

        def send(_pane: str, prompt: str, *, target: str, on_submission: herdr.TrackedPromptSubmission) -> None:
            self.assertEqual(target, native)
            on_submission()
            prompts.append(prompt)

        def close(_pane: str, _terminal: str) -> bool:
            source.unlink()
            return True

        with (patch.dict(os.environ, {member_launch.DOCUMENT_JOB_ENV: str(folder), "USAGE_STATE_DIR": str(self.root / "usage")}),
              patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane),
              patch.object(herdr.Herdr, "pane_activity", return_value=herdr.AgentProcessPresent()),
              patch.object(herdr.Herdr, "readiness", return_value={"agent_status": herdr.AgentStatus.IDLE,
                                                                   "interactive_ready": True}),
              patch.object(herdr.Herdr, "prompt", side_effect=send),
              patch.object(herdr.Herdr, "close_terminal_pane", side_effect=close) as closed,
              patch.object(process_start, "process_start", return_value=process_start.Started("reused-pid")),
              patch.object(document_job, "_deliver_document_job_notice", return_value=True)):
            self.assertEqual(turn_end.handle(turn_end.WorkerEvent(native, reply="Part of the review.")),
                             turn_end.TurnOutcome.NO_DONE)
            for _attempt in range(2):
                self.assertIsInstance(document_job.recover_document_job(folder).outcome, astra_work.JobStillRunning)
            self.assertEqual(len(prompts), 1)
            self.assertIn(f"DONE {job.id}", prompts[0])
            closed.assert_not_called()
            stale = (now - timedelta(minutes=3)).timestamp()
            os.utime(source, (stale, stale))
            result = document_job.recover_document_job(folder)
        assert isinstance(result.outcome, astra_work.DocumentJobOutcome)
        self.assertEqual(result.outcome.status, "interrupted")
        self.assertTrue(result.outcome.cleaned)
        self.assertIn("Part of the review.", result.outcome.reply)
        self.assertEqual((folder / "transcript" / source.name).read_text(), transcript)
        closed.assert_called_once_with(launch.pane, launch.terminal)
        self.assertEqual(document_job.outcome_exit_code(result.outcome.status), 1)

    def test_ordinary_worker_launch_does_not_resume_a_test_document_job(self) -> None:
        parent = fixture_member("test_showrunner", name=f"i1716-{uuid4().hex[:8]}-parent")
        name = f"i1716-{uuid4().hex[:8]}-reviewer"
        native = staff.native_id(fixture_runtime_id(name))
        _ = staff.publish_document_job(parent, native, name, staff.SessionHome(self.root),
            staff.NativeOwnerStart("codex", "natedev", datetime.now(timezone.utc)), "a" * 64, "reviewer")
        with patch.object(herdr, "launch_prepared_agent", side_effect=AssertionError("ordinary client started")):
            result = worker_panes.start_or_resume(parent.id, staff.WorkerName.parse(name), "review")
        self.assertEqual(result, worker_panes.AdmissionRefused("A document job cannot resume as an ordinary worker.\n" +
            staff.DOCUMENT_JOB_CONTINUE_HELP))

    def test_only_a_codex_designer_brief_names_the_plan_write_tools(self) -> None:
        runner = fixture_member("test_showrunner", name=f"i1716-{uuid4().hex[:8]}-parent")
        producer = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-producer")
        cases: tuple[tuple[staff.StaffRow, staff.NativeFamily, staff.DocumentJobRole, bool, bool], ...] = (
            (producer, "codex", "designer", True, True),
            (producer, "codex", "reviewer", True, True),
            (runner, "codex", "designer", True, False),
            (runner, "codex", "reviewer", False, False),
            (runner, "claude", "designer", False, False))
        for parent, family, role, named, messages in cases:
            with self.subTest(parent=parent.kind, family=family, role=role):
                brief = astra_work.DocumentBrief(parent.id, f"tools-{family}-{role}", role, "", str(self.root.resolve()),
                                                "Write the plan.", (), (str(self.root.resolve() / "plan.md"),))
                folder = astra_work.job_folder(astra_work.document_job_id(brief.caller, brief.request_id))
                profile = astra_work.JobProfile(family, "fixture-model", "medium", "", f"{family}1")
                with (patch.object(document_job, "document_job_profile", return_value=profile),
                      patch.object(document_job, "start_document_job") as start):
                    _ = document_job.open_document_job(folder, brief, parent)
                start.assert_called_once_with(folder, parent)
                sentence = ("Edit them with the plan_write tools write_plan and edit_plan. "
                            + "These tools work in the read-only sandbox.")
                text = (folder / "brief.md").read_text(encoding="utf-8")
                self.assertEqual(sentence in text, named)
                self.assertEqual("Send staff messages with the plan_write tool send_message." in text, messages)
                if messages:
                    self.assertIn("If a question blocks the work, send it and end the turn without the DONE line.", text)
                    self.assertIn("The answer arrives as a user message.", text)
                    self.assertIn("If a reminder arrives before the answer, end the turn without the DONE line again.", text)
                    self.assertIn("Use the DONE line only when the work is complete.", text)
                    if role == "reviewer":
                        self.assertIn("This job asks for a high end review. Edit only the named plan paths.", text)
                        self.assertNotIn("Use read-only access", text)

    def test_native_start_then_exit_interrupts_without_a_second_start(self) -> None:
        parent = fixture_member("test_showrunner", name=f"i1716-{uuid4().hex[:8]}-parent")
        config = Path(os.environ["CONF_DIR"])
        _ = write_config_fixture(config / "direct.conf", "worker_split_ratio=0.5\npane_agent_start_seconds=1\n")
        checkout = self.root.resolve()
        job_id = astra_work.document_job_id(parent.id, "startup-exit")
        folder = astra_work.job_folder(job_id)
        brief = astra_work.DocumentBrief(parent.id, "startup-exit", "reviewer", "", str(checkout), "Review.", (), ())
        _ = staff.reserve_document_job_host(parent, job_id, brief.digest, "natedev")
        profile = astra_work.JobProfile("claude", "opus", "high", "", "claude1")
        routes = role_map.RoleMap(role_map.StoredGroupSelections(showrunners="claude1"), "codex2")
        pane: pane_reader.PaneIdentity = {"pane_id": "w1:p0", "workspace_id": "w1", "session_id": parent.current_session}
        failure = herdr.AgentNotStarted(str(herdr.AgentExited("fixture-herdr", "w1:p1")))
        selected = self.root / "account"
        selected.mkdir()
        _ = (selected / ".claude.json").write_text(
            json.dumps({"theme": "light", "oauthAccount": {"emailAddress": "fixture@example.invalid"},
                        "mcpServers": {"outside": {}}}))

        def prepare(cwd: str, env: dict[str, str]) -> herdr.PreparedAgentEnvironment:
            return herdr.PreparedAgentEnvironment(Path(cwd), env)

        with (patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p0", "USAGE_STATE_DIR": str(self.root / "usage")}),
              patch.object(document_job, "document_job_profile", return_value=profile),
              patch.object(role_map, "read_authoritative_role_map", return_value=routes) as read,
              patch.object(accounts, "configured_launch_account", return_value=accounts.NamedAccount("claude9", selected)) as choose,
              patch.object(codex_hooks, "document_job_hooks", return_value=folder / "job-settings.json"),
              patch.object(herdr, "prepare_agent_environment", side_effect=prepare),
              patch.object(herdr, "shared_session", return_value="fixture-herdr"),
              patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane),
              patch.object(pane_reader.HerdrReader, "panes", return_value=[]),
              patch.object(staff, "publish_document_job_reply", wraps=staff.publish_document_job_reply) as publish,
              patch.object(collect, "write_job_usage", wraps=collect.write_job_usage) as write_usage,
              patch.object(document_job, "_deliver_document_job_notice", return_value=True) as notice,
              patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched("w1:p1", failure)) as launch):
            with self.assertRaisesRegex(role_map.RoleAccountUnavailable, "missing claude test account"):
                _ = document_job.open_document_job(folder, brief, parent)
            launch.assert_not_called()
            choose.assert_not_called()
            read.return_value = replace(routes, test=role_map.TestAccounts(claude="claude9"))
            first = document_job.start_document_job(folder, parent)
            self.assertEqual(first.profile.account, "claude9")
            configured = cast(member_launch.ConfiguredLaunch, choose.call_args.args[0])
            self.assertEqual(configured.account.label, "claude9")
            prepared = cast(herdr.PreparedAgentEnvironment, launch.call_args.args[2])
            self.assertEqual(prepared.env["CLAUDE_CONFIG_DIR"], str(selected))
            self.assertEqual(prepared.env[member_launch.DOCUMENT_JOB_ENV], str(folder))
            self.assertFalse((folder / "native/.credentials.json").exists())
            assert isinstance(first.outcome, astra_work.DocumentJobOutcome)
            self.assertEqual(first.outcome.status, "interrupted")
            self.assertEqual(document_job.start_document_job(folder, parent), first)
            final = document_job.recover_document_job(folder)
            usage = collect.read_job_usage(job_id)
            self.assertEqual(document_job.recover_document_job(folder), final)
        launch.assert_called_once()
        publish.assert_called_once_with(parent.id, staff.DocumentJobHostProof("natedev", brief.digest),
                                        job_id, staff.DocumentJobReply("interrupted", first.outcome.reply))
        write_usage.assert_called_once()
        notice.assert_called_once()
        self.assertEqual(staff.document_job_reply(parent.id, job_id), staff.DocumentJobReply("interrupted", first.outcome.reply))
        self.assertIsInstance(usage.capture, collect.UnmeasuredJobInterval)
        assert isinstance(final.outcome, astra_work.DocumentJobOutcome)
        self.assertTrue(final.outcome.cleaned)
        self.assertFalse((folder / "native").exists())

    def test_unproved_launch_on_a_live_account_cannot_submit_the_brief(self) -> None:
        parent = fixture_member("test_showrunner", name=f"i1716-{uuid4().hex[:8]}-parent")
        brief = astra_work.DocumentBrief(parent.id, "unproved-live", "designer", "",
                                        str(self.root.resolve()), "Design.", (), ())
        folder = astra_work.job_folder(astra_work.document_job_id(parent.id, brief.request_id))
        job = astra_work.reserve_document_job(folder, brief, astra_work.JobProfile("claude", "opus", "high", "", "claude2"))
        live = self.root / ".claude2"
        attempt = astra_work.JobLaunchUnproved("natedev", datetime.now(timezone.utc).isoformat(), "fixture-herdr", str(live))
        astra_work.write_document_job(folder, replace(job, launch=attempt))
        _ = (folder / "brief.md").write_text("Design.")
        pointer = folder.parent / "pending" / job.id
        pointer.parent.mkdir()
        _ = pointer.write_text(str(folder) + "\n")
        routes = role_map.RoleMap({}, "", test=role_map.TestAccounts(claude="claude9"))
        pane: pane_reader.PaneIdentity = {"pane_id": "w1:p1", "workspace_id": "w1", "label": job.name,
                                    "terminal_id": "fixture-terminal", "session_id": fixture_runtime_id(job.name)}
        with (patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(role_map, "read_authoritative_role_map", return_value=routes),
              patch.object(accounts, "configured_launch_account", return_value=accounts.NamedAccount("claude9", self.root / ".claude9")),
              patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
              patch.object(pane_reader.HerdrReader, "panes", return_value=[pane]),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane),
              patch.object(herdr.Herdr, "foreground_launch") as observe,
              patch.object(staff, "publish_document_job") as publish,
              patch.object(herdr.Herdr, "prompt") as prompt):
            with self.assertRaisesRegex(ValueError, "does not match the claude test account claude9"):
                _ = document_job.start_document_job(folder, parent)
        observe.assert_not_called()
        publish.assert_not_called()
        prompt.assert_not_called()
        self.assertEqual(astra_work.read_document_job(folder).launch, attempt)

    def test_unproved_closed_launch_records_an_interruption_and_keeps_the_account(self) -> None:
        parent = fixture_member("test_showrunner", name=f"i1716-{uuid4().hex[:8]}-parent")
        brief = astra_work.DocumentBrief(parent.id, "unproved-closed", "designer", "",
                                        str(self.root.resolve()), "Design.", (), ())
        identity = astra_work.document_job_id(parent.id, brief.request_id)
        folder = astra_work.job_folder(identity)
        job = astra_work.reserve_document_job(folder, brief, astra_work.JobProfile("claude", "opus", "high", "", "claude1"))
        _ = staff.reserve_document_job_host(parent, job.id, brief.digest, "natedev")
        home = folder / "native"
        registry = home / "sessions"
        registry.mkdir(parents=True)
        at = datetime.now(timezone.utc)
        launch = astra_work.JobLaunchUnproved("natedev", at.isoformat(), "fixture-herdr", str(home))
        astra_work.write_document_job(folder, replace(job, launch=launch))
        pending = folder.parent / "pending" / job.id
        pending.parent.mkdir()
        _ = pending.write_text(str(folder) + "\n")
        native = fixture_runtime_id(job.name)
        _ = (registry / "321.json").write_text(json.dumps(
            {"pid": 321, "sessionId": native, "name": job.name, "procStart": "fixture-start",
             "messagingSocketPath": "", "updatedAt": int(at.timestamp() * 1000)}))
        environment = {member_launch.DOCUMENT_JOB_ENV: str(folder), "CLAUDE_CONFIG_DIR": str(home)}
        with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage")}),
              patch.object(session_records, "process_start", return_value="fixture-start"),
              patch.object(session_records, "running_session", return_value=True),
              patch.object(pane_reader, "process_environment", return_value=environment),
              patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
              patch.object(pane_reader.HerdrReader, "panes", return_value=[]),
              patch.object(document_job, "_deliver_document_job_notice", return_value=True)):
            document_job.retry_document_jobs()
            usage = collect.read_job_usage(job.id)
        saved = astra_work.read_document_job(folder).outcome
        assert isinstance(saved, astra_work.DocumentJobOutcome)
        self.assertEqual(saved.status, "interrupted")
        self.assertTrue(saved.cleaned)
        self.assertIsInstance(usage.capture, collect.UnmeasuredJobInterval)
        self.assertTrue(home.exists())
        self.assertEqual(staff.document_job_reply(parent.id, job.id), staff.DocumentJobReply("interrupted", saved.reply))

    def test_closed_document_job_pane_without_a_transcript_interrupts_and_cleans(self) -> None:
        parent = fixture_member("test_showrunner", name=f"i1716-{uuid4().hex[:8]}-parent")
        brief = astra_work.DocumentBrief(parent.id, "closed-pane", "reviewer", "",
                                        str(self.root.resolve()), "Review.", (), ())
        job_id = astra_work.document_job_id(brief.caller, brief.request_id)
        folder = astra_work.job_folder(job_id)
        profile = astra_work.JobProfile("claude", "opus", "high", "", "claude1")
        job = astra_work.reserve_document_job(folder, brief, profile)
        home = folder / "native"
        home.mkdir()
        at = datetime.now(timezone.utc)
        native = fixture_runtime_id(f"{job.name}-native")
        _ = staff.reserve_document_job_host(parent, job_id, brief.digest, "natedev")
        _ = staff.publish_document_job(parent, staff.native_id(native), job.name, staff.SessionHome(home),
            staff.NativeOwnerStart("claude", "natedev", at), job_id, "reviewer")
        launch = astra_work.JobBriefSubmitting("natedev", at.isoformat(), "fixture-herdr", str(home),
                                              native, "w1:p1", "fixture-terminal", "", 123)
        astra_work.write_document_job(folder, replace(job, launch=launch))
        pane: pane_reader.PaneIdentity = {"pane_id": "w1:p1", "workspace_id": "w1", "terminal_id": "fixture-terminal",
                                    "session_id": native}
        with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage")}),
              patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
              patch.object(herdr.Herdr, "pane_activity", return_value=herdr.AgentProcessPresent()),
              patch.object(pane_reader.HerdrReader, "pane_row", side_effect=[pane, pane_reader.NoPane("w1:p1"), pane_reader.NoPane("w1:p1")]),
              patch.object(process_start, "process_start", return_value=process_start.Gone()),
              patch.object(document_job, "_deliver_document_job_notice", return_value=True)):
            self.assertIsInstance(document_job.recover_document_job(folder).outcome, astra_work.JobStillRunning)
            saved = document_job.recover_document_job(folder)
            usage = collect.read_job_usage(job_id)
        assert isinstance(saved.outcome, astra_work.DocumentJobOutcome)
        self.assertEqual(saved.outcome.status, "interrupted")
        self.assertTrue(saved.outcome.cleaned)
        self.assertIsInstance(usage.capture, collect.UnmeasuredJobInterval)
        self.assertTrue(home.exists())

    def test_live_native_job_retries_after_account_rotation(self) -> None:
        self.check_native_job_dispatch_retries(test_caller=False)

    def test_native_job_retry_sequence_on_test_accounts(self) -> None:
        self.check_native_job_dispatch_retries(test_caller=True)

    def test_account_move_restarts_the_open_job_on_the_new_account(self) -> None:
        self.check_native_job_dispatch_retries(test_caller=False, move="immediate")

    def test_retry_proves_the_moved_client(self) -> None:
        self.check_native_job_dispatch_retries(test_caller=False, move="unproved")

    def test_retry_restarts_a_move_that_was_not_sent(self) -> None:
        self.check_native_job_dispatch_retries(test_caller=False, move="not_sent")

    def test_second_move_after_an_unproved_restart(self) -> None:
        self.check_native_job_dispatch_retries(test_caller=False, move="second")

    def install_codex_servers(self) -> None:
        codex = self.root / "bin" / "codex"
        _ = codex.write_text("""#!/usr/bin/env python3
import json
import sys

assert sys.argv[-3:] == ["mcp", "list", "--json"]
servers = [{"name": name, "enabled": f"mcp_servers.{name}.enabled=false" not in sys.argv}
           for name in ("fixture-tools", "fixture-search")]
for name in ("host_diagnostics", "plan_write"):
    if any(arg.startswith("mcp_servers." + name + "={") for arg in sys.argv):
        servers.append({"name": name, "enabled": True})
print(json.dumps(servers))
""")
        codex.chmod(0o700)

    def check_native_job_dispatch_retries(self, *, test_caller: bool, move: str = "") -> None:
        self.install_codex_servers()
        parent = (fixture_member("test_showrunner", name="i1716-document-job-review") if test_caller else
                  fixture_member("showrunner", name="document-job-review"))
        config = Path(os.environ["CONF_DIR"])
        routes = role_map.RoleMap(role_map.StoredGroupSelections(showrunners="claude1"), "codex1",
                                  test=role_map.TestAccounts(claude="claude9", codex="codex9"))
        _ = write_config_fixture(config / "direct.conf", "worker_split_ratio=0.5\npane_agent_start_seconds=1\n")
        _ = write_registry(config / "models.conf", {'roles': {'designer': 'claude:opus:high', 'design_reviewer': 'codex:gpt-test:high'}})
        checkout = self.root / "checkout"
        checkout.mkdir()
        plan = checkout / "plan.md"
        prompt = checkout / "prompt.md"
        paths = checkout / "paths"
        _ = prompt.write_text("Examine the plan.\n")
        _ = paths.write_text("plan.md\n")
        args = ["--prompt", str(prompt), "--cwd", str(checkout), "--document", "plan.md"]
        environment = {**os.environ, "HERDR_PANE_ID": "w1:p0", "CODEX_THREAD_ID": parent.current_session,
                       "CLAUDE_CODE_SESSION_ID": "", "USAGE_STATE_DIR": str(self.root / "usage")}
        for family, role in (("claude", "designer"), ("codex", "reviewer")):
            with self.subTest(family=family):
                _ = plan.write_text("# Private plan\n")
                request = [*args, "--role", role, "--request-id", f"fixture-{role}"]
                if role == "designer":
                    request.extend(("--paths", str(paths)))
                identity = astra_work.document_job_id(parent.id, f"fixture-{role}")
                native = fixture_runtime_id(f"{identity}-native")
                folder = astra_work.job_folder(identity)
                home = self.root / f"{family}-account"
                home.mkdir()
                store = home / ("sessions" if family == "codex" else "projects") / "actual-client-store"
                source = store / (f"rollout-{native}.jsonl" if family == "codex" else f"{native}.jsonl")
                label = f"{family}{9 if test_caller else 1}"
                account = (accounts.NamedAccount(label, home) if family == "claude"
                           else accounts.CodexWorkersAccount(label, home))
                caller: pane_reader.PaneIdentity = {"pane_id": "w1:p0", "workspace_id": "w1", "session_id": parent.current_session}
                pane: pane_reader.PaneIdentity = {"pane_id": "w1:p1", "workspace_id": "w1", "session_id": native,
                    "terminal_id": "fixture-terminal", "label": f"i1716-{identity[:12]}-{role}"}
                reply = f"The fixture completed.\nDONE {identity}"
                submitted: list[str] = []
                launched: list[herdr.ForegroundLaunch] = []
                failures = {"start": family == "claude", "prompt": family == "codex"}

                def native_start(_session: str, destination: herdr.SplitPane | herdr.ExistingPane, prepared: herdr.PreparedAgentEnvironment,
                                 kind: str, options: list[str], *_args: object, **_kwargs: object) -> herdr.AgentLaunched:
                    self.assertEqual(kind, family)
                    if failures.pop("start", False):
                        return herdr.AgentLaunched("", herdr.ClaudeTrustNotWritten("fixture trust write failed"))
                    if isinstance(destination, herdr.SplitPane):
                        self.assertEqual(destination.label, pane.get("label"))
                    else:
                        self.assertEqual(destination, herdr.ExistingPane("w1:p1", "fixture-terminal"))
                    if failures.pop("not_sent", False):
                        return herdr.AgentLaunched("", herdr.ClaudeTrustNotWritten("fixture trust write failed"))
                    if kind == "codex":
                        self.assertNotIn("shell_tool", options)
                        self.assertNotIn("unified_exec", options)
                        self.assertEqual(options[options.index("--sandbox") + 1], "read-only")
                    agent = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(native), "fixture-start", prepared.env)
                    launched.append(herdr.ForegroundLaunch(agent, 123, str(prepared.directory), options))
                    if failures.pop("unproved", False):
                        return herdr.AgentLaunched(pane["pane_id"], herdr.PromptNotSubmitted("Startup unconfirmed."))
                    return herdr.AgentLaunched(pane["pane_id"], herdr.PromptSubmissionNotRequired())

                def native_prompt(_pane: str, text: str, *, target: str, on_submission: herdr.TrackedPromptSubmission) -> None:
                    self.assertEqual(target, native)
                    on_submission()
                    self.assertIsInstance(astra_work.read_document_job(folder).launch, astra_work.JobBriefSubmitting)
                    if failures.pop("prompt", False):
                        raise pane_reader.HerdrCommandNotStarted("fixture prompt did not start")
                    submitted.append(text)
                    if role == "designer":
                        _ = plan.write_text("# The fixture edited the plan\n")

                def write_transcript(text: str) -> None:
                    store.mkdir(parents=True)
                    at = datetime.now(timezone.utc).isoformat()
                    if family == "claude":
                        records = [{"type": "user", "message": {"content": text}},
                            {"type": "assistant", "timestamp": at, "requestId": "fixture-request", "message": {
                                "id": "fixture-reply", "content": reply, "usage": {"input_tokens": 2, "output_tokens": 1}}}]
                    else:
                        records = [{"type": "session_meta", "timestamp": at, "payload": {"id": native}},
                            {"type": "event_msg", "payload": {"type": "task_started"}},
                            {"type": "event_msg", "payload": {"type": "user_message", "message": text}},
                            {"type": "event_msg", "timestamp": at, "payload": {"type": "token_count",
                                "info": {"last_token_usage": {"input_tokens": 2, "cached_input_tokens": 0, "output_tokens": 1}}}},
                            {"type": "event_msg", "payload": {"type": "agent_message", "message": reply}},
                            {"type": "event_msg", "payload": {"type": "task_complete"}}]
                    _ = source.write_text("".join(json.dumps(row) + "\n" for row in records))

                def pane_row(name: str) -> pane_reader.PaneIdentity | pane_reader.NoPane:
                    return caller if name == "w1:p0" else pane if launched else pane_reader.NoPane(name)

                def prepare(cwd: str, env: dict[str, str]) -> herdr.PreparedAgentEnvironment:
                    return herdr.PreparedAgentEnvironment(Path(cwd), env)

                def foreground(_pane: str, _family: str) -> herdr.ForegroundLaunch:
                    return launched[-1]

                with (patch.object(assign, "require_live_director"),
                      patch.object(role_map, "read_role_map", return_value=routes) as read_routes,
                      patch.object(role_map, "read_authoritative_role_map", return_value=routes) as read_test_routes,
                      patch.object(accounts, "configured_launch_account", return_value=account) as select_account,
                      patch.object(codex_hooks, "document_job_hooks", return_value=folder / "job-settings.json"),
                      patch.object(herdr, "prepare_agent_environment", side_effect=prepare),
                      patch.object(herdr, "shared_session", return_value="fixture-herdr"),
                      patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
                      patch.object(herdr, "launch_prepared_agent", side_effect=native_start),
                      patch.object(pane_reader.HerdrReader, "pane_row", side_effect=pane_row),
                      patch.object(pane_reader.HerdrReader, "panes", side_effect=lambda: [pane] if launched else []),
                      patch.object(herdr.Herdr, "foreground_launch", side_effect=foreground),
                      patch.object(herdr.Herdr, "prompt", side_effect=native_prompt)):
                    pointer = folder.parent / "pending" / identity
                    if family == "claude":
                        ended = invoke_cli(assign, assign.main, [*request, "--request-id", "no-client"], environment, checkout)
                        self.assertEqual(ended.returncode, 2, ended.stderr)
                        self.assertIn("The document job client did not start.\nThe job ended as interrupted.", ended.stderr)
                    else:
                        _ = invoke_cli(assign, assign.main, request, environment, checkout)
                        self.assertIsInstance(astra_work.read_document_job(folder).launch, astra_work.JobLaunchUnproved)
                    self.assertEqual(submitted, [])
                    self.assertEqual(pointer.exists(), family == "codex")
                    primary_reads = read_routes.call_count
                    if family == "codex" and not test_caller:
                        read_routes.return_value = replace(routes, workers="codex2")
                    retry = invoke_cli(assign, assign.main, request, environment, checkout)
                    self.assertEqual(retry.returncode, 0, retry.stderr)
                    if family == "codex" and not test_caller:
                        self.assertEqual(read_routes.call_count, primary_reads)
                        self.assertEqual(astra_work.read_document_job(folder).profile.account, "codex1")
                    self.assertIsInstance(astra_work.read_document_job(folder).launch, astra_work.JobBriefSubmitting)
                    if role == "designer":
                        duplicate = invoke_cli(assign, assign.main, [*request, "--request-id", "second"], environment, checkout)
                        self.assertEqual(duplicate.returncode, 2, duplicate.stderr)
                        self.assertIn("already owns", duplicate.stderr)
                    selected = cast(member_launch.ConfiguredLaunch, select_account.call_args.args[0])
                    self.assertEqual(selected.account.label, account.label)
                    bound = staff.snapshot().by_current_session(native)
                    assert bound is not None
                    self.assertEqual(bound.kind, "test_worker" if test_caller else "worker")
                    self.assertEqual(bound.is_live_document_worker, not test_caller)
                    self.assertEqual(bool(read_test_routes.call_count), test_caller)
                    self.assertEqual(bound.home, staff.SessionHome(home))
                    if test_caller:
                        refused = pane_moves.move_worker(bound, staff.snapshot(), f"{family}1", "Move now.", folder)
                        self.assertEqual(refused, accounts.SessionMoveRefused(bound.id,
                            "The destination must be the current test account. Select that account and repeat the move."))
                    record = staff.snapshot()
                    active = staff.resolve_document_job(record, native)
                    assert isinstance(active, staff.ActiveDocumentJob)
                    if move == "immediate":
                        with patch.object(stop_resume, "_stop", return_value=stop_results.SessionNotFound(native)):
                            with self.assertRaises(ValueError) as error:
                                stop_resume.stop_document_client(active)
                            self.assertEqual(str(error.exception), f"The document client is missing. {staff.DOCUMENT_JOB_STAFF_HELP}")
                        missing = pane_moves.move_worker(bound, staff.StaffSnapshot((bound,)), label, "Move now.", folder)
                        self.assertEqual(missing, accounts.SessionMoveRefused(bound.id,
                            f"The document job caller is missing. {staff.DOCUMENT_JOB_STAFF_HELP}"))
                        invalid = pane_moves.move_worker(bound, record, "", "Move now.", folder)
                        self.assertEqual(invalid, accounts.SessionMoveRefused(bound.id,
                            "The document job pointer or destination is invalid. Check the saved job folder and select a numbered account."))
                        with patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane("w1:p1")):
                            changed = pane_moves.move_worker(bound, record, f"{family}2", "Move now.", folder)
                        self.assertEqual(changed, accounts.SessionMoveRefused(bound.id,
                            f"The document job terminal changed before the move. {staff.DOCUMENT_JOB_STAFF_HELP}"))
                    if move:
                        native = fixture_runtime_id(f"{identity}-moved")
                        home = self.root / f"{family}-destination"
                        home.mkdir()
                        label = f"{family}2"
                        select_account.return_value = (accounts.NamedAccount(label, home) if family == "claude"
                                                       else accounts.CodexWorkersAccount(label, home))
                        failures["unproved"] = move in ("unproved", "second")
                        failures["not_sent"] = move == "not_sent"
                        with (patch.dict(os.environ, environment),
                              patch.object(quota_state, "no_worker_mode", return_value=True) as quota,
                              patch.object(worker_panes, "start_hold") as hold,
                              patch.object(stop_resume, "stop_document_client") as stop):
                            result = pane_moves.move_worker(bound, staff.snapshot(), label, "Move now.", folder)
                            stop.assert_called_once()
                            if move != "immediate":
                                self.assertEqual(result, accounts.SessionMoveRefused(bound.id,
                                    "The document job did not restart on the destination account. Repeat the move to retry the restart."))
                                self.assertTrue(pointer.exists())
                                self.assertEqual(len(submitted), 1)
                                if move == "second":
                                    label = f"{family}3"
                                    native = fixture_runtime_id(f"{identity}-second")
                                    home = self.root / f"{family}-second"
                                    home.mkdir()
                                    select_account.return_value = (accounts.NamedAccount(label, home) if family == "claude"
                                                                   else accounts.CodexWorkersAccount(label, home))
                                    result = pane_moves.move_worker(bound, staff.snapshot(), label, "Move again.", folder)
                                    self.assertEqual(stop.call_count, 2)
                                else:
                                    document_job.retry_document_jobs()
                                    stop.assert_called_once()
                            if move in ("immediate", "second"):
                                self.assertEqual(result, stop_results.ClaudeUp(bound.id, "w1:p1", label))
                            quota.assert_not_called()
                            hold.assert_not_called()
                        if move == "immediate":
                            stale = document_job.DocumentJobMove(active, label, stop_resume.stop_document_client)
                            with self.assertRaises(ValueError) as error:
                                _ = document_job.move_document_job(stale, parent)
                            self.assertEqual(str(error.exception), f"The document job changed before the move. {staff.DOCUMENT_JOB_STAFF_HELP}")
                        self.assertEqual(len(launched), 3 if move == "second" else 2)
                        moved = astra_work.read_document_job(folder)
                        self.assertIsInstance(moved.outcome, astra_work.JobStillRunning)
                        self.assertEqual(moved.profile.account, label)
                        self.assertIsInstance(staff.resolve_document_job(staff.snapshot(), native), staff.ActiveDocumentJob)
                        self.assertEqual(submitted, [submitted[0], submitted[0]])
                        self.assertTrue(pointer.exists())
                        pointer.unlink()
                        continue
                    write_transcript(submitted[0])
                    for file in (prompt, paths) if role == "designer" else (plan, prompt):
                        original = file.read_bytes()
                        _ = file.write_bytes(original + b"\nchanged")
                        changed = invoke_cli(assign, assign.main, request, environment, checkout)
                        self.assertEqual(changed.returncode, 2, changed.stderr)
                        self.assertIn("different inputs", changed.stderr)
                        _ = file.write_bytes(original)
                    running = invoke_cli(assign, assign.main, request, environment, checkout)
                    self.assertEqual(running.returncode, 0, running.stderr)
                    self.assertIn("is pending. Receipt at", running.stdout)
                    if role == "designer":
                        self.assertEqual(plan.read_text(), "# The fixture edited the plan\n")
                    changed = invoke_cli(assign, assign.main, [*request, "--profile-name", "different"], environment, checkout)
                    self.assertEqual(changed.returncode, 2)
                    self.assertIn("different inputs", changed.stderr)
                self.assertEqual(len(launched), 1)
                self.assertEqual(len(submitted), 1)
                saved = astra_work.read_document_job(folder)
                assert isinstance(saved.launch, astra_work.JobLaunchProved)
                self.assertEqual(saved.launch.session_store, str(store))
                with (patch.dict(os.environ, {**environment, member_launch.DOCUMENT_JOB_ENV: str(folder)}),
                      patch.object(assign, "require_live_director"),
                      patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
                      patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane("w1:p1")),
                      patch.object(process_start, "process_start", return_value=process_start.Gone()),
                      patch.object(document_job, "_deliver_document_job_notice", return_value=True)):
                    if family == "claude":
                        _ = document_job.recover_document_job(folder)
                    else:
                        event = turn_end.WorkerEvent(native, native_stop={"transcript_path": str(source)})
                        self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.DONE)
                    final = invoke_cli(assign, assign.main, request, environment, checkout)
                    wrong_brief = checkout / "wrong-brief.md"
                    _ = wrong_brief.write_text(prompt.read_text())
                    with patch.object(astra_work, "job_folder", return_value=self.root / "peer-job"):
                        peer = invoke_cli(assign, assign.main, request, environment, checkout)
                        wrong_request = [*request, "--prompt", str(wrong_brief)]
                        wrong = invoke_cli(assign, assign.main, wrong_request, environment, checkout)
                    self.assertEqual(peer.stdout.strip(), reply)
                    self.assertEqual(wrong.returncode, 2)
                    self.assertIn("different inputs", wrong.stderr)
                    usage = collect.read_job_usage(identity)
                self.assertEqual((final.returncode, final.stdout.strip()), (0, reply))
                self.assertIsInstance(usage.capture, collect.CompleteJobUsage)
                self.assertEqual(len(usage.turns), 1)
                self.assertTrue(home.exists())
                self.assertTrue(source.is_file())
                self.assertEqual((folder / "transcript" / source.name).read_bytes(), source.read_bytes())

    def test_codex_read_only_sandbox_allows_a_shell_read_and_refuses_a_write(self) -> None:
        try:
            codex = resolve_program("codex")
        except FileNotFoundError:
            self.skipTest("This host has no Codex sandbox.")
        plan = self.root / "plan.md"
        _ = plan.write_text("Original plan\n")
        result = subprocess.run(
            [codex, "sandbox", "-c", 'sandbox_mode="read-only"', "--", "sh", "-c",
             "cat plan.md && echo changed > plan.md"],
            cwd=self.root, env={**os.environ, "CODEX_HOME": str(self.root)}, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(result.stdout, "Original plan\n", result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(plan.read_text(), "Original plan\n")

    def test_codex_server_list_failures(self) -> None:
        self.install_codex_servers()
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "direct.conf", "pane_agent_start_seconds=7\n")
        failure = "Codex could not read the MCP server list."
        invalid = "Its output was not a JSON server list."
        for result, cause in (
            (subprocess.TimeoutExpired("codex", 7), "It took longer than 7 seconds."),
            (subprocess.CompletedProcess(["codex"], 2, "", "first\nlast\n"), "It exited with status 2: last."),
            (subprocess.CompletedProcess(["codex"], 0, "bad"), invalid),
            (subprocess.CompletedProcess(["codex"], 0, "{}"), invalid),
            (subprocess.CompletedProcess(["codex"], 0, "[{}]"), invalid),
        ):
            with patch.object(subprocess, "run", side_effect=[result]) as run:
                with self.assertRaises(ValueError) as caught:
                    document_job.restrict_servers(self.root, self.root, [], {plan_write.SERVER_NAME})
                self.assertEqual(str(caught.exception), f"{failure} {cause}")
                self.assertEqual(run.call_args.kwargs["timeout"], 7)

    def test_designer_refuses_an_inherited_server_that_stays_enabled(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "direct.conf", "pane_agent_start_seconds=7\n")
        codex = self.root / "bin" / "codex"
        _ = codex.write_text("""#!/usr/bin/env python3
print('[{"name":"plan_write","enabled":true},{"name":"other.tools","enabled":true}]')
""")
        codex.chmod(0o700)
        arguments = ["-c", plan_write.codex_config(self.root)]
        with self.assertRaises(ValueError) as caught:
            document_job.restrict_servers(self.root, self.root, arguments, {plan_write.SERVER_NAME})
        self.assertEqual(str(caught.exception), "The Codex account must enable only the plan_write server. "
                         + "Still on: other.tools. Remove them from the account config.toml.")
        self.assertEqual(arguments[-2:], ["-c", 'mcp_servers."other.tools".enabled=false'])

    def test_producer_review_refuses_a_third_enabled_server(self) -> None:
        enabled = ["host_diagnostics", "plan_write", "extra"]
        with (patch.object(document_job, "_enabled_servers", return_value=enabled),
              self.assertRaisesRegex(ValueError, "Still on: extra")):
            document_job.restrict_servers(self.root, self.root, [], {"host_diagnostics", "plan_write"})

    def test_assign_dispatches_both_document_roles_from_each_test_parent(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}"
        producer = fixture_member("test_producer", name=f"{prefix}-producer")
        showrunner = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        director = fixture_member("test_unit", name=f"{prefix}-unit", parent=showrunner.id)
        checkout = self.root.resolve() / "checkout"
        checkout.mkdir()
        plan = checkout / "plan.md"
        large_document = "# Plan\n" + "x" * 140_000
        _ = plan.write_text(large_document)
        source = checkout / "prompt.md"
        large_brief = "Review this revision.\n" + "y" * 140_000
        _ = source.write_text(large_brief)
        paths = checkout / "paths"
        _ = paths.write_text("plan.md\n")
        registry = Path(os.environ["CONF_DIR"]) / "models.conf"
        _ = write_registry(registry, {'roles': {'designer': 'claude:opus:high', 'designer.layout%20%231': 'codex:gpt-test:high', 'design_reviewer': 'codex:gpt-test:high', 'design_reviewer.layout%20%231': 'claude:opus:high'}})
        config = Path(os.environ["CONF_DIR"])
        _ = write_config_fixture(config / "direct.conf", "worker_split_ratio=0.5\npane_agent_start_seconds=1\n")
        launches: list[Path] = []
        pane: pane_reader.PaneIdentity = {"pane_id": "w1:p1", "workspace_id": "w1", "terminal_id": "fixture-terminal",
                                    "session_id": ""}
        clients: list[herdr.ForegroundLaunch] = []
        verify = document_job.verify_document_job_policy
        self.install_codex_servers()

        def account(settings: models_registry.LaunchSettings) -> member_launch.ConfiguredLaunch:
            return member_launch.ConfiguredLaunch(NumberedAccountLabel(settings.kind, 1),
                member_launch.ModelId(settings.model), member_launch.Effort(settings.effort))

        def prepare(cwd: str, env: dict[str, str]) -> herdr.PreparedAgentEnvironment:
            return herdr.PreparedAgentEnvironment(Path(cwd), env)

        def launch(_session: str, destination: herdr.SplitPane, prepared: herdr.PreparedAgentEnvironment,
                   family: str, options: list[str], *_args: object, **_kwargs: object) -> herdr.AgentLaunched:
            folder = Path(prepared.env[member_launch.DOCUMENT_JOB_ENV])
            current = astra_work.read_document_job(folder)
            self.assertIsInstance(current.launch, astra_work.JobLaunchUnproved)
            self.assertEqual(destination.label, current.name)
            self.assertTrue(destination.label.endswith("-" + current.brief.role))
            verify_policy = partial(verify, caller_kind=caller.kind)
            dual = current.brief.caller == producer.id and current.brief.role == "reviewer"
            native = fixture_runtime_id(current.name)
            pane.update({"session_id": native, "label": current.name})
            agent = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(native), "fixture-start", prepared.env)
            clients.append(herdr.ForegroundLaunch(agent, 123, str(prepared.directory), options))
            if family == "codex":
                self.assertNotIn("shell_tool", options)
                self.assertNotIn("unified_exec", options)
                sandbox = options.index("--sandbox") + 1
                self.assertEqual(options[sandbox], "read-only")
                self.assertEqual(options[options.index("--ask-for-approval") + 1], "never")
                unsafe = options.copy()
                unsafe[sandbox] = "workspace-write"
                with self.assertRaises(ValueError) as caught:
                    verify_policy(current, folder, prepared.env["CODEX_HOME"], prepared.env, unsafe)
                self.assertEqual(str(caught.exception), "The native client did not select the required --sandbox.")
                for key in ("approval_policy", "approvals_reviewer", "default_tools_approval_mode"):
                    override = f'{key}="approve"'
                    for flags in (["-c", override], ["--config", override], [f"-c{override}"], [f'--config="{key}"="approve"']):
                        with self.assertRaises(ValueError) as caught:
                            verify_policy(current, folder, prepared.env["CODEX_HOME"], prepared.env, [*options, *flags])
                        self.assertEqual(str(caught.exception), f"The Codex document job cannot set {key} globally.")
                if current.brief.role == "designer":
                    name, setting = plan_write.SERVER_NAME, plan_write.codex_config(folder)
                else:
                    name, setting = host_diagnostics.SERVER_NAME, host_diagnostics.codex_config()
                settings = [setting, plan_write.codex_config(folder)] if dual else [setting]
                expected = [*settings, "mcp_servers.fixture-tools.enabled=false", "mcp_servers.fixture-search.enabled=false"]
                self.assertEqual([arg for arg in options if arg.startswith("mcp_servers")], expected)
                for entry in expected:
                    self.assertEqual(options[options.index(entry) - 1], "-c")
                verify_policy(current, folder, prepared.env["CODEX_HOME"], prepared.env,
                              [*options, "-c", 'mcp_servers."other.tools".enabled=false'])
                servers = f"{name}, {plan_write.SERVER_NAME} servers" if dual else f"{name} server"
                refusal = f"The {current.brief.role} requires only the {servers} for this job."
                if dual:
                    writer = plan_write.codex_config(folder)
                    for invalid in (options + ["-c", writer], options + ["-c", "mcp_servers.plan_write.enabled=false"],
                                    [arg for arg in options if arg != writer]):
                        with self.assertRaises(ValueError) as caught:
                            verify_policy(current, folder, prepared.env["CODEX_HOME"], prepared.env, invalid)
                        self.assertEqual(str(caught.exception), refusal)
                index = options.index(setting)
                without_approval = setting.replace(',default_tools_approval_mode="approve"', "")
                for invalid in (options[:index - 1] + options[index + 1:],
                                [*options[:index], without_approval, *options[index + 1:]],
                                [*options, "-c", setting],
                                [*options, "-c", 'mcp_servers.other.default_tools_approval_mode="approve"'],
                                [*options, "-c", "mcp_servers={}"],
                                [*options, "-c", "mcp_servers.x.enabled=true"],
                                [*options, "-c", f"mcp_servers.{name}.enabled=false"],
                                [*options, "-c", 'mcp_servers.extra={command="other"}'],
                                [*options[:index], plan_write.codex_config(folder.parent), *options[index + 1:]]):
                    with self.assertRaises(ValueError) as caught:
                        verify_policy(current, folder, prepared.env["CODEX_HOME"], prepared.env, invalid)
                    self.assertEqual(str(caught.exception), refusal)
                context = (folder / "context.md").read_text()
                self.assertIn(large_brief, context)
                self.assertIn(large_document, context)
            launches.append(folder)
            return herdr.AgentLaunched(pane["pane_id"], herdr.PromptSubmissionNotRequired())

        def native_prompt(_pane: str, text: str, *, target: str, on_submission: herdr.TrackedPromptSubmission) -> None:
            on_submission()
            folder = launches[-1]
            job = astra_work.read_document_job(folder)
            self.assertIsInstance(job.launch, astra_work.JobBriefSubmitting)
            full_brief = folder / "full-brief.md"
            self.assertLess(len(text.encode()), 4096)
            full_text = full_brief.read_text()
            self.assertIn(large_brief, full_text)
            self.assertEqual(full_brief.stat().st_mode & 0o777, 0o600)
            if job.brief.role == "designer":
                self.assertIn("Produce a high-end design.", full_text)
            if job.profile.family == "codex":
                bundle = folder / "documents.md"
                self.assertIn("Use the full job brief supplied with this prompt.", text)
                self.assertIn("Use the named documents supplied with this prompt.", full_text)
                self.assertIn(large_document, bundle.read_text())
                self.assertEqual(bundle.stat().st_mode & 0o777, 0o600)
                fields: dict[str, object] = {"tool_name": "read_file", "cwd": str(checkout),
                                             "tool_input": {"path": str(bundle)}}
                self.assertEqual(astra_work.document_job_tool_denial(folder, fields, "codex"), "")
                shell: dict[str, object] = {"tool_name": "exec_command", "cwd": str(checkout),
                                            "tool_input": {"command": f"cat {bundle}"}}
                self.assertTrue(astra_work.document_job_tool_denial(folder, shell, "codex"))
            else:
                self.assertIn(str(full_brief), text)
            home = self.root / f"{job.profile.family}-account"
            store = home / ("sessions" if job.profile.family == "codex" else "projects") / job.id
            store.mkdir(parents=True)
            name = f"rollout-{target}.jsonl" if job.profile.family == "codex" else f"{target}.jsonl"
            reply = f"The fixture completed.\nDONE {job.id}"
            if job.profile.family == "codex":
                events = [{"type": "event_msg", "payload": {"type": "task_started"}},
                          {"type": "event_msg", "payload": {"type": "user_message", "message": text}},
                          {"type": "event_msg", "payload": {"type": "agent_message", "message": reply}},
                          {"type": "event_msg", "payload": {"type": "task_complete"}}]
            else:
                wrapped = f'<pasted_content id="test-paste">\n{script_prompt(text)}\n</pasted_content id="test-paste">'
                events = [{"type": "user", "message": {"content": wrapped}},
                          {"type": "assistant", "message": {"content": reply}}]
            _ = (store / name).write_text("".join(json.dumps(event) + "\n" for event in events))

        def selected_account(configured: member_launch.ConfiguredLaunch) -> accounts.AccountSelection:
            if configured.account.tool == "claude":
                return accounts.NamedAccount("claude1", self.root / "claude-account")
            return accounts.CodexWorkersAccount("codex1", self.root / "codex-account")

        def pane_row(name: str) -> pane_reader.PaneIdentity:
            if name == "w1:p0":
                return {"pane_id": name, "workspace_id": "w1", "session_id": staff.runtime_id()}
            return pane

        def job_hooks(folder: Path, _account: Path, _checkout: Path, _family: str) -> Path:
            return folder / "job-settings.json"

        def foreground(_pane: str, _family: str) -> herdr.ForegroundLaunch:
            return clients[-1]

        with (patch.object(assign, "require_live_director"),
              patch.object(member_launch, "document_job_account", side_effect=account),
              patch.object(accounts, "configured_launch_account", side_effect=selected_account),
              patch.object(codex_hooks, "document_job_hooks", side_effect=job_hooks),
              patch.object(document_job, "verify_document_job_policy", wraps=verify) as policy,
              patch.object(herdr, "prepare_agent_environment", side_effect=prepare),
              patch.object(herdr, "shared_session", return_value="fixture-herdr"),
              patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
              patch.object(herdr, "launch_prepared_agent", side_effect=launch),
              patch.object(pane_reader.HerdrReader, "pane_row", side_effect=pane_row),
              patch.object(herdr.Herdr, "foreground_launch", side_effect=foreground),
              patch.object(herdr.Herdr, "prompt", side_effect=native_prompt)):
            with self.subTest(plan="absent"), patch.object(document_job, "start_document_job"):
                path = str(checkout / "design.md")
                revision = astra_work.job_revision(checkout, path)
                self.assertEqual(revision.digest, "absent")
                brief = astra_work.DocumentBrief(producer.id, "new-plan", "designer", "layout #1", str(checkout),
                                                "Write the design.", (revision,), (path,))
                folder = astra_work.job_folder(astra_work.document_job_id(producer.id, brief.request_id))
                _ = document_job.open_document_job(folder, brief, producer)
                job = astra_work.read_document_job(folder)
                self.assertEqual(job.profile.family, "codex")
                _, options = document_job.document_job_launch_options(job, folder, caller_kind=producer.kind)
                self.assertFalse((folder / "documents.md").exists())
                self.assertNotIn("Use the named documents supplied with this prompt.", (folder / "brief.md").read_text())
                self.assertFalse(any("model_instructions_file" in option for option in options))

            for caller in (producer, showrunner, director):
                for role, default_family, named_family in (("designer", "claude", "codex"), ("reviewer", "codex", "claude")):
                    for profile, family in (("", default_family), ("layout #1", named_family), ("other", default_family)):
                        with self.subTest(kind=caller.kind, role=role, profile=profile):
                            request = f"{role}-{profile or 'default'}"
                            args = ["--role", role, "--request-id", request, "--prompt", str(source), "--cwd", str(checkout),
                                    "--document", plan.name, "--prior-finding", "F001", "--ruling", "Use the run revision.",
                                    "--nate-decision", "Keep ordinary reviews."]
                            writable = role == "designer" or (caller == producer and not profile)
                            if writable:
                                args.extend(("--paths", str(paths)))
                            if profile:
                                args.extend(("--profile-name", profile))
                            environment = {**os.environ, "HERDR_PANE_ID": "w1:p0", "CLAUDE_CODE_SESSION_ID": "",
                                           "CODEX_THREAD_ID": caller.current_session}
                            if role == "reviewer" and (caller != producer or family == "claude"):
                                count = len(launches)
                                refused = invoke_cli(assign, assign.main, [*args, "--paths", str(paths)], environment, checkout)
                                self.assertEqual(refused.returncode, 2)
                                self.assertIn("Claude" if caller == producer else "read-only", refused.stderr)
                                self.assertEqual(len(launches), count)
                            result = invoke_cli(assign, assign.main, args, environment, checkout)
                            self.assertEqual(result.returncode, 0, result.stderr)
                            job = astra_work.read_document_job(launches[-1])
                            self.assertIsInstance(job.launch, astra_work.JobLaunchProved)
                            self.assertEqual(job.brief.request_id, request)
                            self.assertEqual((job.profile.family, job.brief.profile_name), (family, profile))
                            self.assertEqual(job.brief.prior_findings, ("F001",))
                            self.assertEqual(job.brief.rulings, ("Use the run revision.",))
                            self.assertEqual(job.brief.nate_decisions, ("Keep ordinary reviews.",))
                            self.assertEqual(job.brief.plan_paths, (str(plan),) if writable else ())
                            self.assertIn(job.id, result.stdout)
                            count = len(launches)
                            retry = invoke_cli(assign, assign.main, args, environment, checkout)
                            self.assertEqual(retry.returncode, 0, retry.stderr)
                            self.assertIn(f"Document job {job.id} is pending.", retry.stdout)
                            self.assertEqual((result.stdout.count("assign.sh"), retry.stdout.count("assign.sh")), (1, 1))
                            self.assertEqual(len(launches), count)
                            changed = invoke_cli(assign, assign.main, [*args, "--prior-finding", "F002"], environment, checkout)
                            self.assertNotEqual(changed.returncode, 0)
                            self.assertIn("different inputs", changed.stderr)
                            assert isinstance(job.launch, astra_work.JobLaunchProved)
                            store = Path(job.launch.session_store)
                            transcript, = list(store.glob("*.jsonl"))
                            with (patch.dict(os.environ, {**environment, member_launch.DOCUMENT_JOB_ENV: str(launches[-1]),
                                                          "USAGE_STATE_DIR": str(self.root / "usage")}),
                                  patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane("w1:p1")),
                                  patch.object(process_start, "process_start", return_value=process_start.Gone()),
                                  patch.object(document_job, "_deliver_document_job_notice", return_value=True)):
                                early = turn_end.WorkerEvent(job.launch.native_id, reply="DONE wrong")
                                self.assertEqual(turn_end.handle(early), turn_end.TurnOutcome.NO_DONE)
                                done = turn_end.WorkerEvent(job.launch.native_id, native_stop={"transcript_path": str(transcript)})
                                self.assertEqual(turn_end.handle(done), turn_end.TurnOutcome.DONE)
                            saved = f"The fixture completed.\nDONE {job.id}"
                            self.assertEqual(staff.document_job_reply(caller.id, job.id),
                                             staff.DocumentJobReply("completed", saved))
                            final = invoke_cli(assign, assign.main, args, environment, checkout)
                            self.assertEqual((final.returncode, final.stdout.strip()), (0, saved))
        self.assertEqual(len(set(launches)), 18)
        self.assertEqual(policy.call_count, 18)

    def run_document_command(self, caller: staff.StaffRow | dict[str, str], *arguments: str, cwd: Path,
                             start: Callable[[Path, staff.DocumentJobCaller], astra_work.DocumentJob] = launched_job,
                             ) -> subprocess.CompletedProcess[str]:
        """Run the command line of the designer and reviewer commands with no native client."""
        def account(settings: models_registry.LaunchSettings) -> member_launch.ConfiguredLaunch:
            return member_launch.ConfiguredLaunch(NumberedAccountLabel(settings.kind, 9),
                member_launch.ModelId(settings.model), member_launch.Effort(settings.effort))

        session = {"CODEX_THREAD_ID": caller.current_session} if isinstance(caller, staff.StaffRow) else caller
        environment = {**os.environ, "HERDR_PANE_ID": "w1:p0", "CLAUDE_CODE_SESSION_ID": "", **session}
        with (patch.object(assign, "require_live_director"),
              patch.object(member_launch, "document_job_account", side_effect=account),
              patch.object(member_launch, "live_worker_account", side_effect=account),
              patch.object(herdr, "shared_session", return_value="fixture-herdr"),
              patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value={"pane_id": "w1:p0", "workspace_id": "w1"}),
              patch.object(document_job, "start_document_job", side_effect=start)):
            return invoke_cli(assign, assign.main, list(arguments), environment, cwd)

    def command_job(self, result: subprocess.CompletedProcess[str]) -> tuple[Path, astra_work.DocumentJob]:
        """Read the one job that a command started."""
        self.assertEqual(result.returncode, 0, result.stderr)
        folder, = [path.parent for path in astra_work.document_jobs_root().glob(f"*/{astra_work.JOB_FILE}")
                   if path.parent.name in result.stdout]
        return folder, astra_work.read_document_job(folder)

    def test_reviewer_command_uses_the_reviewer_profile(self) -> None:
        caller = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-producer")
        document = self.root.resolve() / "plan.md"
        _ = document.write_text("# Plan\n")
        registry = Path(os.environ["CONF_DIR"]) / "models.conf"
        for profile, expected in (("codex:gpt-test:high", ("codex", "gpt-test", "high")),
                                  ("claude:opus:high", ("claude", "opus", "high"))):
            with self.subTest(profile=profile):
                _ = write_registry(registry, {"roles": {"designer": "claude:opus:medium", "design_reviewer": profile}})
                result = self.run_document_command(caller, "--role", "reviewer", "--document", document.name,
                                                   "--focus", "the rollout order", cwd=document.parent)
                _, job = self.command_job(result)
                self.assertEqual((job.profile.family, job.profile.model, job.profile.effort), expected)
                self.assertEqual((job.brief.role, job.brief.plan_paths), ("reviewer", ()))
                self.assertEqual([item.path for item in job.brief.documents], [str(document)])
                self.assertIn(str(document), job.brief.prompt)
                self.assertIn("focus on: the rollout order", job.brief.prompt)

    def test_designer_command_uses_the_designer_profile_and_can_write_the_document(self) -> None:
        caller = fixture_member("test_unit", name=f"i1716-{uuid4().hex[:8]}-unit",
                                parent=fixture_member("test_showrunner", name=f"i1716-{uuid4().hex[:8]}-showrunner").id)
        root = self.root.resolve()
        registry = Path(os.environ["CONF_DIR"]) / "models.conf"
        saved = root / "saved.md"
        _ = saved.write_text("# Design\n")
        elsewhere = root / "elsewhere"
        elsewhere.mkdir()
        for document, cwd, profile, expected in (
            (saved, root, "claude:opus:high", ("claude", "opus", "high")),
            (root / "new.md", elsewhere, "codex:gpt-test:high", ("codex", "gpt-test", "high")),
        ):
            with self.subTest(document=document.name):
                _ = write_registry(registry, {"roles": {"designer": profile, "design_reviewer": "claude:sonnet:medium"}})
                result = self.run_document_command(caller, "--role", "designer", "--document", str(document),
                                                   "--focus", "the page layout", cwd=cwd)
                _, job = self.command_job(result)
                self.assertEqual((job.profile.family, job.profile.model, job.profile.effort), expected)
                self.assertEqual((job.brief.role, job.brief.plan_paths), ("designer", (str(document),)))
                self.assertEqual(job.brief.checkout, str(root))
                self.assertEqual(job.brief.documents[0].digest == "absent", document != saved)
                self.assertIn("focus on: the page layout", job.brief.prompt)

    def test_document_command_records_the_unit_phase(self) -> None:
        caller = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-producer")
        root = self.root.resolve()
        document = root / "note.md"
        _ = document.write_text("# Note\n")
        run = root / "phase-run"
        run.mkdir()
        history = run / "history.jsonl"
        _ = (run / unit_runs.STATE_FILE).write_text(json.dumps({
            "run_id": "fixture-run", "history_file": str(history),
            "open_phases": [{"id": "2", "instance_id": "fixture-instance", "status": "active"}],
        }))
        _ = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf", {"roles": {"design_reviewer": "claude:opus:high"}})
        command = ("--role", "reviewer", "--document", document.name)
        for options, reason in ((("--phase", "2"), "--session-dir and --phase together"),
                                (("--session-dir", str(run)), "--session-dir and --phase together"),
                                (("--session-dir", str(run), "--phase", "99"), "99")):
            with self.subTest(options=options):
                refused = self.run_document_command(caller, *command, *options, cwd=root)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn(reason, refused.stderr)
        result = self.run_document_command(caller, *command, "--session-dir", str(run), "--phase", "2", cwd=root)
        folder, _ = self.command_job(result)
        header = astra_work.read_header(folder / "brief.md")
        assert isinstance(header, astra_work.AstraWork)
        self.assertEqual(header.work, astra_work.PhaseWork(str(run), "fixture-run", "2", "fixture-instance", str(history)))
        self.assertEqual((header.role, header.document), ("astra-reviewer", str(document)))

    def test_producer_reviewer_command_reserves_its_paths_after_the_profile_is_read(self) -> None:
        caller = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-producer")
        root = self.root.resolve()
        document = root / "plan.md"
        _ = document.write_text("# Plan\n")
        paths = root / "paths"
        _ = paths.write_text("notes.md\n")
        registry = Path(os.environ["CONF_DIR"]) / "models.conf"
        command = ("--role", "reviewer", "--document", document.name, "--paths", str(paths))
        with patch.object(staff, "reserve_document_job_host", wraps=staff.reserve_document_job_host) as reserve:
            _ = write_registry(registry, {"roles": {"design_reviewer": "claude:opus:high"}})
            claude = self.run_document_command(caller, *command, cwd=root)
            self.assertIn("Claude reviewers cannot use --paths.", claude.stderr)
            with patch.object(document_job, "document_job_profile", side_effect=ValueError("No profile.")):
                unread = self.run_document_command(caller, *command, cwd=root)
            self.assertIn("No profile.", unread.stderr)
            reserve.assert_not_called()
            _ = write_registry(registry, {"roles": {"design_reviewer": "codex:gpt-test:high"}})
            _, job = self.command_job(self.run_document_command(caller, *command, cwd=root))
        self.assertEqual(job.brief.plan_paths, (str(root / "notes.md"),))
        self.assertIn(f"Write only these files with the plan tools: {root / 'notes.md'}.", job.brief.prompt)
        self.assertNotIn("Only read.", job.brief.prompt)

    def test_saved_job_of_the_old_command_gives_its_result(self) -> None:
        caller = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-producer")
        other = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-other")
        root = self.root.resolve()
        _ = self.enterContext(patch.object(unit_runs, "ASTRA_RUN_ROOT", root / "runs"))
        folder = root / "runs" / "consultation-old"
        header = astra_work.header_line(astra_work.AstraWork("astra-reviewer", str(folder), str(root / "plan.md"),
            datetime.now(timezone.utc).isoformat(), str(folder / "review.md"), astra_work.StandaloneWork()))
        brief = astra_work.DocumentBrief(caller.id, str(folder), "reviewer", "", str(root), header + "\nReview.", (), ())
        job = astra_work.reserve_document_job(folder, brief, astra_work.JobProfile("codex", "gpt-6-astra", "xhigh", "", "codex1"))
        _ = (folder / "brief.md").write_text(brief.prompt)
        self.assertIsInstance(astra_work.read_header(folder / "brief.md"), astra_work.AstraWork)
        command = ("--role", "reviewer", "--request-id", str(folder))
        pending = self.run_document_command(caller, *command, cwd=root)
        self.assertEqual(pending.returncode, 0, pending.stderr)
        self.assertIn(f"Document job {job.id} is pending.", pending.stdout)
        self.assertIn(f"assign.sh --role reviewer --request-id {folder}", pending.stdout)
        astra_work.write_document_job(folder, replace(job, outcome=astra_work.DocumentJobOutcome(
            "completed", "Saved review.", f"document-job:{job.id}", accepted=True, cleaned=True)))
        result = self.run_document_command(caller, *command, cwd=root)
        self.assertEqual((result.returncode, result.stdout), (0, "Saved review.\n"), result.stderr)
        refused = self.run_document_command(other, *command, cwd=root)
        self.assertNotEqual(refused.returncode, 0)
        self.assertNotIn("Saved review.", refused.stdout)

    def test_document_command_refuses_a_session_with_no_native_id(self) -> None:
        document = self.root / "plan.md"
        _ = document.write_text("# Plan\n")
        caller = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-producer")
        with patch.object(staff, "runtime_id", return_value=""):
            result = self.run_document_command(caller, "--role", "reviewer", "--document", str(document), cwd=self.root)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("The native ID of this session is not readable.", result.stderr)
        self.assertIn("Run the command again outside the sandbox.", result.stderr)

    def session_environment(self, name: str) -> dict[str, str]:
        """Name a native Codex session with no staff row."""
        return {"CODEX_THREAD_ID": fixture_runtime_id(name)}

    def design_document(self) -> tuple[Path, tuple[str, ...]]:
        _ = fixture_member("producer", name="other-producer")
        document = self.root.resolve() / "plan.md"
        _ = document.write_text("# Plan\n")
        _ = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf", {"roles": {"designer": "claude:opus:high"}})
        return document, ("--role", "designer", "--document", str(document))

    def test_refused_start_leaves_the_document_free_for_another_session(self) -> None:
        document, command = self.design_document()
        now = datetime.now(timezone.utc)
        hold = hold_registry.Hold("fixture", "workers", "No workers.", document, now.date(), now, now + timedelta(hours=1))
        cases: tuple[tuple[str, bool, hold_registry.Hold | None, dict[str, str], str], ...] = (
            ("mode", True, None, {}, quota_state.NO_WORKER_START),
            ("hold", False, hold, {}, hold.refusal()),
            ("pane", False, None, {"HERDR_PANE_ID": ""}, "The document job has no caller pane."))
        for name, mode, active, environment, reason in cases:
            with self.subTest(name=name):
                with (patch.object(quota_state, "no_worker_mode", return_value=mode),
                      patch.object(worker_panes, "start_hold", return_value=active)):
                    refused = self.run_document_command({**self.session_environment(f"{name}-first"), **environment}, *command,
                                                        cwd=self.root, start=document_job.start_document_job)
                self.assertEqual(refused.returncode, 2)
                self.assertIn(reason, refused.stderr)
                started = self.run_document_command(self.session_environment(f"{name}-second"), *command, cwd=self.root)
                _, job = self.command_job(started)
                self.assertEqual(job.brief.plan_paths, (str(document),))
                self.assertTrue(staff.publish_document_job_reply(staff.StaffId(job.brief.caller),
                    staff.DocumentJobHostProof(remote.local_machine(), job.brief.digest), job.id,
                    staff.DocumentJobReply("completed", "The design is complete.")))

    def test_start_error_with_no_client_ends_the_job_and_frees_the_document(self) -> None:
        _, command = self.design_document()

        def fail(_folder: Path, _caller: staff.DocumentJobCaller) -> astra_work.DocumentJob:
            raise ValueError("The fixture start failed.")

        def not_started(folder: Path, _caller: staff.DocumentJobCaller) -> astra_work.DocumentJob:
            return astra_work.read_document_job(folder)

        for name, start, reason in (("error", fail, "The fixture start failed."),
                                    ("no-client", not_started, "The document job client did not start.")):
            with self.subTest(name=name):
                environment = self.session_environment(name)
                failed = self.run_document_command(environment, *command, "--request-id", name, cwd=self.root, start=start)
                self.assertEqual(failed.returncode, 2, failed.stdout)
                self.assertIn(reason, failed.stderr)
                self.assertIn("The job ended as interrupted.", failed.stderr)
                caller = staff.StaffId(environment["CODEX_THREAD_ID"])
                identity = astra_work.document_job_id(caller, name)
                self.assertEqual(staff.document_job_reply(caller, identity), staff.DocumentJobReply("interrupted", reason))
                saved = self.run_document_command(environment, "--role", "designer", "--request-id", name, cwd=self.root)
                self.assertEqual(saved.stdout, reason + "\n", saved.stderr)
        _ = self.command_job(self.run_document_command(self.session_environment("next"), *command, cwd=self.root))

    def test_lost_publish_answer_starts_no_client_and_shows_the_saved_reply(self) -> None:
        document, command = self.design_document()
        environment = self.session_environment("lost-publish")
        publish = staff.publish_document_job_reply

        def fail(_folder: Path, _caller: staff.DocumentJobCaller) -> astra_work.DocumentJob:
            raise ValueError("The fixture start failed.")

        def lose_answer(caller: staff.StaffId, source: staff.StaffId | staff.DocumentJobHostProof, job_id: str,
                        reply: staff.DocumentJobReply) -> bool:
            _ = publish(caller, source, job_id, reply)
            raise staff.StaffUnreachable("natedev")

        request = ("--role", "designer", "--request-id", "lost-publish")
        with patch.object(staff, "publish_document_job_reply", side_effect=lose_answer):
            lost = self.run_document_command(environment, *command, "--request-id", "lost-publish", cwd=self.root, start=fail)
        self.assertEqual(lost.returncode, 2, lost.stdout)
        self.assertIn(f"Run `~/.claude/scripts/direct/assign.sh {' '.join(request)}`", lost.stderr)
        # The document is free, so another session holds it before the retry.
        _, other = self.command_job(self.run_document_command(self.session_environment("next"), *command, cwd=self.root))
        self.assertEqual(other.brief.plan_paths, (str(document),))
        start = Mock(side_effect=launched_job)
        saved = self.run_document_command(environment, *request, cwd=self.root, start=start)
        start.assert_not_called()
        self.assertEqual((saved.returncode, saved.stdout),
                         (document_job.outcome_exit_code("interrupted"), "The fixture start failed.\n"), saved.stderr)
        identity = astra_work.document_job_id(staff.StaffId(environment["CODEX_THREAD_ID"]), "lost-publish")
        job = astra_work.read_document_job(astra_work.job_folder(identity))
        assert isinstance(job.outcome, astra_work.DocumentJobOutcome)
        self.assertEqual((job.outcome.status, job.outcome.reply), ("interrupted", "The fixture start failed."))

    def test_lost_reservation_reply_names_the_command_that_continues_the_job(self) -> None:
        document, command = self.design_document()
        environment = self.session_environment("lost-reply")
        reserve = staff.reserve_document_job_host

        def lose_reply(caller: staff.DocumentJobCaller, job_id: str, digest: str, host: str, *, request_digest: str = "",
                       plan_paths: tuple[str, ...] = ()) -> str:
            _ = reserve(caller, job_id, digest, host, request_digest=request_digest, plan_paths=plan_paths)
            raise staff.StaffUnreachable("natedev")

        with patch.object(staff, "reserve_document_job_host", side_effect=lose_reply):
            lost = self.run_document_command(environment, *command, cwd=self.root)
        self.assertEqual(lost.returncode, 2)
        matched = re.search(r"Run `~/.claude/scripts/direct/assign.sh --role designer --request-id (designer-[0-9a-f]{32})` to continue the job.",
                            lost.stderr)
        assert matched is not None, lost.stderr
        self.assertIn(f"The request ID is {matched[1]}.", lost.stderr)
        # The command prints the request before the reservation.
        self.assertIn(f"The request ID is {matched[1]}. Run `~/.claude/scripts/direct/assign.sh", lost.stdout)
        continued = self.run_document_command(environment, "--role", "designer", "--request-id", matched[1], cwd=self.root)
        self.assertEqual(continued.stdout.count("assign.sh"), 1, continued.stdout)
        _, job = self.command_job(continued)
        self.assertEqual((job.brief.request_id, job.brief.plan_paths), (matched[1], (str(document),)))

    def test_document_command_refuses_a_staff_session_with_no_proved_owner(self) -> None:
        unit = fixture_member("unit", name="job-unit", parent=fixture_member("showrunner", name="job-showrunner").id)
        self.assertEqual(document_job.verified_document_job_caller(staff.snapshot(), unit.current_session), unit)
        fenced = replace(unit, ownership=staff.RecordedOwnership(1, "claude", "natedev", fenced=True))
        record = replace(staff.snapshot(), rows=(fenced,))
        self.assertIsInstance(staff.resolve_native_owner(record, unit.current_session), staff.OwnerFenced)
        with self.assertRaisesRegex(worker_admission.AdmissionRefused, "Document jobs require a verified producer, showrunner or unit."):
            _ = document_job.verified_document_job_caller(record, unit.current_session)

    def test_notice_stays_pending_while_the_caller_session_has_a_staff_row(self) -> None:
        folder, job = self.session_job("staffed")
        parent = fixture_member("showrunner", name="job-showrunner")
        _ = fixture_worker("job-worker", parent.id, runtime_id=job.brief.caller)
        pending = folder.parent / "pending" / job.id
        failed = subprocess.CompletedProcess([], 1, "", "no live session")
        with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage")}),
              patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane("w1:p1")),
              patch.object(process_start, "process_start", return_value=process_start.Gone()),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(subprocess, "run", return_value=failed) as relay):
            document_job.retry_document_jobs()
        self.assertTrue(relay.called)
        self.assertTrue(pending.is_file())

    def test_document_command_starts_a_job_for_a_session_with_no_staff_row(self) -> None:
        root = self.root.resolve()
        document = root / "plan.md"
        _ = document.write_text("# Plan\n")
        _ = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf",
                           {"roles": {"designer": "claude:opus:high", "design_reviewer": "codex:gpt-test:high"}})
        _ = fixture_member("producer", name="other-producer")
        before = staff.snapshot().rows
        callers: tuple[tuple[staff.NativeFamily, str], ...] = (("claude", "designer"), ("codex", "reviewer"))
        for family, role in callers:
            with self.subTest(family=family, role=role):
                native = fixture_runtime_id(f"no-row-{family}")
                environment = {"HERDR_PANE_ID": "w1:p0", "CODEX_THREAD_ID": native if family == "codex" else ""}
                with patch.object(staff, "runtime_id", return_value=native):
                    result = self.run_document_command(environment, "--role", role, "--document", str(document),
                                                       "--request-id", f"no-row-{role}", cwd=root)
                    folder, job = self.command_job(result)
                    self.assertEqual(job.brief.caller, native)
                    self.assertEqual(job.brief.caller_address, SessionAddress(family, native))
                    self.assertIn(f"The reply is saved in {folder / astra_work.JOB_FILE}", result.stdout)
                    self.assertTrue(result.stdout.startswith(f"The request ID is no-row-{role}. Run "), result.stdout)
                    self.assertEqual(result.stdout.count("assign.sh"), 1, result.stdout)
                    astra_work.write_document_job(folder, replace(job, outcome=astra_work.DocumentJobOutcome(
                        "completed", "Saved reply.", f"document-job:{job.id}", accepted=True, cleaned=True)))
                    saved = self.run_document_command(environment, "--role", role, "--request-id", f"no-row-{role}", cwd=root)
                self.assertEqual((saved.returncode, saved.stdout), (0, "Saved reply.\n"), saved.stderr)
        self.assertEqual(staff.snapshot().rows, before)

    def session_job(self, request: str, *, family: staff.NativeFamily = "claude") -> tuple[Path, astra_work.DocumentJob]:
        """Save a started job whose caller has no staff row."""
        if not staff.record_path().exists():
            _ = fixture_member("producer", name="other-producer")
        address = SessionAddress(family, fixture_runtime_id(f"{request}-caller"))
        caller = SessionCaller(address)
        brief = astra_work.DocumentBrief(caller.id, request, "reviewer", "", str(self.root), "Review.", (), (),
                                         caller_address=address)
        folder = astra_work.job_folder(astra_work.document_job_id(caller.id, request))
        job = astra_work.reserve_document_job(folder, brief, astra_work.JobProfile("claude", "opus", "high", "", "claude1"))
        self.assertEqual(staff.reserve_document_job_host(caller, job.id, brief.digest, "natedev"), "natedev")
        native = fixture_runtime_id(job.name)
        launch = astra_work.JobLaunchProved("natedev", datetime.now(timezone.utc).isoformat(), "fixture-herdr", str(self.root),
                                            native, "w1:p1", "fixture-terminal", str(self.root), 123)
        job = replace(job, launch=launch)
        astra_work.write_document_job(folder, job)
        pending = folder.parent / "pending" / job.id
        pending.parent.mkdir(exist_ok=True)
        _ = pending.write_text(str(folder) + "\n")
        _ = (folder / "brief.md").write_text(brief.prompt)
        return folder, job

    def test_job_with_no_staff_row_ends_interrupted_when_its_pane_is_gone(self) -> None:
        callers: tuple[tuple[staff.NativeFamily, str], ...] = (("claude", "session"), ("codex", "codex"))
        for family, prefix in callers:
            with self.subTest(family=family):
                folder, job = self.session_job(f"pane-gone-{family}", family=family)
                pending = folder.parent / "pending" / job.id
                sent = subprocess.CompletedProcess([], 0, "SENT: fixture\n", "")
                with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage")}),
                      patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
                      patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane("w1:p1")),
                      patch.object(process_start, "process_start", return_value=process_start.Gone()),
                      patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation(family, (1,))) as observed,
                      patch.object(subprocess, "run", return_value=sent) as relay):
                    document_job.retry_document_jobs()
                    document_job.retry_document_jobs()
                observed.assert_called_once_with(job.brief.caller, family)
                relay.assert_called_once()
                command = cast(list[str], relay.call_args.args[0])
                self.assertEqual(command[command.index("--to") + 1], f"{prefix}:{job.brief.caller}")
                self.assertNotIn("--recipient-kind", command)
                self.assertIn("Document job interrupted.", command[command.index("--text") + 1])
                text = "The document job stopped before it returned a reply."
                self.assertEqual(staff.document_job_reply(staff.StaffId(job.brief.caller), job.id),
                                 staff.DocumentJobReply("interrupted", text))
                self.assertEqual(astra_work.read_document_job(folder).outcome, astra_work.DocumentJobOutcome(
                    "interrupted", text, f"document-job:{job.id}", accepted=True, cleaned=True))
                self.assertFalse(pending.exists())

    def test_turn_end_saves_the_reply_of_a_job_with_no_staff_row(self) -> None:
        folder, job = self.session_job("turn-end")
        before = staff.snapshot().rows
        assert isinstance(job.launch, astra_work.JobLaunchProved)
        reply = f"The review is complete.\nDONE {job.id}"
        sent = subprocess.CompletedProcess([], 0, "SENT: fixture\n", "")
        with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage"), member_launch.DOCUMENT_JOB_ENV: str(folder)}),
              patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane("w1:p1")),
              patch.object(process_start, "process_start", return_value=process_start.Gone()),
              patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (1,))),
              patch.object(subprocess, "run", return_value=sent) as relay):
            other = turn_end.WorkerEvent(fixture_runtime_id("another-session"), reply=reply)
            self.assertEqual(turn_end.handle(other), turn_end.TurnOutcome.IGNORED)
            self.assertEqual(turn_end.handle(turn_end.WorkerEvent(job.launch.native_id, reply=reply)), turn_end.TurnOutcome.DONE)
        relay.assert_called_once()
        self.assertEqual(staff.document_job_reply(staff.StaffId(job.brief.caller), job.id), staff.DocumentJobReply("completed", reply))
        self.assertEqual(staff.snapshot().rows, before)

    def test_notice_stops_only_when_the_caller_session_is_proved_ended(self) -> None:
        for observed, kept in ((herdr.StoppedConversation(), False), (herdr.UnknownConversation("fixture"), True)):
            with self.subTest(observed=observed):
                folder, job = self.session_job(f"ended-{kept}")
                pending = folder.parent / "pending" / job.id
                failed = subprocess.CompletedProcess([], 1, "", "no live session")
                with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage")}),
                      patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
                      patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane("w1:p1")),
                      patch.object(process_start, "process_start", return_value=process_start.Gone()),
                      patch.object(herdr, "read_conversation", return_value=observed),
                      patch.object(subprocess, "run", return_value=failed) as relay):
                    document_job.retry_document_jobs()
                self.assertEqual(relay.called, kept)
                self.assertEqual(pending.exists(), kept)
                outcome = astra_work.read_document_job(folder).outcome
                assert isinstance(outcome, astra_work.DocumentJobOutcome)
                self.assertEqual((outcome.status, outcome.cleaned, outcome.accepted), ("interrupted", True, False))

    def test_client_of_a_session_caller_gets_the_brief_and_no_staff_row(self) -> None:
        folder, started = self.session_job("bind")
        assert isinstance(started.launch, astra_work.JobLaunchProved)
        native = started.launch.native_id
        attempt = astra_work.JobLaunchUnproved("natedev", started.launch.started_at, "fixture-herdr", str(self.root))
        astra_work.write_document_job(folder, replace(started, launch=attempt))
        pane: pane_reader.PaneIdentity = {"pane_id": "w1:p1", "workspace_id": "w1", "label": started.name,
                                    "terminal_id": "fixture-terminal", "session_id": native}
        process = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(native), "fixture-start", {})
        prompts: list[str] = []

        def prompt(_pane: str, text: str, *, target: str, on_submission: herdr.TrackedPromptSubmission) -> None:
            self.assertEqual(target, native)
            on_submission()
            prompts.append(text)

        before = staff.snapshot().rows
        address = started.brief.caller_address
        assert isinstance(address, SessionAddress)
        with (patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
              patch.object(pane_reader.HerdrReader, "panes", return_value=[pane]),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane),
              patch.object(document_job, "verify_document_job_policy"),
              patch.object(herdr.Herdr, "foreground_launch", return_value=herdr.ForegroundLaunch(process, 123, str(self.root.resolve()), [])),
              patch.object(herdr.Herdr, "prompt", side_effect=prompt)):
            job = document_job.start_document_job(folder, SessionCaller(address))
        self.assertIsInstance(job.launch, astra_work.JobBriefSubmitting)
        self.assertEqual(prompts, ["Review."])
        self.assertEqual(staff.snapshot().rows, before)

    def test_session_caller_cannot_start_the_job_of_a_staff_member(self) -> None:
        caller = fixture_member("test_producer", name=f"i1716-{uuid4().hex[:8]}-producer")
        brief = astra_work.DocumentBrief(caller.id, "staff", "reviewer", "", str(self.root), "Review.", (), ())
        self.assertEqual(brief.caller_address, StaffCaller())
        folder = astra_work.job_folder(astra_work.document_job_id(caller.id, "staff"))
        _ = astra_work.reserve_document_job(folder, brief, astra_work.JobProfile("claude", "opus", "high", "", "claude1"))
        session = SessionCaller(SessionAddress("claude", str(caller.id)))
        with self.assertRaisesRegex(ValueError, "The caller of the document job must have its staff row."):
            _ = document_job.start_document_job(folder, session)

    def test_completed_and_interrupted_jobs_keep_usage_and_one_notice_on_both_families(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "staff.conf",
                                 "# range: 1..\ndelivery_receipt_days=7\n")
        prefix = f"i1716-{uuid4().hex[:8]}"
        parent = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        begun = datetime.fromisoformat("2026-10-10T21:34:57+00:00")
        parent = staff.publish_owner(parent, parent.current_session, "claude", "natedev", started_at=begun)
        checkout = self.root.resolve() / "checkout"
        checkout.mkdir()
        plan = checkout / "plan.md"
        _ = plan.write_text("# Caller plan\n")
        unrelated = self.root / "ordinary-worker.jsonl"
        _ = unrelated.write_text("Ordinary worker session.\n")
        state = self.root / "usage"
        receipt_folder = state / "document-usage"
        families: tuple[staff.NativeFamily, ...] = ("claude", "codex")
        cases: tuple[tuple[Literal["completed", "interrupted"], collect.JobUsageOutcome], ...] = (
            ("completed", collect.JobUsageOutcome.COMPLETED), ("interrupted", collect.JobUsageOutcome.INTERRUPTED))
        for family in families:
            for outcome, usage_outcome in cases:
                with self.subTest(family=family, outcome=outcome):
                    brief = astra_work.DocumentBrief(parent.id, f"{family}-{outcome}", "reviewer", "",
                        str(checkout), "Review the plan.", (astra_work.job_revision(checkout, plan.name),), ())
                    folder = astra_work.job_folder(astra_work.document_job_id(brief.caller, brief.request_id))
                    profile = astra_work.JobProfile(family, "fixture", "high", "", f"{family}1")
                    job = astra_work.reserve_document_job(folder, brief, profile)
                    _ = (folder / "brief.md").write_text(brief.prompt)
                    done = f"The job finished.\nDONE {job.id}"
                    account = folder / "native"
                    store = account / ("projects" if family == "claude" else "sessions")
                    store.mkdir(parents=True)
                    native = staff.native_id(fixture_runtime_id(job.name))
                    source = store / f"{native}.jsonl"
                    if family == "codex":
                        source = store / f"rollout-{native}.jsonl"
                        _ = CollectorFixture().write_codex_session(source, native)
                        records = source.read_text().splitlines()
                        records.insert(1, json.dumps({"type": "event_msg", "payload": {"type": "task_started"}}))
                        records.insert(2, json.dumps({"type": "event_msg", "payload": {
                            "type": "user_message", "message": brief.prompt}}))
                        records.append(json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "message": done}}))
                        records.append(json.dumps({"type": "event_msg", "payload": {"type": "task_complete"}}))
                        _ = source.write_text("\n".join(records) + "\n")
                    else:
                        user = {"type": "user", "message": {"content": brief.prompt}}
                        assistant = {"type": "assistant", "timestamp": begun.isoformat(),
                            "requestId": "job-request", "message": {"id": "job-reply", "model": "claude-opus-4-6",
                            "usage": {"input_tokens": 11, "output_tokens": 13},
                            "content": [{"type": "text", "text": done}]}}
                        _ = source.write_text(json.dumps(user) + "\n" + json.dumps(assistant) + "\n")
                    turns = [event for event in collect.read_file("natedev", source, family, 0)
                             if isinstance(event, collect.Turn)]
                    self.assertEqual(len(turns), 1)
                    launch = astra_work.JobLaunchProved("natedev", begun.isoformat(), "fixture-herdr", str(account),
                        native, "w1:p1", "fixture-terminal", str(store), pid=123)
                    astra_work.write_document_job(folder, replace(job, launch=launch))
                    _ = staff.publish_document_job(parent, native, job.name, staff.SessionHome(account),
                        staff.NativeOwnerStart(family, "natedev", begun), job.id, brief.role)
                    pending = astra_work.document_jobs_root() / "pending" / job.id
                    pending.parent.mkdir(exist_ok=True)
                    _ = pending.write_text(str(folder) + "\n")
                    notice = f"document-job:{job.id}"
                    reply = ("The document job reached its idle limit.\n\nThe job finished.\nIncomplete reply."
                             if outcome == "interrupted" else done)
                    if outcome == "interrupted":
                        _ = source.write_text(source.read_text().replace(f"DONE {job.id}", "Incomplete reply."))
                        os.utime(source, (begun.timestamp(), begun.timestamp()))
                    self.assertFalse(document_job.save_document_job_outcome(folder, "stale-native", reply))
                    if outcome == "completed":
                        with (patch.dict(os.environ, {member_launch.DOCUMENT_JOB_ENV: str(folder)}),
                              patch.object(document_job, "recover_document_job", return_value=job)):
                            self.assertEqual(turn_end.handle(turn_end.WorkerEvent("stale-native", reply=reply)),
                                             turn_end.TurnOutcome.IGNORED)
                            self.assertEqual(turn_end.handle(turn_end.WorkerEvent(native, reply=reply)), turn_end.TurnOutcome.DONE)
                            self.assertEqual(turn_end.handle(turn_end.WorkerEvent(native, reply="Duplicate hook.")),
                                             turn_end.TurnOutcome.DONE)

                    caller = staff.resolve_owner(staff.snapshot(), parent.id)
                    assert isinstance(caller, staff.StaffOwner)
                    reservation = staff.reserve_delivery(caller, notice)
                    assert isinstance(reservation, staff.DeliveryReservation)
                    self.assertTrue(staff.start_delivery(reservation))
                    self.assertTrue(staff.mark_delivery_proof(reservation, "accepted"))
                    sent = subprocess.CompletedProcess([], 0, "SKIPPED: the earlier copy has durable acceptance\n", "")
                    with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(state)}),
                          patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
                          patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane(launch.pane)),
                          patch.object(process_start, "process_start", return_value=process_start.Gone()),
                          patch.object(document_job, "start_document_job", side_effect=AssertionError("cleanup started a replacement")),
                          patch.object(subprocess, "run", return_value=sent) as relay):
                        saved = document_job.recover_document_job(folder)
                        assert isinstance(saved.outcome, astra_work.DocumentJobOutcome)
                        self.assertEqual(saved.outcome, astra_work.DocumentJobOutcome(outcome, reply, notice, cleaned=True))
                        self.assertTrue(pending.is_file())
                        self.assertTrue(account.exists())
                        self.assertEqual((folder / "transcript" / source.name).read_bytes(), source.read_bytes())
                        self.assertIsNone(staff.snapshot().by_current_session(native))
                        usage = collect.read_job_usage(job.id, folder=receipt_folder)
                        self.assertEqual(usage.outcome, usage_outcome)
                        self.assertEqual([turn.tokens for turn in usage.turns], [turn.tokens for turn in turns])
                        self.assertIsInstance(usage.capture, collect.CompleteJobUsage if outcome == "completed" else collect.UnmeasuredJobInterval)
                        next_native = staff.native_id(fixture_runtime_id(f"{job.name}-caller"))
                        parent = staff.publish_owner(parent, next_native, "claude", "natedev", started_at=datetime.now(timezone.utc))
                        document_job.retry_document_jobs()
                        self.assertEqual(astra_work.read_document_job(folder), saved)
                        self.assertTrue(pending.is_file())
                        self.assertTrue(staff.confirm_delivery(reservation))
                        document_job.retry_document_jobs()
                        self.assertFalse(pending.exists())
                        self.assertEqual(relay.call_count, 2)
                        for call in relay.call_args_list:
                            command = cast(list[str], call.args[0])
                            self.assertEqual(command[command.index("--delivery-id") + 1], notice)
                            self.assertEqual(command[command.index("--to") + 1], parent.id)
                    self.assertEqual(collect.read_job_usage(job.id, folder=receipt_folder), usage)
                    saved = astra_work.read_document_job(folder)
                    assert isinstance(saved.outcome, astra_work.DocumentJobOutcome)
                    self.assertTrue(saved.outcome.accepted)
        self.assertEqual(plan.read_text(), "# Caller plan\n")
        self.assertEqual(unrelated.read_text(), "Ordinary worker session.\n")

    def test_brief_proves_through_a_linked_transcript_folder(self) -> None:
        parent = fixture_member("test_showrunner", name=f"i1716-{uuid4().hex[:8]}-parent")
        stores: tuple[tuple[staff.NativeFamily, str], ...] = (("codex", "sessions"), ("claude", "projects"))
        for family, folder_name in stores:
            with self.subTest(family=family):
                brief = astra_work.DocumentBrief(parent.id, f"linked-{family}", "reviewer", "",
                                                str(self.root), "Read the plan.", (), ())
                folder = astra_work.job_folder(astra_work.document_job_id(brief.caller, brief.request_id))
                profile = astra_work.JobProfile(family, "fixture", "high", "", f"{family}2")
                job = astra_work.reserve_document_job(folder, brief, profile)
                native = fixture_runtime_id(job.name)
                shared = self.root / f"shared-{folder_name}"
                home = self.root / f"{family}2"
                home.mkdir()
                (home / folder_name).symlink_to(shared, target_is_directory=True)
                reply = f"The fixture reviewed the plan.\nDONE {job.id}"
                _ = (folder / "brief.md").write_text(brief.prompt)
                if family == "codex":
                    source = shared / "2026" / "12" / "17" / f"rollout-2026-12-17T09-15-16-{native}.jsonl"
                    _ = CollectorFixture().write_codex_session(source, native)
                    records = source.read_text().splitlines()
                    for event in ({"type": "task_started"}, {"type": "user_message", "message": brief.prompt},
                                  {"type": "agent_message", "message": reply}, {"type": "task_complete"}):
                        records.append(json.dumps({"type": "event_msg", "payload": event}))
                else:
                    source = shared / "-fixture-checkout" / f"{native}.jsonl"
                    source.parent.mkdir(parents=True)
                    archive = source.parent / "archive"
                    archive.mkdir()
                    _ = (archive / source.name).write_text("{}\n")
                    records = [json.dumps({"type": "user", "sessionId": native,
                                           "message": {"role": "user", "content": brief.prompt}}),
                               json.dumps({"type": "assistant", "sessionId": native,
                                           "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}})]
                _ = source.write_text("\n".join(records) + "\n")
                submitting = astra_work.JobBriefSubmitting(remote.local_machine(), "2026-12-17T14:15:13+00:00", "fixture-herdr",
                                                           str(home), native, "w1:p1", "fixture-terminal", "", 123)
                astra_work.write_document_job(folder, replace(job, launch=submitting))

                proved = document_job.document_job_at_stop(folder)

                assert isinstance(proved.launch, astra_work.JobLaunchProved)
                self.assertEqual(proved.launch.session_store, str(source.parent))
                self.assertEqual(document_job.document_job_reply(folder, proved, native, str(source)), reply)

    def test_completed_job_with_no_log_or_a_missing_turn_records_unmeasured_usage(self) -> None:
        parent = fixture_member("test_showrunner", name=f"i1716-{uuid4().hex[:8]}-parent")
        for partial_log in (False, True):
            with self.subTest(partial_log=partial_log):
                brief = astra_work.DocumentBrief(parent.id, f"usage-{partial_log}", "reviewer", "",
                                                str(self.root), "Read the plan.", (), ())
                folder = astra_work.job_folder(astra_work.document_job_id(brief.caller, brief.request_id))
                profile = astra_work.JobProfile("codex", "fixture", "high", "", "codex1")
                job = astra_work.reserve_document_job(folder, brief, profile)
                native = fixture_runtime_id(job.name)
                home = folder / "native"
                home.mkdir()
                started = datetime.fromisoformat("2026-10-10T21:34:57+00:00")
                _ = staff.reserve_document_job_host(parent, job.id, brief.digest, "natedev")
                _ = staff.publish_document_job(parent, staff.native_id(native), job.name, staff.SessionHome(home),
                    staff.NativeOwnerStart("codex", "natedev", started), job.id, "reviewer")
                launch = astra_work.JobLaunchProved("natedev", started.isoformat(), "fixture-herdr",
                                                   str(home), native, "w1:p1", "fixture-terminal", "", pid=123)
                astra_work.write_document_job(folder, replace(job, launch=launch))
                reply = f"DONE {job.id}"
                if partial_log:
                    _ = (folder / "brief.md").write_text(brief.prompt)
                    source = home / "sessions" / f"rollout-{native}.jsonl"
                    _ = CollectorFixture().write_codex_session(source, native)
                    records = source.read_text().splitlines()
                    records.insert(1, json.dumps({"type": "event_msg", "payload": {"type": "task_started"}}))
                    for event in ({"type": "task_complete"}, {"type": "task_started"},
                                  {"type": "user_message", "message": brief.prompt},
                                  {"type": "agent_message", "message": reply}, {"type": "task_complete"}):
                        records.append(json.dumps({"type": "event_msg", "payload": event}))
                    _ = source.write_text("\n".join(records) + "\n")
                self.assertTrue(document_job.save_document_job_outcome(folder, native, reply))
                with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage")}),
                      patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
                      patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane_reader.NoPane(launch.pane)),
                      patch.object(process_start, "process_start", return_value=process_start.Gone()),
                      patch.object(document_job, "_deliver_document_job_notice", return_value=True)):
                    saved = document_job.recover_document_job(folder)
                    usage = collect.read_job_usage(job.id)
                self.assertIsInstance(saved.outcome, astra_work.DocumentJobOutcome)
                self.assertIsInstance(usage.capture, collect.UnmeasuredJobInterval)
                self.assertEqual(len(usage.turns), int(partial_log))
