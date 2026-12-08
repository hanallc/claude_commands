"""Saved assignment headers retain phase identity without consulting live sessions."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, cast, override
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from scripts.astra import astra_work, design_roles  # noqa: E402
from scripts.accounts import accounts
from scripts.agents import member_launch
from scripts.direct import assign
from scripts.herdr import herdr, turn_end
from scripts.hooks import codex_hooks
from scripts.lib import models_registry
from scripts.lib.script_envelope import script_prompt
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.lib.stop_injection_test_support import InjectedStop, stop_once
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import session_records
from scripts.production import staff, worker
from scripts.production.cli_fixture import invoke_cli
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id
from scripts.usage import collect
from scripts.usage.collect_test_support import CollectorFixture
from scripts.whoami.note_file import NumberedAccountLabel

SCRIPT = Path(__file__).with_name("astra_work.py")


class AstraWorkTests(unittest.TestCase):
    root: Path = Path()
    run_directory: Path = Path()
    history: Path = Path()
    document: Path = Path()
    text_file: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.run_directory = self.root / "fixture-run"
        self.run_directory.mkdir()
        self.history = self.root / "history.jsonl"
        self.document = self.root / "design.md"
        _ = self.document.write_text("# Design\n", encoding="utf-8")
        self.text_file = self.root / "brief-source.md"
        _ = self.text_file.write_text("Read the design.\nAnswer each finding.\n", encoding="utf-8")
        self.write_progress()

    def write_progress(self) -> None:
        _ = (self.run_directory / "progress_history_state.json").write_text(json.dumps({
            "run_id": "durable-run-id", "history_file": str(self.history),
            "open_phases": [
                {"id": "3", "instance_id": "instance-three", "status": "active"},
                {"id": "4", "instance_id": "instance-four", "status": "active"},
            ],
            "phase": {"id": "5", "instance_id": "instance-five", "status": "completed"},
        }), encoding="utf-8")

    def test_concurrent_document_requests_bind_one_brief_and_profile(self) -> None:
        checkout = self.root.resolve()
        revision = astra_work.job_revision(checkout, self.document.name)
        brief = astra_work.DocumentBrief("fixture-caller", "design-001", "designer", "layout #1",
                                        str(checkout), self.text_file.read_text(), (revision,), (revision.path,))
        profile = astra_work.JobProfile("claude", "opus", "high", "", "claude1")
        journal = checkout / "job"
        both_ready = Barrier(2)

        def reserve(_index: int) -> astra_work.DocumentJob:
            _ = both_ready.wait(timeout=TEST_HANG_GUARD_SECS)
            return astra_work.reserve_document_job(journal, brief, profile)

        with ThreadPoolExecutor(max_workers=2) as execution:
            first, second = execution.map(reserve, range(2))

        self.assertEqual(first, second)
        self.assertEqual(first, astra_work.read_document_job(journal))
        self.assertEqual(first.id, astra_work.document_job_id(brief.caller, brief.request_id))
        self.assertIsInstance(first.launch, astra_work.JobLaunchNotStarted)
        self.assertEqual(first.brief.profile_name, "layout #1")
        self.assertEqual((first.brief.prior_findings, first.brief.rulings, first.brief.nate_decisions), ((), (), ()))
        updated_profile = replace(profile, model="sonnet")
        self.assertEqual(astra_work.reserve_document_job(journal, brief, updated_profile), first)
        _ = self.document.write_text("# Another revision\n")
        changed = replace(brief, documents=(astra_work.job_revision(checkout, self.document.name),))
        with self.assertRaisesRegex(ValueError, "different inputs"):
            _ = astra_work.reserve_document_job(journal, changed, profile)
        self.assertEqual(astra_work.read_document_job(journal), first)

    def test_document_job_journal_preserves_launch_and_outcome(self) -> None:
        checkout = self.root.resolve()
        brief = astra_work.DocumentBrief("fixture-caller", "review-001", "reviewer", "", str(checkout),
                                        "Review the plan.", (), (), prior_findings=("F001",),
                                        rulings=("Check the exact checkout.",), nate_decisions=("Keep the worker role.",))
        profile = astra_work.JobProfile("codex", "gpt-6-astra", "xhigh", "", "codex1")
        journal = checkout / "journal"
        saved = astra_work.reserve_document_job(journal, brief, profile)
        store = checkout / "private-native-store"
        launched = astra_work.JobLaunchUnproved("natedev", "2026-12-07T22:00:00+00:00", "fixture-herdr", str(store))
        proved = astra_work.JobLaunchProved(launched.host, launched.started_at, launched.herdr_session,
                                            launched.account_home, "native-id", "w1:p1", "terminal", str(store), pid=123)
        for state in (replace(saved, launch=launched), replace(saved, launch=proved),
                      replace(saved, launch=proved, outcome=astra_work.DocumentJobOutcome(
                          "interrupted", "The fixture stopped.", "notice-001", cleaned=True))):
            with self.subTest(launch=type(state.launch).__name__, outcome=type(state.outcome).__name__):
                astra_work.write_document_job(journal, state)
                self.assertEqual(astra_work.reserve_document_job(journal, brief, profile), state)
        path = journal / astra_work.JOB_FILE
        _ = path.write_text(path.read_text().replace("Review the plan.", "Review another plan."))
        with self.assertRaisesRegex(ValueError, "identity or brief changed"):
            _ = astra_work.read_document_job(journal)

    def test_document_revision_rejects_a_symlink_and_a_path_outside_the_checkout(self) -> None:
        checkout = self.run_directory.resolve()
        link = checkout / "linked.md"
        link.symlink_to(self.document)
        for path in (str(link), str(self.document)):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "canonical path"):
                _ = astra_work.job_revision(checkout, path)

    def test_empty_review_list_denies_checkout_reads_and_codex_shell_tools(self) -> None:
        checkout = self.root.resolve()
        folder = checkout / "job"
        brief = astra_work.DocumentBrief("consultation:fixture", "read-guard", "reviewer", "",
                                        str(checkout), "Inspect the brief.", (), ())
        profile = astra_work.JobProfile("codex", "gpt-6-astra", "xhigh", "", "codex1")
        _ = astra_work.reserve_document_job(folder, brief, profile)
        _ = (folder / "brief.md").write_text(brief.prompt)
        for tool, inputs in (("read_file", {"path": str(self.document)}), ("grep_files", {}),
                             ("shell_command", {"command": f"cat {folder / 'brief.md'}"})):
            with self.subTest(tool=tool):
                self.assertTrue(astra_work.document_job_tool_denial(folder, {
                    "tool_name": tool, "tool_input": inputs, "cwd": str(checkout)}, "codex"))
        self.assertEqual(astra_work.document_job_tool_denial(folder, {"tool_name": "read_file", "cwd": str(checkout),
            "tool_input": {"path": str(folder / "brief.md")}}, "codex"), "")

    def test_held_designer_guide_matches_main(self) -> None:
        expected = (
            "# Astra designer\n\n"
            "Writes the assigned design and revises it in the same thread. Answers each\n"
            "finding with a change or a cited disagreement.\n\n"
            "Does not accept its design, implement the feature, edit unassigned files,\n"
            "direct members, or settle a user process choice.\n\n"
        )
        self.assertEqual(design_roles.designer_instructions(), expected)

    def brief(self, phase: str = "4") -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SCRIPT), "brief", "--run-directory", str(self.run_directory),
                               "--phase", phase, "--member", "fixture-designer", "--document", str(self.document),
                               "--round", "2", "--text-file", str(self.text_file)],
                              env={**os.environ, "HOME": str(self.root)}, capture_output=True, text=True,
                              check=False, timeout=TEST_HANG_GUARD_SECS)

    def header_payload(self, path: Path) -> dict[str, object]:
        first = path.read_text(encoding="utf-8").splitlines()[0]
        self.assertTrue(first.startswith("<!-- astra_work "), first)
        self.assertTrue(first.endswith(" -->"), first)
        return cast(dict[str, object], json.loads(first[len("<!-- astra_work "):-len(" -->")]))

    def test_phase_resolution_uses_the_named_open_instance_and_durable_run_fields(self) -> None:
        for phase, instance in (("3", "instance-three"), ("4", "instance-four")):
            with self.subTest(phase=phase):
                work = astra_work.phase_work(self.run_directory, phase)
                self.assertIsInstance(work, astra_work.PhaseWork)
                self.assertEqual(work.run_id, "durable-run-id")
                self.assertEqual(str(work.run_directory), str(self.run_directory))
                self.assertEqual(str(work.history_file), str(self.history))
                self.assertEqual(work.phase_id, phase)
                self.assertEqual(work.phase_instance_id, instance)

    def test_phase_resolution_ignores_the_last_finished_phase(self) -> None:
        with self.assertRaisesRegex(ValueError, "does not resolve to one open phase"):
            _ = astra_work.phase_work(self.run_directory, "5")

    def test_unresolved_phase_and_missing_or_invalid_progress_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            _ = astra_work.phase_work(self.run_directory, "99")
        state = self.run_directory / "progress_history_state.json"
        for contents in ("{broken", "{}", '{"run_id":"x","history_file":"h","phase":{"id":"4","status":"closed","instance_id":"old"}}'):
            with self.subTest(contents=contents):
                _ = state.write_text(contents, encoding="utf-8")
                with self.assertRaises(ValueError):
                    _ = astra_work.phase_work(self.run_directory, "4")
        state.unlink()
        with self.assertRaises(ValueError):
            _ = astra_work.phase_work(self.run_directory, "4")

    def test_brief_header_round_trip_keeps_assignment_and_body(self) -> None:
        result = self.brief()
        self.assertEqual(result.returncode, 0, result.stderr)
        path = self.run_directory / "design/phase4/round2_brief.md"
        payload = self.header_payload(path)
        self.assertEqual({key: value for key, value in payload.items() if key != "assigned_at_utc"}, {
            "schema": 1, "role": "astra-designer", "member": "fixture-designer",
            "document": str(self.document), "reply_path": str(path.with_name("round2_reply.md")),
            "work": {"kind": "phase", "run_directory": str(self.run_directory), "run_id": "durable-run-id",
                     "phase_id": "4", "phase_instance_id": "instance-four", "history_file": str(self.history)},
        })
        stamp = datetime.fromisoformat(cast(str, payload["assigned_at_utc"]).replace("Z", "+00:00"))
        self.assertEqual(stamp.utcoffset(), timedelta(0))
        self.assertEqual(path.read_text().split("\n", 1)[1], self.text_file.read_text())
        saved = astra_work.read_header(path)
        self.assertIsInstance(saved, astra_work.AstraWork)
        if isinstance(saved, astra_work.AstraWork):
            rewritten = self.root / "round-trip.md"
            _ = rewritten.write_text(astra_work.header_line(saved) + "\n", encoding="utf-8")
            self.assertEqual(astra_work.read_header(rewritten), saved)

    def test_brief_rerun_after_creation_before_body_finishes_the_assignment(self) -> None:
        arguments = ["brief", "--run-directory", str(self.run_directory), "--phase", "4",
                     "--member", "fixture-designer", "--document", str(self.document),
                     "--round", "2", "--text-file", str(self.text_file)]
        with stop_once(astra_work, "header_line", when="before"), self.assertRaises(InjectedStop):
            _ = astra_work.main(arguments)
        self.assertEqual(astra_work.main(arguments), 0)
        path = self.run_directory / "design/phase4/round2_brief.md"
        self.assertIsInstance(astra_work.read_header(path), astra_work.AstraWork)
        self.assertEqual(path.read_text().split("\n", 1)[1], self.text_file.read_text())

    def test_brief_refuses_overwrite_and_does_not_touch_an_existing_reply(self) -> None:
        first = self.brief()
        self.assertEqual(first.returncode, 0, first.stderr)
        brief = self.run_directory / "design/phase4/round2_brief.md"
        original = brief.read_bytes()
        reply = brief.with_name("round2_reply.md")
        _ = reply.write_text("Saved designer reply.\n", encoding="utf-8")
        _ = self.text_file.write_text("Replacement brief.\n", encoding="utf-8")
        second = self.brief()
        self.assertNotEqual(second.returncode, 0)
        self.assertEqual(brief.read_bytes(), original)
        self.assertEqual(reply.read_text(), "Saved designer reply.\n")

    def test_unresolved_cli_phase_creates_no_brief(self) -> None:
        result = self.brief("99")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(len(result.stderr.strip().splitlines()), 1)
        self.assertFalse((self.run_directory / "design").exists())

    def test_reader_distinguishes_missing_headers_from_invalid_assignment_metadata(self) -> None:
        path = self.root / "prompt.md"
        _ = path.write_text("# Legacy prompt\n", encoding="utf-8")
        self.assertIsInstance(astra_work.read_header(path), astra_work.HeaderMissing)
        for first in ('<!-- astra_work {broken} -->', '<!-- astra_work {"schema": 2} -->',
                      '<!-- astra_work {"schema":1,"work":{"kind":"phase"}} -->'):
            with self.subTest(first=first):
                _ = path.write_text(first + "\nbody\n", encoding="utf-8")
                self.assertIsInstance(astra_work.read_header(path), astra_work.HeaderInvalid)

    def test_standalone_header_round_trip_has_no_phase_context(self) -> None:
        work = astra_work.AstraWork(
            role="astra-reviewer", member="fixture-review", document=str(self.document),
            assigned_at_utc="2026-10-21T10:00:00+00:00", reply_path=str(self.root / "review.md"),
            work=astra_work.StandaloneWork(),
        )
        path = self.root / "standalone.md"
        _ = path.write_text(astra_work.header_line(work) + "\nReview body.\n", encoding="utf-8")
        self.assertEqual(astra_work.read_header(path), work)
        self.assertEqual(self.header_payload(path)["work"], {"kind": "standalone"})

    def test_reader_rejects_unknown_roles_and_incomplete_phase_ids(self) -> None:
        result = self.brief()
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = self.header_payload(self.run_directory / "design/phase4/round2_brief.md")
        path = self.root / "invalid.md"
        phase = cast(dict[str, object], payload["work"])
        for changed in ({**payload, "role": "impl"}, {**payload, "schema": True},
                        {**payload, "work": {**phase, "phase_instance_id": ""}},
                        {**payload, "assigned_at_utc": "2026-10-21T10:00:00"}):
            with self.subTest(changed=changed):
                _ = path.write_text("<!-- astra_work " + json.dumps(changed) + " -->\n", encoding="utf-8")
                self.assertIsInstance(astra_work.read_header(path), astra_work.HeaderInvalid)


class DocumentJobCleanupTests(StaffTestCase):
    def test_native_start_then_exit_interrupts_without_a_second_start(self) -> None:
        parent = fixture_member("showrunner", name=f"i1716-{uuid4().hex[:8]}-5a-parent")
        config = Path(os.environ["CONF_DIR"])
        _ = write_config_fixture(config / "direct.conf", "worker_split_ratio=0.5\npane_agent_start_seconds=1\n")
        checkout = self.root.resolve()
        job_id = astra_work.document_job_id(parent.id, "startup-exit")
        folder = astra_work.job_folder(job_id)
        brief = astra_work.DocumentBrief(parent.id, "startup-exit", "reviewer", "", str(checkout), "Review.", (), ())
        _ = staff.reserve_document_job_host(parent, job_id, brief.digest, "natedev")
        profile = astra_work.JobProfile("claude", "opus", "high", "", "claude1")
        pane: herdr.PaneIdentity = {"pane_id": "w1:p0", "workspace_id": "w1", "session_id": parent.current_session}
        failure = herdr.AgentNotStarted(str(herdr.AgentExited("fixture-herdr", "w1:p1")))
        selected = self.root / "account"
        selected.mkdir()
        _ = (selected / ".claude.json").write_text(
            json.dumps({"theme": "light", "oauthAccount": {"emailAddress": "fixture@example.invalid"},
                        "mcpServers": {"outside": {}}}))

        def prepare(cwd: str, env: dict[str, str]) -> herdr.PreparedAgentEnvironment:
            return herdr.PreparedAgentEnvironment(Path(cwd), env)

        with (patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p0", "USAGE_STATE_DIR": str(self.root / "usage")}),
              patch.object(worker, "document_job_profile", return_value=profile),
              patch.object(accounts, "configured_launch_account", return_value=accounts.NamedAccount("claude1", selected)),
              patch.object(codex_hooks, "document_job_hooks", return_value=folder / "native/job-settings.json"),
              patch.object(herdr, "prepare_agent_environment", side_effect=prepare),
              patch.object(herdr, "shared_session", return_value="fixture-herdr"),
              patch.object(herdr, "herdr_binary", return_value="fixture-herdr"),
              patch.object(herdr.Herdr, "pane_row", return_value=pane),
              patch.object(herdr.Herdr, "panes", return_value=[]),
              patch.object(staff, "publish_document_job_reply", wraps=staff.publish_document_job_reply) as publish,
              patch.object(collect, "write_job_usage", wraps=collect.write_job_usage) as write_usage,
              patch.object(worker, "_deliver_document_job_notice", return_value=True) as notice,
              patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched("w1:p1", failure)) as launch):
            first = worker.open_document_job(folder, brief, parent)
            self.assertEqual(accounts.read_json_object(folder / "native/.claude.json"),
                             {"theme": "light", "hasCompletedOnboarding": True,
                              "oauthAccount": {"emailAddress": "fixture@example.invalid"}})
            assert isinstance(first.outcome, astra_work.DocumentJobOutcome)
            self.assertEqual(first.outcome.status, "interrupted")
            self.assertEqual(worker.start_document_job(folder, parent), first)
            final = worker.recover_document_job(folder)
            usage = collect.read_job_usage(job_id)
            self.assertEqual(worker.recover_document_job(folder), final)
        launch.assert_called_once()
        publish.assert_called_once_with(parent.id, staff.DocumentJobStartupExit("natedev", brief.digest),
                                        job_id, staff.DocumentJobReply("interrupted", first.outcome.reply))
        write_usage.assert_called_once()
        notice.assert_called_once()
        self.assertEqual(staff.document_job_reply(parent.id, job_id), staff.DocumentJobReply("interrupted", first.outcome.reply))
        self.assertIsInstance(usage.capture, collect.UnmeasuredJobInterval)
        assert isinstance(final.outcome, astra_work.DocumentJobOutcome)
        self.assertTrue(final.outcome.cleaned)
        self.assertFalse((folder / "native").exists())

    def test_unproved_closed_launch_uses_the_private_registry_and_cleans_up(self) -> None:
        parent = fixture_member("showrunner", name=f"i1716-{uuid4().hex[:8]}-5a-parent")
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
        environment = {astra_work.JOB_ENV: str(folder), "CLAUDE_CONFIG_DIR": str(home)}
        with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage")}),
              patch.object(session_records, "process_start", return_value="fixture-start"),
              patch.object(session_records, "running_session", return_value=True),
              patch.object(herdr, "process_environment", return_value=environment),
              patch.object(herdr, "herdr_binary", return_value="fixture-herdr"),
              patch.object(herdr.Herdr, "panes", return_value=[]),
              patch.object(worker, "_deliver_document_job_notice", return_value=True)):
            self.assertEqual(staff.runtime_id(321), native)
            worker.retry_document_jobs()
            usage = collect.read_job_usage(job.id)
        saved = astra_work.read_document_job(folder).outcome
        assert isinstance(saved, astra_work.DocumentJobOutcome)
        self.assertEqual(saved.status, "interrupted")
        self.assertTrue(saved.cleaned)
        self.assertIsInstance(usage.capture, collect.UnmeasuredJobInterval)
        self.assertFalse(home.exists())
        self.assertEqual(staff.document_job_reply(parent.id, job.id), staff.DocumentJobReply("interrupted", saved.reply))

    def test_closed_document_job_pane_without_a_transcript_interrupts_and_cleans(self) -> None:
        brief = astra_work.DocumentBrief("consultation:natedev", "closed-pane", "reviewer", "",
                                        str(self.root.resolve()), "Review.", (), ())
        job_id = astra_work.document_job_id(brief.caller, brief.request_id)
        folder = astra_work.job_folder(job_id)
        profile = astra_work.JobProfile("claude", "opus", "high", "", "claude1")
        job = astra_work.reserve_document_job(folder, brief, profile)
        home = folder / "native"
        home.mkdir()
        at = datetime.now(timezone.utc)
        native = fixture_runtime_id(f"{job.name}-native")
        launch = astra_work.JobBriefSubmitting("natedev", at.isoformat(), "fixture-herdr", str(home),
                                              native, "w1:p1", "fixture-terminal", "", 123)
        astra_work.write_document_job(folder, replace(job, launch=launch))
        pane: herdr.PaneIdentity = {"pane_id": "w1:p1", "workspace_id": "w1", "terminal_id": "fixture-terminal",
                                    "session_id": native}
        with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage")}),
              patch.object(herdr, "herdr_binary", return_value="fixture-herdr"),
              patch.object(herdr.Herdr, "pane_activity", return_value=herdr.AgentProcessPresent()),
              patch.object(herdr.Herdr, "pane_row", side_effect=[pane, herdr.NoPane("w1:p1"), herdr.NoPane("w1:p1")]),
              patch.object(os, "kill", side_effect=ProcessLookupError)):
            self.assertIsInstance(worker.recover_document_job(folder).outcome, astra_work.JobStillRunning)
            saved = worker.recover_document_job(folder)
            usage = collect.read_job_usage(job_id)
        assert isinstance(saved.outcome, astra_work.DocumentJobOutcome)
        self.assertEqual(saved.outcome.status, "interrupted")
        self.assertTrue(saved.outcome.cleaned)
        self.assertIsInstance(usage.capture, collect.UnmeasuredJobInterval)
        self.assertFalse(home.exists())

    def test_native_job_dispatch_retries_and_completes_on_both_families(self) -> None:
        parent = fixture_member("showrunner", name=f"i1716-{uuid4().hex[:8]}-5a-parent")
        config = Path(os.environ["CONF_DIR"])
        _ = write_config_fixture(config / "direct.conf", "worker_split_ratio=0.5\npane_agent_start_seconds=1\n")
        _ = write_registry(config / "models.conf", {"roles": {
            "designer.model": "claude:opus:high", "reviewer.model": "codex:gpt-test:high",
        }})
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
                home = folder / "native"
                store = home / "actual-client-store"
                source = store / (f"rollout-{native}.jsonl" if family == "codex" else f"{native}.jsonl")
                account: accounts.AccountSelection = (accounts.NamedAccount("claude1", self.root / "claude-account")
                    if family == "claude" else accounts.CodexWorkersAccount("codex1", self.root / "codex-account"))
                caller: herdr.PaneIdentity = {"pane_id": "w1:p0", "workspace_id": "w1", "session_id": parent.current_session}
                pane: herdr.PaneIdentity = {"pane_id": "w1:p1", "workspace_id": "w1", "session_id": native,
                    "terminal_id": "fixture-terminal", "label": f"i1716-{identity[:12]}-5a-{role}"}
                reply = f"The fixture completed.\nDONE {identity}"
                submitted: list[str] = []
                launched: list[herdr.ForegroundLaunch] = []
                failures = {"start": family == "claude", "prompt": family == "codex"}

                def native_start(_session: str, destination: herdr.SplitPane, prepared: herdr.PreparedAgentEnvironment,
                                 kind: str, options: list[str], *_args: object, **_kwargs: object) -> herdr.AgentLaunched:
                    self.assertEqual(kind, family)
                    self.assertEqual(destination.label, pane.get("label"))
                    if failures.pop("start", False):
                        return herdr.AgentLaunched("", herdr.ClaudeTrustNotWritten("fixture trust write failed"))
                    if kind == "codex":
                        self.assertIn("shell_tool", options)
                        self.assertIn("unified_exec", options)
                    agent = herdr.NativeAgentProcess(herdr.PaneSessionReport(native), "fixture-start", prepared.env)
                    launched.append(herdr.ForegroundLaunch(agent, 123, str(prepared.directory), options))
                    return herdr.AgentLaunched(pane["pane_id"], herdr.PromptSubmissionNotRequired())

                def native_prompt(_pane: str, text: str, *, target: str, on_submission: herdr.TrackedPromptSubmission) -> None:
                    self.assertEqual(target, native)
                    on_submission()
                    self.assertIsInstance(astra_work.read_document_job(folder).launch, astra_work.JobBriefSubmitting)
                    if failures.pop("prompt", False):
                        raise herdr.HerdrCommandNotStarted("fixture prompt did not start")
                    submitted.append(text)

                def write_transcript(text: str) -> None:
                    store.mkdir()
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

                def pane_row(name: str) -> herdr.PaneIdentity | herdr.NoPane:
                    return caller if name == "w1:p0" else pane if launched else herdr.NoPane(name)

                def configured(settings: models_registry.LaunchSettings) -> member_launch.ConfiguredLaunch:
                    return member_launch.ConfiguredLaunch(NumberedAccountLabel(settings.kind, 1),
                        member_launch.ModelId(settings.model), member_launch.Effort(settings.effort))

                def prepare(cwd: str, env: dict[str, str]) -> herdr.PreparedAgentEnvironment:
                    return herdr.PreparedAgentEnvironment(Path(cwd), env)

                def foreground(_pane: str, _family: str) -> herdr.ForegroundLaunch:
                    return launched[-1]

                with (patch.object(assign, "require_live_director"),
                      patch.object(member_launch, "document_job_account", side_effect=configured),
                      patch.object(accounts, "configured_launch_account", return_value=account),
                      patch.object(codex_hooks, "document_job_hooks", return_value=home / "job-settings.json"),
                      patch.object(herdr, "prepare_agent_environment", side_effect=prepare),
                      patch.object(herdr, "shared_session", return_value="fixture-herdr"),
                      patch.object(herdr, "herdr_binary", return_value="fixture-herdr"),
                      patch.object(herdr, "launch_prepared_agent", side_effect=native_start),
                      patch.object(herdr.Herdr, "pane_row", side_effect=pane_row),
                      patch.object(herdr.Herdr, "panes", side_effect=lambda: [pane] if launched else []),
                      patch.object(herdr.Herdr, "foreground_launch", side_effect=foreground),
                      patch.object(herdr.Herdr, "prompt", side_effect=native_prompt)):
                    _ = invoke_cli(assign, assign.main, request, environment, checkout)
                    self.assertEqual(submitted, [])
                    self.assertIsInstance(astra_work.read_document_job(folder).launch,
                        astra_work.JobLaunchNotStarted if family == "claude" else astra_work.JobLaunchUnproved)
                    retry = invoke_cli(assign, assign.main, request, environment, checkout)
                    self.assertEqual(retry.returncode, 0, retry.stderr)
                    self.assertIsInstance(astra_work.read_document_job(folder).launch, astra_work.JobBriefSubmitting)
                    write_transcript(submitted[0])
                    if role == "designer":
                        _ = plan.write_text("# Revised plan\n")
                    running = invoke_cli(assign, assign.main, request, environment, checkout)
                    self.assertEqual((running.returncode, running.stdout), (0, retry.stdout))
                    changed = invoke_cli(assign, assign.main, [*request, "--profile-name", "different"], environment, checkout)
                    self.assertEqual(changed.returncode, 2)
                    self.assertIn("different inputs", changed.stderr)
                self.assertEqual(len(launched), 1)
                self.assertEqual(len(submitted), 1)
                saved = astra_work.read_document_job(folder)
                assert isinstance(saved.launch, astra_work.JobLaunchProved)
                self.assertEqual(saved.launch.session_store, str(store))
                with (patch.dict(os.environ, {**environment, astra_work.JOB_ENV: str(folder)}),
                      patch.object(assign, "require_live_director"),
                      patch.object(herdr, "herdr_binary", return_value="fixture-herdr"),
                      patch.object(herdr.Herdr, "pane_row", return_value=herdr.NoPane("w1:p1")),
                      patch.object(os, "kill", side_effect=ProcessLookupError),
                      patch.object(worker, "_deliver_document_job_notice", return_value=True)):
                    if family == "claude":
                        _ = worker.recover_document_job(folder)
                    else:
                        event = turn_end.WorkerEvent(native, native_stop={"transcript_path": str(source)})
                        self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.DONE)
                    final = invoke_cli(assign, assign.main, request, environment, checkout)
                    wrong_brief = checkout / "wrong-brief.md"
                    _ = wrong_brief.write_text(prompt.read_text())
                    if role == "designer":
                        paths.unlink()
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
                self.assertFalse(home.exists())

    def test_assign_dispatches_both_document_roles_from_each_test_parent(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-5a"
        producer = fixture_member("producer", name=f"{prefix}-producer")
        showrunner = fixture_member("showrunner", name=f"{prefix}-showrunner")
        director = fixture_member("unit", name=f"{prefix}-unit", parent=showrunner.id)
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
        _ = write_registry(registry, {"roles": {
            "designer.model": "claude:opus:high", "designer.layout%20%231.model": "codex:gpt-test:high",
            "reviewer.model": "codex:gpt-test:high", "reviewer.layout%20%231.model": "claude:opus:high",
        }})
        config = Path(os.environ["CONF_DIR"])
        _ = write_config_fixture(config / "direct.conf", "worker_split_ratio=0.5\npane_agent_start_seconds=1\n")
        launches: list[Path] = []
        pane: herdr.PaneIdentity = {"pane_id": "w1:p1", "workspace_id": "w1", "terminal_id": "fixture-terminal",
                                    "session_id": ""}
        clients: list[herdr.ForegroundLaunch] = []

        def account(settings: models_registry.LaunchSettings) -> member_launch.ConfiguredLaunch:
            return member_launch.ConfiguredLaunch(NumberedAccountLabel(settings.kind, 1),
                member_launch.ModelId(settings.model), member_launch.Effort(settings.effort))

        def prepare(cwd: str, env: dict[str, str]) -> herdr.PreparedAgentEnvironment:
            return herdr.PreparedAgentEnvironment(Path(cwd), env)

        def launch(_session: str, destination: herdr.SplitPane, prepared: herdr.PreparedAgentEnvironment,
                   family: str, options: list[str], *_args: object, **_kwargs: object) -> herdr.AgentLaunched:
            folder = Path(prepared.env[astra_work.JOB_ENV])
            current = astra_work.read_document_job(folder)
            self.assertIsInstance(current.launch, astra_work.JobLaunchUnproved)
            self.assertEqual(destination.label, current.name)
            native = fixture_runtime_id(current.name)
            pane.update({"session_id": native, "label": current.name})
            agent = herdr.NativeAgentProcess(herdr.PaneSessionReport(native), "fixture-start", prepared.env)
            clients.append(herdr.ForegroundLaunch(agent, 123, str(prepared.directory), options))
            if family == "codex":
                self.assertIn("shell_tool", options)
                self.assertIn("unified_exec", options)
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
            store = folder / "native/private-store"
            store.mkdir()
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

        def pane_row(name: str) -> herdr.PaneIdentity:
            if name == "w1:p0":
                return {"pane_id": name, "workspace_id": "w1", "session_id": staff.runtime_id()}
            return pane

        def job_hooks(home: Path, _checkout: Path, _family: str) -> Path:
            return home / "job-settings.json"

        def foreground(_pane: str, _family: str) -> herdr.ForegroundLaunch:
            return clients[-1]

        with (patch.object(assign, "require_live_director"),
              patch.object(member_launch, "document_job_account", side_effect=account),
              patch.object(accounts, "configured_launch_account", side_effect=selected_account),
              patch.object(codex_hooks, "document_job_hooks", side_effect=job_hooks),
              patch.object(herdr, "prepare_agent_environment", side_effect=prepare),
              patch.object(herdr, "shared_session", return_value="fixture-herdr"),
              patch.object(herdr, "herdr_binary", return_value="fixture-herdr"),
              patch.object(herdr, "launch_prepared_agent", side_effect=launch),
              patch.object(herdr.Herdr, "pane_row", side_effect=pane_row),
              patch.object(herdr.Herdr, "foreground_launch", side_effect=foreground),
              patch.object(herdr.Herdr, "prompt", side_effect=native_prompt)):
            for caller in (producer, showrunner, director):
                for role, default_family, named_family in (("designer", "claude", "codex"), ("reviewer", "codex", "claude")):
                    for profile, family in (("", default_family), ("layout #1", named_family), ("other", default_family)):
                        with self.subTest(kind=caller.kind, role=role, profile=profile):
                            request = f"{role}-{profile or 'default'}"
                            args = ["--role", role, "--request-id", request, "--prompt", str(source), "--cwd", str(checkout),
                                    "--document", plan.name, "--prior-finding", "F001", "--ruling", "Use the run revision.",
                                    "--nate-decision", "Keep ordinary reviews."]
                            if role == "designer":
                                args.extend(("--paths", str(paths)))
                            if profile:
                                args.extend(("--profile-name", profile))
                            environment = {**os.environ, "HERDR_PANE_ID": "w1:p0", "CLAUDE_CODE_SESSION_ID": "",
                                           "CODEX_THREAD_ID": caller.current_session}
                            result = invoke_cli(assign, assign.main, args, environment, checkout)
                            self.assertEqual(result.returncode, 0, result.stderr)
                            job = astra_work.read_document_job(launches[-1])
                            self.assertIsInstance(job.launch, astra_work.JobLaunchProved)
                            self.assertEqual(job.brief.request_id, request)
                            self.assertEqual((job.profile.family, job.brief.profile_name), (family, profile))
                            self.assertEqual(job.brief.prior_findings, ("F001",))
                            self.assertEqual(job.brief.rulings, ("Use the run revision.",))
                            self.assertEqual(job.brief.nate_decisions, ("Keep ordinary reviews.",))
                            self.assertEqual(job.brief.plan_paths, (str(plan),) if role == "designer" else ())
                            self.assertIn(job.id, result.stdout)
                            count = len(launches)
                            retry = invoke_cli(assign, assign.main, args, environment, checkout)
                            self.assertEqual((retry.returncode, retry.stdout), (0, result.stdout))
                            self.assertEqual(len(launches), count)
                            changed = invoke_cli(assign, assign.main, [*args, "--prior-finding", "F002"], environment, checkout)
                            self.assertNotEqual(changed.returncode, 0)
                            self.assertIn("different inputs", changed.stderr)
                            assert isinstance(job.launch, astra_work.JobLaunchProved)
                            store = Path(job.launch.session_store)
                            transcript, = list(store.glob("*.jsonl"))
                            with (patch.dict(os.environ, {**environment, astra_work.JOB_ENV: str(launches[-1]),
                                                          "USAGE_STATE_DIR": str(self.root / "usage")}),
                                  patch.object(herdr.Herdr, "pane_row", return_value=herdr.NoPane("w1:p1")),
                                  patch.object(os, "kill", side_effect=ProcessLookupError),
                                  patch.object(worker, "_deliver_document_job_notice", return_value=True)):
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

    def test_completed_and_interrupted_jobs_keep_usage_and_one_notice_on_both_families(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "staff.conf",
                                 "# range: 1..\ndelivery_receipt_days=7\n")
        prefix = f"i1716-{uuid4().hex[:8]}-5a"
        parent = fixture_member("showrunner", name=f"{prefix}-showrunner")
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
                    reply = "The document job stopped before it returned a reply." if outcome == "interrupted" else done
                    if outcome == "interrupted":
                        _ = source.write_text(source.read_text().replace(f"DONE {job.id}", "Incomplete reply."))
                    self.assertFalse(worker.save_document_job_outcome(folder, "stale-native", reply))
                    if outcome == "completed":
                        with (patch.dict(os.environ, {astra_work.JOB_ENV: str(folder)}),
                              patch.object(worker, "recover_document_job", return_value=job)):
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
                          patch.object(herdr, "herdr_binary", return_value="fixture-herdr"),
                          patch.object(herdr.Herdr, "pane_row", return_value=herdr.NoPane(launch.pane)),
                          patch.object(os, "kill", side_effect=ProcessLookupError),
                          patch.object(worker, "start_document_job", side_effect=AssertionError("cleanup started a replacement")),
                          patch.object(subprocess, "run", return_value=sent) as relay):
                        saved = worker.recover_document_job(folder)
                        assert isinstance(saved.outcome, astra_work.DocumentJobOutcome)
                        self.assertEqual(saved.outcome, astra_work.DocumentJobOutcome(outcome, reply, notice, cleaned=True))
                        self.assertTrue(pending.is_file())
                        self.assertFalse(account.exists())
                        self.assertIsNone(staff.snapshot().by_current_session(native))
                        usage = collect.read_job_usage(job.id, folder=receipt_folder)
                        self.assertEqual(usage.outcome, usage_outcome)
                        self.assertEqual([turn.tokens for turn in usage.turns], [turn.tokens for turn in turns])
                        self.assertIsInstance(usage.capture, collect.CompleteJobUsage if outcome == "completed" else collect.UnmeasuredJobInterval)
                        next_native = staff.native_id(fixture_runtime_id(f"{job.name}-caller"))
                        parent = staff.publish_owner(parent, next_native, "claude", "natedev", started_at=datetime.now(timezone.utc))
                        worker.retry_document_jobs()
                        self.assertEqual(astra_work.read_document_job(folder), saved)
                        self.assertTrue(pending.is_file())
                        self.assertTrue(staff.confirm_delivery(reservation))
                        worker.retry_document_jobs()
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

    def test_completed_job_with_no_log_or_a_missing_turn_records_unmeasured_usage(self) -> None:
        for partial_log in (False, True):
            with self.subTest(partial_log=partial_log):
                brief = astra_work.DocumentBrief("consultation:fixture", f"usage-{partial_log}", "reviewer", "",
                                                str(self.root), "Read the plan.", (), ())
                folder = astra_work.job_folder(astra_work.document_job_id(brief.caller, brief.request_id))
                profile = astra_work.JobProfile("codex", "fixture", "high", "", "codex1")
                job = astra_work.reserve_document_job(folder, brief, profile)
                native = fixture_runtime_id(job.name)
                home = folder / "native"
                home.mkdir()
                started = datetime.fromisoformat("2026-10-10T21:34:57+00:00")
                launch = astra_work.JobLaunchProved("natedev", started.isoformat(), "fixture-herdr",
                                                   str(home), native, "w1:p1", "fixture-terminal", "", pid=123)
                astra_work.write_document_job(folder, replace(job, launch=launch))
                reply = f"DONE {job.id}"
                if partial_log:
                    _ = (folder / "brief.md").write_text(brief.prompt)
                    source = home / f"rollout-{native}.jsonl"
                    _ = CollectorFixture().write_codex_session(source, native)
                    records = source.read_text().splitlines()
                    records.insert(1, json.dumps({"type": "event_msg", "payload": {"type": "task_started"}}))
                    for event in ({"type": "task_complete"}, {"type": "task_started"},
                                  {"type": "user_message", "message": brief.prompt},
                                  {"type": "agent_message", "message": reply}, {"type": "task_complete"}):
                        records.append(json.dumps({"type": "event_msg", "payload": event}))
                    _ = source.write_text("\n".join(records) + "\n")
                self.assertTrue(worker.save_document_job_outcome(folder, native, reply))
                with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage")}),
                      patch.object(herdr, "herdr_binary", return_value="fixture-herdr"),
                      patch.object(herdr.Herdr, "pane_row", return_value=herdr.NoPane(launch.pane)),
                      patch.object(os, "kill", side_effect=ProcessLookupError)):
                    saved = worker.recover_document_job(folder)
                    usage = collect.read_job_usage(job.id)
                self.assertIsInstance(saved.outcome, astra_work.DocumentJobOutcome)
                self.assertIsInstance(usage.capture, collect.UnmeasuredJobInterval)
                self.assertEqual(len(usage.turns), int(partial_log))


if __name__ == "__main__":
    _ = unittest.main()
