"""Tests for asking gpt-6-astra to review a document, against a stand-in accounts tool."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import subprocess
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.lib.fixture_test_support import set_up_fixture
from scripts.agents import codex_test_support as codex_fixture
from scripts.agents import detached_runs, remote
from scripts.astra import astra_review  # noqa: E402
from scripts.astra import astra_roles, astra_work, design_roles  # noqa: E402
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id, fixture_worker, transcript_fixture, unit_membership
from scripts.production import document_job, staff, worker, worker_admission, worker_capacity  # noqa: E402
from scripts.production.development_roles import document_job_admits
from scripts.production.production_doc import EnrolledPaths
from scripts.direct.recorder_fixture import invoke_recorder
from scripts.production import test_worker as worker_tests
from scripts.production.cli_fixture import invoke_cli
from scripts.herdr.test_worker_panes import PaneWorld
from scripts.herdr import pane_reader, herdr, pass_notices, side_pane, turn_end, worker_panes
from scripts.direct import assign, pass_record, progress_history, remove_run_scratch, workers
from scripts.message import send
from scripts.lib.signal_test_support import install_signal_pid_guard  # noqa: E402
from scripts.lib import conf, models_registry, unit_runs
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.test_models_registry import write_registry

STUB = """#!/usr/bin/env python3
import os, sys
arguments = sys.argv[1:]
if arguments == ["role", "workers"]:
    if os.environ.get("STUB_ROLE_FAILS"):
        print("accounts: no workers account is set", file=sys.stderr)
        sys.exit(1)
    print("codex1")
    sys.exit(0)
raise AssertionError(arguments)
"""


def setUpModule() -> None:
    install_signal_pid_guard()
    codex_fixture.setUpModule()


class AstraReviewTests(StaffTestCase):
    root: Path = Path()
    document: Path = Path()
    environment: dict[str, str] = {}

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: worker_tests.WorkerCommandTests = worker_tests.WorkerCommandTests("runTest")
        self.router: worker_tests.PaneCommandRouter = worker_tests.PaneCommandRouter()

    @property
    def world(self) -> PaneWorld:
        return self.fixture.fixture.world

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = set_up_fixture(self.addCleanup, self.fixture)
        self.root = self.fixture.fixture.root
        self.router.setup(self, self.root)
        self.fixture.agent.consultations(self)
        self.fixture.agent.final = "Verdict: clear.\n\n1. Section Why: the cause is not shown."
        self.fixture.agent.without_done = True
        stub = self.root / "accounts"
        _ = stub.write_text(STUB, encoding="utf-8")
        stub.chmod(0o755)
        self.document = self.root / "proposal.md"
        _ = self.document.write_text("# Proposal\n", encoding="utf-8")
        self.environment = {**os.environ,
                            "DESIGN_ROLES_STATE": str(self.root / "design-roles"),
                            "DESIGN_OWNERSHIP_STATE": str(self.root / "design-ownership"),
                            "DESIGN_ROLES_HOST": "fixture-host",
                            "ASTRA_ROLES_STATE": str(self.root / "roles"),
                            "HERDR_PANE_ID": "w1:p0",
                            "CLAUDE_CODE_SESSION_ID": "",
                            "CODEX_THREAD_ID": fixture_runtime_id("unregistered-review-caller")}
        _ = self.enterContext(patch.object(astra_review, "ACCOUNTS_COMMAND", str(stub)))
        _ = self.enterContext(patch.object(unit_runs, "ASTRA_RUN_ROOT", self.root / "runs"))
        self.world.activate(self.environment["CODEX_THREAD_ID"], "w1:p0", "codex")

    def run_script(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return invoke_cli(astra_review, lambda: astra_review.main(list(arguments)), list(arguments),
                          self.environment, self.root)

    def saved_prompt(self) -> Path:
        return max((self.root / "runs").glob("*/prompt.md"), key=lambda path: path.stat().st_mtime_ns)

    def held_reviewer(self, *, busy: bool = False) -> design_roles.HeldDesign:
        parent = unit_membership("demo", "proposal-unit")
        worker = fixture_worker("demo-proposal-astra-reviewer", parent.id,
                                runtime_id=fixture_runtime_id("held-thread"),
                                backend=staff.CodexBackend(self.root / "codex-home"))
        if busy:
            self.world.add(worker, "w1:p1", family="codex")
            self.world.locations["w1:p1"]["agent_status"] = "working"
        design_id = "00000000-0000-4000-8000-000000000016"
        design = design_roles.HeldDesign(design_roles.DesignPlacement(design_id, "fixture-host", 1), "fixture-repo",
                                  str(self.root), str(self.document), "proposal", "2026-10-21T12:00:00+00:00",
                                  design_roles.DesignUnbound(),
                                  (design_roles.RoleInstance("designer", "demo-proposal-astra-designer", design_roles.RoleNotOpened()),
                                   design_roles.RoleInstance("reviewer", "demo-proposal-astra-reviewer", design_roles.RoleOpen(worker.id),
                                                          assignment_claim="active-dispatch" if busy else "")))
        design_roles._save(design)  # pyright: ignore[reportPrivateUsage]
        run = design_roles.design_directory(design_id)
        history = run / "history.jsonl"
        state: dict[str, object] = {
            "run_id": run.name,
            "history_file": str(history),
            unit_runs.OWNER_FIELD: parent.id,
            "pass": {worker.name: {"worker_id": worker.id, "confirmed_delivery_ids": ["earlier-review"]}},
        }
        _ = (run / unit_runs.STATE_FILE).write_text(json.dumps(state))
        _ = history.write_text(json.dumps(pass_record.record_event(state, "run_started", 1)) + "\n")
        return design

    def test_review_cutover_uses_fresh_jobs_even_when_a_reviewer_is_held(self) -> None:
        configuration = conf.path("design_roles")
        live = fixture_member("producer", name="document-review-producer")
        test = fixture_member("test_producer", name="i1716-document-review-producer")
        with patch.dict(os.environ, self.environment):
            held = self.held_reviewer()
        for caller, new_open, use_fresh in ((live, "false", True), (test, "true", True), (live, "true", False)):
            with self.subTest(caller=caller.kind, new_open=new_open):
                _ = write_config_fixture(configuration, f"new_open={new_open}\n")
                self.environment["CODEX_THREAD_ID"] = caller.current_session
                with (patch.object(astra_review, "fresh_review", return_value=worker.DispatchSubmission.SUBMITTED) as fresh,
                      patch.object(astra_review, "held_review", return_value=0) as continuing):
                    result = self.run_script(str(self.document))
                self.assertEqual(result.returncode, 0, result.stderr)
                if use_fresh:
                    fresh.assert_called_once()
                    self.assertEqual(fresh.call_args.args[3], caller)
                    continuing.assert_not_called()
                else:
                    fresh.assert_not_called()
                    continuing.assert_called_once_with(held, "", astra_work.StandaloneWork())

    def test_designer_refusal_on_a_held_host_names_the_producer_route(self) -> None:
        _ = write_config_fixture(conf.path("design_roles"), "new_open=true\n")
        caller = fixture_member("producer", name="designer-refusal-producer")
        plan = self.root / "plan.md"
        _ = plan.write_text("# Plan\n")
        paths = self.root / "paths.txt"
        _ = paths.write_text("plan.md\n")
        arguments = ["--role", "designer", "--request-id", "l3032", "--prompt", str(self.document),
                     "--paths", str(paths), "--cwd", str(self.root)]
        environment = dict(self.environment, CODEX_THREAD_ID=str(caller.current_session))
        result = invoke_cli(assign, assign.main, arguments, environment, self.root)
        self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
        self.assertIn("This host uses held design roles.", result.stderr)
        self.assertIn(staff.ASTRA_REVIEW_HELP, result.stderr)
        self.assertEqual(self.world.launches, [])

    def test_live_review_uses_held_route_when_authority_has_not_cut_over(self) -> None:
        local_config = conf.path("design_roles")
        _ = write_config_fixture(local_config, "new_open=false\n")
        owner_config = self.root / "owner-config"
        _ = write_config_fixture(owner_config / local_config.name, "new_open=true\n")
        caller = fixture_member("producer", name="remote-review-producer")
        self.environment["CODEX_THREAD_ID"] = caller.current_session
        record = staff.snapshot()
        with patch.dict(os.environ, self.environment):
            held = self.held_reviewer()

        def authority(command: list[str], *, input: str, **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(command[0], "ssh")
            self.assertIn("owner-write reserve-job", command[-1])
            with (patch.dict(os.environ, {"CONF_DIR": str(owner_config)}), patch.object(staff, "is_owner", return_value=True),
                  patch.object(sys, "stdin", io.StringIO(input)), contextlib.redirect_stdout(io.StringIO()) as output,
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                result = staff.cli_result(lambda: staff.main(["owner-write", "reserve-job", "--json"]))
            return subprocess.CompletedProcess(command, result, output.getvalue(), errors.getvalue())

        with (patch.object(staff, "snapshot", return_value=record), patch.object(staff, "local_snapshot", return_value=record),
              patch.object(staff, "is_owner", return_value=False),
              patch.object(remote, "local_machine", return_value="mac"),
              patch.object(subprocess, "run", side_effect=authority) as request,
              patch.object(design_roles, "held_document", return_value=held),
              patch.object(document_job, "open_document_job", side_effect=AssertionError("started a fresh job")),
              patch.object(astra_review, "held_review", return_value=0) as continuing):
            result = self.run_script(str(self.document))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        request.assert_called_once()
        continuing.assert_called_once_with(held, "", astra_work.StandaloneWork())

    def test_live_held_review_does_not_read_the_staff_authority_for_admission(self) -> None:
        _ = write_config_fixture(conf.path("design_roles"), "new_open=true\n")
        caller = fixture_member("producer", name="held-review-producer")
        self.environment["CODEX_THREAD_ID"] = caller.current_session
        record = staff.snapshot()
        with patch.dict(os.environ, self.environment):
            held = self.held_reviewer()
        with (patch.object(staff, "snapshot", side_effect=AssertionError("read the staff authority")),
              patch.object(staff, "local_snapshot", return_value=record),
              patch.object(design_roles, "held_document", return_value=held),
              patch.object(astra_review, "fresh_review", side_effect=AssertionError("started a fresh job")),
              patch.object(astra_review, "held_review", return_value=0) as continuing):
            result = self.run_script(str(self.document))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        continuing.assert_called_once_with(held, "", astra_work.StandaloneWork())

    def test_live_review_cutover_uses_the_host_override(self) -> None:
        _ = write_config_fixture(conf.path("design_roles"), "new_open=true\nnew_open.natedev=false\n")
        caller = fixture_member("producer", name="host-override-review-producer")
        with patch.object(conf, "local_host_key_name", return_value="natedev"):
            self.assertEqual(astra_review.fresh_review_route(caller), caller)
            self.assertEqual(staff.reserve_document_job_host(caller, "a" * 64, "b" * 64, "natedev"), "natedev")
        with patch.object(conf, "local_host_key_name", return_value="mac"):
            self.assertIsNone(astra_review.fresh_review_route(caller))
            with self.assertRaises(staff.DocumentJobsClosed):
                _ = staff.reserve_document_job_host(caller, "c" * 64, "d" * 64, "mac")

    def test_live_fresh_review_keeps_the_phase_header(self) -> None:
        _ = write_config_fixture(conf.path("design_roles"), "new_open=false\n")
        caller = fixture_member("producer", name="phase-review-producer")
        self.environment["CODEX_THREAD_ID"] = caller.current_session
        run = self.root / "phase-run"
        run.mkdir()
        history = run / "history.jsonl"
        _ = (run / unit_runs.STATE_FILE).write_text(json.dumps({
            "run_id": "fixture-run", "history_file": str(history),
            "open_phases": [{"id": "2", "instance_id": "fixture-instance", "status": "active"}],
        }))
        profile = astra_work.JobProfile("codex", "gpt-6-astra", "xhigh", "", "codex1")

        def read_reserved_job(folder: Path, _: staff.StaffRow) -> astra_work.DocumentJob:
            return astra_work.read_document_job(folder)

        with (patch.object(document_job, "document_job_profile", return_value=profile),
              patch.object(document_job, "start_document_job", side_effect=read_reserved_job)):
            result = self.run_script("--run-directory", str(run), "--phase", "2", str(self.document), "Check the evidence.")
        self.assertEqual(result.returncode, 0, result.stderr)
        folder = Path(result.stdout.removeprefix("Review run ").strip())
        header = astra_work.read_header(folder / "brief.md")
        assert isinstance(header, astra_work.AstraWork)
        self.assertEqual(header.work, astra_work.PhaseWork(str(run), "fixture-run", "2", "fixture-instance", str(history)))
        self.assertEqual(header.document, str(self.document))
        self.assertIn("Check the evidence.", (folder / "brief.md").read_text())

    def test_review_retry_starts_a_live_job_after_rollback(self) -> None:
        configuration = conf.path("design_roles")
        _ = write_config_fixture(configuration, "new_open=false\n")
        _ = write_config_fixture(conf.path("direct"), "worker_split_ratio=0.5\npane_agent_start_seconds=1\n")
        caller = fixture_member("producer", name="document-review-retry-start")
        self.environment["CODEX_THREAD_ID"] = caller.current_session
        folder = unit_runs.ASTRA_RUN_ROOT / "retry-start-review"
        brief = astra_work.DocumentBrief(caller.id, str(folder), "reviewer", "", str(self.root), "Review.", (), ())
        identity = astra_work.document_job_id(caller.id, str(folder))
        _ = staff.reserve_document_job_host(caller, identity, brief.digest, "natedev")
        settings = models_registry.LaunchSettings("codex", "gpt-6-astra", "xhigh", "")
        profile = astra_work.JobProfile(*settings, "codex1")
        _ = astra_work.reserve_document_job(folder, brief, profile)
        _ = (folder / "brief.md").write_text("Review.")
        _ = write_config_fixture(configuration, "new_open=true\n")
        home = self.root / "codex1"
        environment = {"CODEX_HOME": str(home)}
        pane: pane_reader.PaneIdentity = {"pane_id": "w1:p0", "workspace_id": "w1", "session_id": caller.current_session}
        with (patch.object(document_job, "explicit_astra_review_settings", return_value=settings),
              patch.object(document_job, "_document_job_launch", return_value=(profile, environment, [])),
              patch.object(herdr, "prepare_agent_environment", return_value=herdr.PreparedAgentEnvironment(self.root, environment)),
              patch.object(herdr, "shared_session", return_value="fixture-herdr"),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane),
              patch.object(pane_reader.HerdrReader, "panes", return_value=[]),
              patch.object(worker_panes, "start_hold", return_value=None),
              patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched(
                  "w1:p1", herdr.PromptNotSubmitted("Fixture acknowledgment lost."))) as start):
            first = self.run_script("--retry", str(folder))
            second = self.run_script("--retry", str(folder))
        self.assertEqual((first.returncode, first.stdout, first.stderr), (0, f"Review pending in {folder}.\n", ""))
        self.assertEqual((second.returncode, second.stdout, second.stderr), (0, first.stdout, ""))
        start.assert_called_once()
        launch = astra_work.read_document_job(folder).launch
        assert isinstance(launch, astra_work.JobLaunchUnproved)
        self.assertEqual(launch.account_home, str(home))

    def test_review_retry_reads_a_live_reply_after_rollback(self) -> None:
        configuration = conf.path("design_roles")
        _ = write_config_fixture(configuration, "new_open=false\n")
        caller = fixture_member("producer", name="document-review-retry")
        self.environment["CODEX_THREAD_ID"] = caller.current_session
        folder = unit_runs.ASTRA_RUN_ROOT / "admitted-review"
        brief = astra_work.DocumentBrief(caller.id, str(folder), "reviewer", "", str(self.root), "Review.", (), ())
        job_id = astra_work.document_job_id(caller.id, str(folder))
        _ = staff.reserve_document_job_host(caller, job_id, brief.digest, "natedev")
        settings = models_registry.LaunchSettings("codex", "gpt-6-astra", "xhigh", "")
        job = astra_work.reserve_document_job(folder, brief, astra_work.JobProfile(*settings, "codex1"))
        outcome = astra_work.DocumentJobOutcome("completed", "Saved review.", f"document-job:{job_id}", True, True)
        astra_work.write_document_job(folder, replace(job, outcome=outcome))

        _ = write_config_fixture(configuration, "new_open=true\n")
        with (patch.object(models_registry, "preview_snapshot", side_effect=AssertionError("read the model registry")),
              patch.object(document_job, "start_document_job", side_effect=AssertionError("job restarted"))):
            result = self.run_script("--retry", str(folder))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "Saved review.\n", ""))

    def test_unusable_live_cutover_values_keep_the_held_route(self) -> None:
        configuration = conf.path("design_roles")
        _ = write_config_fixture(configuration, "new_open=false\n")
        caller = fixture_member("producer", name="document-review-old-route")
        self.environment["CODEX_THREAD_ID"] = caller.current_session
        with patch.dict(os.environ, self.environment):
            held = self.held_reviewer()
        cases = ((None, "missing file"), (b"host=natedev\n", "missing value"),
                 (b"new_open=False\n", "invalid value"), (b"\xff", "unreadable file"))
        for contents, case in cases:
            with self.subTest(case=case):
                if contents is None:
                    configuration.unlink()
                else:
                    _ = configuration.write_bytes(contents)
                with (patch.object(astra_review, "fresh_review", side_effect=AssertionError("fresh job started")),
                      patch.object(astra_review, "held_review", return_value=0) as continuing):
                    result = self.run_script(str(self.document))
                self.assertEqual(result.returncode, 0, result.stderr)
                continuing.assert_called_once_with(held, "", astra_work.StandaloneWork())

        with patch.object(conf, "read", side_effect=AssertionError("read config for a test role or a worker")):
            self.assertTrue(document_job_admits("test_producer"))
            self.assertFalse(document_job_admits("worker"))

    def test_document_with_a_held_reviewer_resumes_that_thread_and_saves_each_reply(self) -> None:
        assignments: list[tuple[str, design_roles.ThreadAccessPolicy]] = []

        def dispatch(design: design_roles.HeldDesign, role: design_roles.Role, prompt: Path, reply: Path) -> design_roles.SubmittedRoleTurn:
            instance = next(item for item in design.roles if item.role == role)
            self.assertIsInstance(instance.lifecycle, design_roles.RoleOpen)
            self.assertTrue(prompt.is_file())
            if isinstance(instance.lifecycle, design_roles.RoleOpen):
                assignments.append((instance.lifecycle.thread_id, design_roles.access_policy(design, role)))
            _ = reply.write_text("Held reviewer evidence.\n")
            return design_roles.SubmittedRoleTurn(reply, design_roles.design_directory(design.placement.design_id))

        with patch.dict(os.environ, {**self.environment, "CODEX_THREAD_ID": fixture_runtime_id("fixture-holder")}), \
                patch.object(astra_review, "fresh_review", side_effect=AssertionError("held review started a fresh job")), \
                patch.object(design_roles, "dispatch_turn", side_effect=dispatch), \
                patch.object(astra_review, "workers_label", side_effect=AssertionError("held review started a fresh exec")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            design = self.held_reviewer()
            for focus in ("first round", "repair round"):
                self.assertEqual(astra_review.main([str(self.document), focus]), 0)
            prompts = sorted(design_roles.design_directory(design.placement.design_id).glob("prompts/*.md"))
            self.assertEqual(len(prompts), 2)
            replies: list[str] = []
            for prompt in prompts:
                header = astra_work.read_header(prompt)
                self.assertIsInstance(header, astra_work.AstraWork)
                if isinstance(header, astra_work.AstraWork):
                    self.assertEqual((header.role, header.member), ("astra-reviewer", "demo-proposal-astra-reviewer"))
                    self.assertEqual(Path(header.reply_path).read_text(), "Held reviewer evidence.\n")
                    replies.append(header.reply_path)
        self.assertEqual(assignments, [(fixture_runtime_id("held-thread"), design_roles.ReadOnlyReviewer()), (fixture_runtime_id("held-thread"), design_roles.ReadOnlyReviewer())])
        self.assertEqual(len(set(replies)), 2)
        self.assertIn("Submitted:", output.getvalue())
        self.assertNotIn("Held reviewer evidence.", output.getvalue())
        self.assertEqual(self.router.commands, [])
        self.assertEqual(self.world.requests, [])

    def test_busy_held_reviewer_is_reported_without_a_fresh_thread_or_prompt(self) -> None:
        with patch.dict(os.environ, {**self.environment, "CODEX_THREAD_ID": fixture_runtime_id("fixture-holder")}), \
                patch.object(astra_review, "fresh_review", side_effect=AssertionError("busy role started a fresh job")), \
                patch.object(design_roles, "dispatch_turn", side_effect=AssertionError("busy role dispatched")), \
                patch.object(astra_review, "workers_label", side_effect=AssertionError("busy role used fresh exec")), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            design = self.held_reviewer(busy=True)
            self.assertEqual(astra_review.main([str(self.document)]), 1)
            self.assertEqual(list(design_roles.design_directory(design.placement.design_id).glob("prompts/*.md")), [])
        self.assertIn("role is busy; finish its turn first", errors.getvalue())
        self.assertEqual(self.router.commands, [])
        self.assertEqual(self.world.requests, [])

    def header(self) -> dict[str, object]:
        path = self.saved_prompt()
        first = path.read_text(encoding="utf-8").splitlines()[0]
        self.assertTrue(first.startswith("<!-- astra_work "), first)
        self.assertTrue(first.endswith(" -->"), first)
        self.assertIn(f"Read {path}.\n{path.read_text()}", self.fixture.agent.submitted[-1][1])
        return cast(dict[str, object], json.loads(first[len("<!-- astra_work "):-len(" -->")]))

    def test_standalone_prompt_saves_assignment_identity_and_utc_time(self) -> None:
        result = self.run_script(str(self.document))
        self.assertEqual(result.returncode, 0, result.stderr)
        saved = self.header()
        prompt = self.saved_prompt()
        self.assertEqual({key: value for key, value in saved.items() if key != "assigned_at_utc"}, {
            "schema": 1, "role": "astra-reviewer", "member": str(prompt.parent),
            "document": str(self.document), "reply_path": str(prompt.with_name("review.md")),
            "work": {"kind": "standalone"},
        })
        stamp = datetime.fromisoformat(cast(str, saved["assigned_at_utc"]).replace("Z", "+00:00"))
        self.assertEqual(stamp.utcoffset(), timedelta(0))

    def test_unregistered_caller_waits_for_the_legacy_review_and_prints_it(self) -> None:
        self.assertIsNone(staff.snapshot().by_current_session(self.environment["CODEX_THREAD_ID"]))
        with (patch.object(astra_review, "fresh_review", side_effect=AssertionError("started a document job")),
              patch.object(astra_review, "read_review_caller", wraps=astra_review.read_review_caller) as read):
            result = self.run_script(str(self.document))
        read.assert_called_once_with()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(self.fixture.agent.final, result.stdout)
        self.assertIn(("agent", "wait"), [entry[:2] for entry in self.world.commands])

    def test_staff_read_failure_keeps_the_original_error(self) -> None:
        failure = staff.StaffUnreadable("fixture staff read failed")
        with (patch.object(staff, "snapshot", side_effect=failure) as snapshot,
              self.assertRaises(staff.StaffUnreadable) as caught):
            _ = self.run_script(str(self.document))
        self.assertIs(caught.exception, failure)
        snapshot.assert_called_once_with()

    def test_phase_prompt_copies_the_selected_open_phase_and_history_identity(self) -> None:
        unit = self.root / "unit-run"
        unit.mkdir()
        history = self.root / "unit-history.jsonl"
        _ = (unit / "progress_history_state.json").write_text(json.dumps({
            "run_id": "saved-run-id", "history_file": str(history),
            "open_phases": [{"id": "2", "instance_id": "selected-instance", "status": "active"}],
            "phase": {"id": "4", "instance_id": "other-instance", "status": "active"},
        }), encoding="utf-8")
        result = self.run_script("--run-directory", str(unit), "--phase", "2", str(self.document), "scope")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.header()["work"], {
            "kind": "phase", "run_directory": str(unit), "run_id": "saved-run-id", "phase_id": "2",
            "phase_instance_id": "selected-instance", "history_file": str(history),
        })
        self.assertIn("focus on: scope", self.saved_prompt().read_text())

    def test_unresolved_or_incomplete_phase_context_is_refused_before_codex(self) -> None:
        for flags in (("--run-directory", str(self.root), "--phase", "99"),
                      ("--run-directory", str(self.root)), ("--phase", "4")):
            with self.subTest(flags=flags):
                result = self.run_script(*flags, str(self.document))
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertEqual(len(result.stderr.strip().splitlines()), 1, result.stderr)
                self.assertEqual(self.router.commands, [])
                self.assertEqual(self.world.requests, [])

    def test_the_review_runs_astra_read_only_on_the_workers_account_and_is_printed(self) -> None:
        _ = write_registry((Path(os.environ["CONF_DIR"]) / "models.conf"), {
            "roles": {"designer": "claude:sonnet:high", "design_reviewer": "claude:opus:high"},
        })
        result = self.run_script(str(self.document), "the", "rollout order")
        self.assertEqual(result.returncode, 0, result.stderr)
        family, argv, environment = self.world.requests[-1]
        self.assertEqual(family, "codex")
        for flag, value in (("--model", "gpt-6-astra"), ("--sandbox", "read-only")):
            self.assertEqual(argv[argv.index(flag) + 1], value)
        settings = [argv[index + 1] for index, word in enumerate(argv) if word == "-c"]
        self.assertIn('model_reasoning_effort="xhigh"', settings)
        self.assertFalse(any("model_auto_compact_token_limit" in argument for argument in argv))
        self.assertEqual(argv[argv.index("--ask-for-approval") + 1], "never")
        self.assertEqual(environment["CODEX_HOME"], str(Path.home() / ".codex1"))
        self.assertNotIn("STAFF_ID", environment)
        command = self.router.commands[-1]
        self.assertEqual(command[command.index("--cwd") + 1], str(self.root))
        self.assertIn("Verdict: clear.\n\n1. Section Why: the cause is not shown.", result.stdout)
        self.assertIn("workers account codex1", result.stdout)
        review = self.saved_prompt().with_name("review.md")
        self.assertEqual(review.parent.parent, self.root / "runs")
        self.assertEqual(review.read_text().strip(), self.fixture.agent.final)
        self.assertIn(f"Saved: {review}", result.stdout)

    def test_consultation_launch_uses_the_supplied_review_model_and_effort(self) -> None:
        report = self.root / "selected-review.md"
        arguments = ["--role", "review", "--operation", "astra-review", "--target", "consultation-pane",
                     "--policy", "astra-reviewer", "--new-worker", "selected-reviewer",
                     "--prompt", str(self.document), "--reply-file", str(report),
                     "--model", "gpt-review-fixture", "--effort", "high"]
        result = invoke_cli(assign, assign.main, arguments, self.environment, self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        family, command, _ = self.world.requests[-1]
        self.assertEqual(family, "codex")
        self.assertEqual(command[command.index("--model") + 1], "gpt-review-fixture")
        settings = [command[index + 1] for index, word in enumerate(command) if word == "-c"]
        self.assertIn('model_reasoning_effort="high"', settings)
        self.assertEqual(command[command.index("--sandbox") + 1], "read-only")
        self.assertEqual(command[command.index("--ask-for-approval") + 1], "never")
        self.assertEqual(report.read_text().strip(), self.fixture.agent.final)

    def test_consultation_waits_after_idle_until_the_question_and_reply_reach_the_transcript(self) -> None:
        self.fixture.agent.consultation_delivery = "second wait"
        result = self.run_script(str(self.document))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(self.fixture.agent.wait_count, 2)
        review = self.saved_prompt().with_name("review.md")
        self.assertEqual(review.read_text().strip(), self.fixture.agent.final)
        self.assertIn(self.fixture.agent.final, result.stdout)
        self.assertEqual(len(self.world.closed), 1)

    def test_consultation_that_never_accepts_the_question_fails_and_closes_without_a_report(self) -> None:
        self.fixture.agent.consultation_delivery = "never"
        with patch.object(pane_reader, "PROGRAM_TIMEOUT_SECONDS", 0.05):
            result = self.run_script(str(self.document))
        self.assertEqual(result.returncode, 1)
        self.assertIn("question was not accepted", result.stderr)
        self.assertGreaterEqual(self.fixture.agent.wait_count, 1)
        self.assertLessEqual(self.fixture.agent.wait_count, 2)
        self.assertEqual(self.fixture.agent.replies, [])
        self.assertEqual(list((self.root / "runs").glob("*/review.md")), [])
        self.assertEqual(len(self.world.closed), 1)

    def test_unproved_consultation_close_fails_and_preserves_the_report(self) -> None:
        retained_panes: list[str] = []
        close_results: list[side_pane.SidePaneCloseUnavailable] = []
        close = side_pane.close

        def record_close(label: str) -> side_pane.ClosedSidePane | side_pane.SidePaneCloseUnavailable:
            closed = close(label)
            if isinstance(closed, side_pane.SidePaneCloseUnavailable):
                close_results.append(closed)
            return closed

        def duplicate_terminal(pid: int, number: int) -> None:
            pane = next(pane for pane, process in self.world.foreground.items() if process[0] == pid)
            retained_panes.append(pane)
            self.world.signal(pid, number)
            self.world.locations["w2:p9"] = {**self.world.locations[pane], "pane_id": "w2:p9"}

        with patch.object(os, "kill", side_effect=duplicate_terminal), \
                patch.object(side_pane, "close", side_effect=record_close):
            result = self.run_script(str(self.document))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.saved_prompt().with_name("review.md").read_text().strip(), self.fixture.agent.final)
        self.assertIn("exit 1", result.stderr)
        self.assertEqual(self.world.closed, [])
        self.assertEqual(len(self.world.signals), 1)
        self.assertIn(f"Saved: {self.saved_prompt().with_name('review.md')}", result.stderr)
        self.assertIn(f"assign.sh: consultation close unproved: {close_results[0].reason};", result.stderr)
        label = self.world.locations[retained_panes[0]]["label"]
        self.assertIn(f"pane {retained_panes[0]} ({label}) stays open", result.stderr)

    def test_the_prompt_names_the_document_and_the_focus_and_forbids_building(self) -> None:
        self.assertEqual(self.run_script(str(self.document), "the rollout order").returncode, 0)
        prompt = self.saved_prompt().read_text()
        self.assertIn(str(self.document), prompt)
        self.assertIn("focus on: the rollout order", prompt)
        for asked in ("Clarity", "Correctness", "Gaps", "Risks", "What you would change"):
            self.assertIn(asked, prompt)
        self.assertIn("Do not build, run tests", prompt)
        self.assertIn("section heading", prompt)
        self.assertNotIn("send.py", self.fixture.agent.submitted[-1][1])

    def test_without_a_focus_the_prompt_asks_for_none(self) -> None:
        self.assertEqual(self.run_script(str(self.document)).returncode, 0)
        self.assertNotIn("focus on", self.saved_prompt().read_text())

    def test_a_missing_document_is_refused_before_codex_starts(self) -> None:
        for arguments in ((str(self.root / "absent.md"),), ()):
            with self.subTest(arguments=arguments):
                result = self.run_script(*arguments)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertEqual(self.router.commands, [])
                self.assertEqual(self.world.requests, [])
        self.assertIn("no document at", self.run_script(str(self.root / "absent.md")).stderr)

    def test_a_codex_failure_prints_its_error_and_the_account(self) -> None:
        self.fixture.agent.error = "model gpt-6-astra is not available on this plan"
        result = self.run_script(str(self.document))
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("failed on workers account codex1 (exit 8)", result.stderr)
        self.assertIn("model gpt-6-astra is not available", result.stderr)

    def test_a_run_that_writes_no_review_fails(self) -> None:
        self.fixture.agent.final = ""
        result = self.run_script(str(self.document))
        self.assertEqual(result.returncode, 1)
        self.assertIn("no review was written", result.stderr)

    def test_an_unreadable_workers_account_fails_before_codex_starts(self) -> None:
        self.environment["STUB_ROLE_FAILS"] = "1"
        result = self.run_script(str(self.document))
        self.assertEqual(result.returncode, 1)
        self.assertIn("no workers account is set", result.stderr)
        self.assertEqual(self.router.commands, [])
        self.assertEqual(self.world.requests, [])

    def test_consultation_review_has_no_staff_row_during_the_prompt(self) -> None:
        caller = fixture_worker("review-caller", self.fixture.fixture.parent.id,
                                backend=staff.CodexBackend(self.root / "codex"))
        before = staff.snapshot().rows
        for identity in (self.environment["CODEX_THREAD_ID"], str(caller.current_session)):
            with self.subTest(identity=identity):
                self.environment["CODEX_THREAD_ID"] = identity
                self.world.activate(identity, "w1:p0", "codex")
                self.world.commands.clear()
                self.world.report_reads_at_wait.clear()
                self.world.closed.clear()
                during: list[tuple[staff.StaffRow, ...]] = []
                role_records: list[list[Path]] = []

                def observe_roles() -> None:
                    role_records.append(list(astra_roles.state_root().glob("*.json")))

                def observe_prompt() -> None:
                    during.append(staff.snapshot().rows)
                    observe_roles()

                self.fixture.agent.during_prompt = observe_prompt
                self.fixture.agent.after_complete = lambda pane: observe_roles()
                result = self.run_script(str(self.document))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(during, [before])
                self.assertEqual(staff.snapshot().rows, before)
                self.assertEqual(role_records, [[], []])
                with patch.dict(os.environ, self.environment):
                    self.assertEqual(list(astra_roles.state_root().glob("*.json")), [])
                self.assertIn(self.fixture.agent.final, result.stdout)
                self.assertEqual(self.router.worker_commands, [])
                command = self.router.commands[-1]
                self.assertEqual(command[command.index("--target") + 1], "consultation-pane")
                self.assertEqual(command[command.index("--policy") + 1], "astra-reviewer")
                self.assertEqual([entry[:2] for entry in self.world.commands
                                  if entry[:2] in (("agent", "prompt"), ("agent", "wait"), ("pane", "close"))],
                                 [("agent", "prompt"), ("agent", "wait"), ("pane", "close")])
                self.assertEqual(self.world.report_reads_at_wait, [0])
                self.assertEqual(len(self.world.closed), 1)
                self.assertIn("w1:p0", self.world.locations)

    def test_enrolled_showrunner_without_a_run_gets_a_consultation(self) -> None:
        main = self.root / "main"
        integration = self.root / "integration"
        main.mkdir()
        integration.mkdir()
        paths = EnrolledPaths(main, main / "production.md", main / "LOG.md", main / "notes", integration)
        _ = paths.live_doc.write_text("# Production\n")
        owner = fixture_member("showrunner", name="astra-showrunner",
                               doc=staff.LiveDoc(remote.local_machine(), paths.live_doc))
        self.assertIsInstance(owner.run, staff.NoRun)
        self.environment["CODEX_THREAD_ID"] = str(owner.current_session)
        self.world.activate(str(owner.current_session), "w1:p0", "codex")
        before = staff.snapshot().rows

        with patch.object(worker_panes, "resolve_production_paths", return_value=paths):
            result = self.run_script(str(self.document))

        self.assertEqual(result.returncode, 0, result.stderr)
        command = self.router.commands[-1]
        self.assertEqual(command[command.index("--target") + 1], "consultation-pane")
        self.assertEqual(self.router.recorder_commands, [])
        self.assertEqual(staff.snapshot().rows, before)
        self.assertIn(self.fixture.agent.final, result.stdout)
        self.assertEqual(self.saved_prompt().with_name("review.md").read_text().strip(), self.fixture.agent.final)

    def test_staff_review_saves_the_report_for_units_and_explicit_showrunner_assignments(self) -> None:
        ordinary_owner = self.fixture.fixture.parent
        for scenario in ("unit", "enrolled", "end prepared run", "end prepared run during admission",
                         "recorder state appears during start", "recover after release", "release interrupted",
                         "concurrent reviewers", "run end while a reviewer runs", "capacity stop"):
            with self.subTest(scenario=scenario), contextlib.ExitStack() as context:
                owner = ordinary_owner
                reviewed_run = self.root / "runs" / scenario.replace(" ", "-")
                if scenario != "unit":
                    main = self.root / "enrolled-main"
                    integration = self.root / "enrolled-integration"
                    main.mkdir(exist_ok=True)
                    integration.mkdir(exist_ok=True)
                    paths = EnrolledPaths(main, main / "production.md", main / "LOG.md", main / "notes", integration)
                    owner = fixture_member("showrunner", name="astra-showrunner",
                                           doc=staff.LiveDoc(remote.local_machine(), paths.live_doc))
                    _ = paths.live_doc.write_text("# Production\n")
                    source, _ = transcript_fixture(owner, staff.CodexBackend(Path.home() / ".codex"))
                    with source.open("a") as output:
                        _ = output.write(json.dumps({"type": "turn_context", "payload": {
                            "model": "gpt-main", "effort": "high"}}) + "\n")
                    self.fixture.fixture.parent_id = owner.id
                    reviewed_run.mkdir(parents=True)
                    owner = staff.set_run(owner.id, staff.OpenRun(reviewed_run))
                    _ = context.enter_context(patch.object(worker_panes, "resolve_production_paths", return_value=paths))
                self.environment["CODEX_THREAD_ID"] = str(owner.current_session)
                self.world.activate(self.environment["CODEX_THREAD_ID"], "w1:p0", "codex")
                state_file = reviewed_run / unit_runs.STATE_FILE
                start_run = ["start-run", "--session-dir", str(reviewed_run), "--working-dir", str(self.root),
                             "--main-session-id", owner.current_session, "--main-family", "codex",
                             "--main-model", "gpt-main", "--main-effort", "xhigh"]
                if scenario.startswith("end prepared run"):
                    cache = reviewed_run / "verify_cache"
                    cache.mkdir()
                    cleanup_environment = {
                        **self.environment,
                        "SCRATCH_ROOT": str(self.root / "prepared-scratch"),
                        "SCRATCH_VISIBLE_ROOT": str(self.root / "prepared-scratch-visible"),
                        "SCRATCH_HOLDS": str(self.root / "prepared-scratch-holds.json"),
                    }

                    def end_prepared() -> subprocess.CompletedProcess[str]:
                        return invoke_cli(workers, lambda: workers.finish_prepared_session(
                            reviewed_run, (), remove_run_scratch.main),
                            ["--tracked", str(reviewed_run)], cleanup_environment, self.root)

                    if scenario == "end prepared run during admission":
                        admission = reviewed_run / detached_runs.DETACHED_RUNS_DIR / ".start.lock"
                        admission.parent.mkdir()
                        with admission.open("a") as lock:
                            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                            refused = end_prepared()
                        self.assertEqual(refused.returncode, 1, refused.stderr)
                        self.assertIn("a detached command is starting", refused.stderr)
                        self.assertEqual(unit_runs.open_run(owner.current_session), reviewed_run)
                        self.assertTrue(cache.is_dir())
                    ended = end_prepared()
                    self.assertEqual(ended.returncode, 0, ended.stderr)
                    self.assertIsNone(unit_runs.open_run(owner.current_session))
                    self.assertFalse(state_file.exists())
                    self.assertTrue(cache.is_dir())
                    self.assertIn(f"kept for a manual removal list: {cache}", ended.stderr)
                    _ = staff.set_run(owner.id, staff.OpenRun(reviewed_run))
                    restarted = invoke_recorder(start_run, self.environment, self.root)
                    self.assertEqual(restarted.returncode, 0, restarted.stderr)
                    phase = invoke_recorder(["start-phase", "--session-dir", str(reviewed_run),
                                             "--phase-id", "review", "--phase-title", "Review"],
                                            self.environment, self.root)
                    self.assertEqual(phase.returncode, 0, phase.stderr)
                    closed = invoke_recorder(["finish-run", "--session-dir", str(reviewed_run), "--status", "stopped"],
                                             self.environment, self.root)
                    self.assertEqual(closed.returncode, 0, closed.stderr)
                    continue
                if scenario == "recorder state appears during start":
                    published = json.dumps({unit_runs.OWNER_FIELD: owner.id, "run_id": "published"})
                    set_run = staff.set_run

                    def publish(identity: staff.StaffId, pointer: staff.OpenRun) -> staff.StaffRow:
                        result = set_run(identity, pointer)
                        _ = state_file.write_text(published)
                        return result

                    with (patch.object(unit_runs, "is_unit_run", return_value=True),
                          patch.object(staff, "set_run", side_effect=publish),
                          self.assertRaises(FileExistsError)):
                        _ = invoke_recorder(start_run, self.environment, self.root)
                    self.assertEqual(state_file.read_text(), published)
                    continue
                self.fixture.agent.without_done = False
                self.fixture.agent.finish_after = 1
                with self.world.process_starts():
                    if scenario == "unit":
                        result = self.run_script(str(self.document))
                        command = self.router.commands[-1]
                        self.assertEqual(command[command.index("--target") + 1], "staff-worker")
                        self.assertEqual(command[command.index("--policy") + 1], "astra-reviewer")
                        run = Path(command[command.index("--session-dir") + 1])
                        review = run / "review.md"
                        self.assertIn(f"Submitted: {review}", result.stdout)
                    else:
                        run = reviewed_run
                        review = run / "review.md"
                        prompt = run / "prompt.md"
                        _ = prompt.write_text(astra_review.review_prompt(self.document, ""))
                        arguments = ["--role", "review", "--operation", "astra-review", "--target", "staff-worker",
                                     "--policy", "astra-reviewer", "--new-worker", "astra-reviewer",
                                     "--session-dir", str(run), "--cwd", str(self.root), "--prompt", str(prompt),
                                     "--reply-file", str(review)]
                        result = invoke_cli(assign, assign.main, arguments, self.environment, self.root)
                        self.assertIn("submitted", result.stdout.splitlines(), result.stderr)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(review.exists())
                self.assertNotIn(self.fixture.agent.final, result.stdout)
                pending = self.run_script("--read", str(review), "--run-directory", str(run))
                self.assertEqual(pending.returncode, 1)
                self.assertIn("not completed", pending.stderr)
                pane = self.fixture.agent.submitted[-1][0]
                row = self.fixture.agent.row(pane)
                self.fixture.agent.complete(pane)

                def completion() -> progress_history.HookCompletion:
                    state = cast(dict[str, dict[str, dict[str, object]]],
                                 json.loads((run / unit_runs.STATE_FILE).read_text()))
                    saved = progress_history.hook_completion(state["pass"][row.name])
                    self.assertIsInstance(saved, progress_history.HookCompletion)
                    assert isinstance(saved, progress_history.HookCompletion)
                    return saved

                save = progress_history.save_hook_completion

                def interrupt_final_save(directory: Path, instance: str, saved: progress_history.HookCompletion) -> None:
                    if saved.recording_done:
                        raise InterruptedError("final record interrupted")
                    save(directory, instance, saved)

                def finish_run() -> subprocess.CompletedProcess[str]:
                    return invoke_recorder(["finish-run", "--session-dir", str(run), "--status", "completed"],
                                           self.environment, self.root)

                def run_pointer() -> staff.OpenRun | staff.NoRun:
                    current = staff.by_id(owner.id)
                    assert current is not None
                    return current.run

                with patch.dict(os.environ, self.environment):
                    if scenario in ("concurrent reviewers", "run end while a reviewer runs", "capacity stop"):
                        second_name = staff.WorkerName.parse("second-review")
                        prompt = run / "second-prompt.md"
                        _ = prompt.write_text("Review the second document.\n")
                        with self.world.process_starts():
                            self.assertEqual(worker.dispatch(owner.id, second_name, "review", prompt, session_dir=run,
                                slot=second_name.value, phase="astra-review", kind="review", launcher_command=["review"],
                                reply=run / "second-review.md"), worker.DispatchSubmission.SUBMITTED)
                        second_pane = self.fixture.agent.submitted[-1][0]
                        second = self.fixture.agent.row(second_pane)
                        second_id = str(worker_panes.worker_pass(second, run)["instance_id"])
                        self.assertEqual(self.fixture.finish(row.name), turn_end.TurnOutcome.DONE)
                        self.assertEqual(run_pointer(), staff.OpenRun(run))
                        self.assertEqual(progress_history.pass_for_finalization(run, second_id)["status"], "active")
                        self.assertIn(second_pane, self.world.locations)
                        if scenario == "capacity stop":
                            stopped = worker_capacity.stop_worker(owner, second, herdr.Herdr(herdr.shared_session()))
                            self.assertIsInstance(stopped, worker_capacity.WorkerStopped)
                            saved = progress_history.hook_completion(progress_history.pass_for_finalization(run, second_id))
                            assert isinstance(saved, progress_history.HookCompletion)
                            self.assertEqual(saved.outcome, turn_end.TurnOutcome.STOPPED)
                            self.assertEqual(saved.stopped_reply, progress_history.StoppedReplyDisposition.ENDED_WITHOUT_DONE)
                            self.assertTrue(saved.finished and saved.pane_closed and saved.role_released and saved.recording_done)
                            self.assertNotIn(second_pane, self.world.locations)
                        else:
                            if scenario == "run end while a reviewer runs":
                                pending_end = finish_run()
                                self.assertNotEqual(pending_end.returncode, 0)
                                self.assertIn("can still be running", pending_end.stderr)
                                self.assertEqual(run_pointer(), staff.OpenRun(run))
                                self.assertEqual(progress_history.pass_for_finalization(run, second_id)["status"], "interrupted")
                            self.fixture.agent.complete(second_pane)
                            outcome = (turn_end.TurnOutcome.LATE_DONE if scenario == "run end while a reviewer runs"
                                       else turn_end.TurnOutcome.DONE)
                            self.assertEqual(self.fixture.finish(second.name), outcome)
                        self.assertEqual(run_pointer(), staff.OpenRun(run))
                    elif scenario == "recover after release":
                        with (patch.object(progress_history, "save_hook_completion", side_effect=interrupt_final_save),
                              self.assertRaisesRegex(InterruptedError, "final record interrupted")):
                            _ = self.fixture.finish(row.name)
                        self.assertTrue(completion().pane_closed)
                        self.assertFalse(completion().finished)
                        ended = finish_run()
                        self.assertEqual(ended.returncode, 0, ended.stderr)
                        self.assertIsInstance(run_pointer(), staff.NoRun)
                        self.assertEqual(self.fixture.finish(row.name), turn_end.TurnOutcome.DONE)
                    else:
                        self.assertEqual(self.fixture.finish(row.name), turn_end.TurnOutcome.DONE)
                    if scenario == "unit":
                        self.assertEqual(unit_runs.read_run_fields(run)["status"], "completed")
                    else:
                        self.assertTrue(completion().finished)
                        if scenario != "recover after release":
                            self.assertEqual(run_pointer(), staff.OpenRun(run))
                        if scenario == "release interrupted":
                            with (patch.object(staff, "clear_run", side_effect=InterruptedError("release interrupted")),
                                  self.assertRaisesRegex(InterruptedError, "release interrupted")):
                                _ = finish_run()
                            self.assertEqual(run_pointer(), staff.OpenRun(run))
                            recovered = invoke_recorder(["recover-run-ends", "--root", str(run.parent)],
                                                        self.environment, self.root)
                            self.assertEqual(recovered.returncode, 0, recovered.stderr)
                        else:
                            ended = finish_run()
                            self.assertEqual(ended.returncode, 0, ended.stderr)
                        self.assertIsInstance(run_pointer(), staff.NoRun)
                        with patch.object(progress_history, "_recorder_lock",
                                          side_effect=AssertionError("a closed run needs no recorder lock")):
                            repeated = finish_run()
                        self.assertEqual(repeated.returncode, 0, repeated.stderr)
                saved_report = self.run_script("--read", str(review), "--run-directory", str(run))
                self.assertEqual(saved_report.returncode, 0, saved_report.stderr)
                self.assertEqual(review.read_text().strip(), self.fixture.agent.last_replies[str(row.current_session)])
                self.assertIn(self.fixture.agent.last_replies[str(row.current_session)], saved_report.stdout)
                self.assertEqual(self.world.requests[-1][1][self.world.requests[-1][1].index("--sandbox") + 1], "read-only")

    def test_read_delivers_late_done_after_launcher_error_before_the_notice_stamp(self) -> None:
        self.environment["CODEX_THREAD_ID"] = str(self.fixture.fixture.parent.current_session)
        self.world.activate(self.environment["CODEX_THREAD_ID"], "w1:p0", "codex")
        self.fixture.agent.without_done = False
        self.fixture.agent.finish_after = 1
        with self.world.process_starts():
            submitted = self.run_script(str(self.document))
        self.assertEqual(submitted.returncode, 0, submitted.stderr)
        reply = self.saved_prompt().with_name("review.md")
        run = reply.parent
        pane = self.fixture.agent.submitted[-1][0]
        row = self.fixture.agent.row(pane)
        instance = str(worker_panes.worker_pass(row, run)["instance_id"])
        prompts = tuple(self.fixture.agent.submitted)
        self.assertEqual(sum(f"DONE {instance}" in line for _, line in prompts), 1)
        progress_history.complete_dispatch(run, row.name, instance, status="error")
        ended = worker_panes.worker_pass(row, run)
        self.assertEqual(ended["status"], "error")
        self.fixture.agent.complete(pane)
        send_notice = send.send
        reads: list[subprocess.CompletedProcess[str]] = []

        def read_during_delivery(options: send.Options) -> send.Result:
            delivered = send_notice(options)
            pending = worker_panes.worker_pass(row, run)
            self.assertFalse(pass_notices.is_settled(run, instance, "done"))
            self.assertEqual(pending["status"], "error")
            reads.append(self.run_script("--read", str(reply), "--run-directory", str(run)))
            return delivered

        with patch.dict(os.environ, self.environment), patch.object(send, "send", side_effect=read_during_delivery):
            self.assertEqual(self.fixture.finish(row.name), turn_end.TurnOutcome.DONE)
        during_delivery, = reads
        after_delivery = self.run_script("--read", str(reply), "--run-directory", str(run))
        for result in (during_delivery, after_delivery):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(self.fixture.agent.replies[-1], result.stdout)
        state = cast(dict[str, dict[str, dict[str, object]]], json.loads((run / unit_runs.STATE_FILE).read_text()))
        saved = state["pass"][row.name]
        self.assertEqual((saved["instance_id"], saved["status"], saved["finished_at"]),
                         (instance, "error", ended["finished_at"]))
        self.assertTrue(pass_notices.is_settled(run, instance, "done"))
        self.assertEqual(tuple(self.fixture.agent.submitted), prompts)

    def test_read_prints_the_validated_reply_when_the_file_changes(self) -> None:
        self.environment["CODEX_THREAD_ID"] = str(self.fixture.fixture.parent.current_session)
        self.world.activate(self.environment["CODEX_THREAD_ID"], "w1:p0", "codex")
        self.fixture.agent.without_done = False
        self.fixture.agent.finish_after = 1
        with self.world.process_starts():
            submitted = self.run_script(str(self.document))
        self.assertEqual(submitted.returncode, 0, submitted.stderr)
        pane = self.fixture.agent.submitted[-1][0]
        self.fixture.agent.complete(pane)
        with patch.dict(os.environ, self.environment):
            self.assertEqual(self.fixture.finish(self.fixture.agent.row(pane).name), turn_end.TurnOutcome.DONE)
        reply = self.saved_prompt().with_name("review.md")
        original = reply.read_text(encoding="utf-8")
        check_done = worker_admission.reply_ends_dispatch

        for delete_reply in (False, True):
            with self.subTest(delete_reply=delete_reply):
                _ = reply.write_text(original, encoding="utf-8")

                def change_after_check(text: str, dispatch_id: str) -> bool:
                    matches = check_done(text, dispatch_id)
                    if matches:
                        if delete_reply:
                            reply.unlink()
                        else:
                            _ = reply.write_text("Replacement reply.\nDONE stale-id\n", encoding="utf-8")
                    return matches

                with patch.object(worker_admission, "reply_ends_dispatch", new=change_after_check):
                    result = self.run_script("--read", str(reply), "--run-directory", str(reply.parent))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, f"{original.strip()}\n\nSaved: {reply}\n")
                if delete_reply:
                    self.assertFalse(reply.exists())
                else:
                    self.assertIn("DONE stale-id", reply.read_text(encoding="utf-8"))

    def test_showrunner_review_opens_a_worker_under_the_calling_showrunner(self) -> None:
        record = staff.snapshot()
        owner = record.parent_of(self.fixture.fixture.parent)
        assert owner is not None
        doc = self.root / "showrunner-production.md"
        _ = doc.write_text("# Production\n")
        owner = staff.set_doc(owner.id, staff.LiveDoc(remote.local_machine(), doc))
        self.environment["CODEX_THREAD_ID"] = str(owner.current_session)
        source, _ = transcript_fixture(owner, staff.CodexBackend(Path.home() / ".codex"))
        with source.open("a") as output:
            _ = output.write(json.dumps({"type": "turn_context", "payload": {
                "model": "gpt-main", "effort": "high"}}) + "\n")
        self.world.activate(str(owner.current_session), "w1:p0", "codex")
        self.fixture.agent.without_done = False
        published: list[staff.StaffRow] = []
        def observe() -> None:
            published.extend(staff.snapshot().find(kind="worker", parent=owner.id))
        self.fixture.agent.during_prompt = observe
        with self.world.process_starts():
            result = self.run_script(str(self.document))
        self.assertEqual(result.returncode, 0, result.stderr)
        reviewer, = published
        with patch.dict(os.environ, self.environment):
            event = turn_end.WorkerEvent(str(reviewer.current_session), reply=self.fixture.agent.replies[-1])
            self.assertEqual(turn_end.handle(event), turn_end.TurnOutcome.DONE)
        self.assertEqual(reviewer.parent, staff.ReportsTo(owner.id))
        self.assertEqual(len(self.world.launches), 1)
        self.assertEqual(self.router.commands[-1][self.router.commands[-1].index("--target") + 1], "staff-worker")
        self.assertEqual(self.saved_prompt().with_name("review.md").read_text().strip(), self.fixture.agent.replies[-1])

    def test_managed_astra_review_opens_in_its_run_when_the_owner_holds_an_ended_run(self) -> None:
        owner = staff.snapshot().parent_of(self.fixture.fixture.parent)
        assert owner is not None
        self.environment["CODEX_THREAD_ID"] = str(owner.current_session)
        source, _ = transcript_fixture(owner, staff.CodexBackend(Path.home() / ".codex"))
        with source.open("a") as output:
            _ = output.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-main", "effort": "high"}}) + "\n")
        self.world.activate(str(owner.current_session), "w1:p0", "codex")
        self.fixture.agent.without_done = False
        earlier = self.root / "runs" / "astra-a-earlier"
        run = self.root / "runs" / "astra-z-new"
        for folder in (earlier, run):
            folder.mkdir(parents=True)
        old_state = earlier / unit_runs.STATE_FILE
        _ = old_state.write_text(json.dumps({unit_runs.OWNER_FIELD: owner.id, "status": "completed", "finished_at": 1}))
        before = old_state.read_bytes()
        reply = run / "review.md"
        log = run / "codex.log"
        with patch.dict(os.environ, self.environment, clear=True), self.world.process_starts():
            result = astra_review.run_review(reply, "Review these test changes.\n", log, cwd=self.root)
        self.assertIs(result, worker.DispatchSubmission.SUBMITTED, log.read_text())
        reviewer, = staff.snapshot().find(kind="worker", parent=owner.id)
        self.assertEqual(worker_panes.worker_run(reviewer), run)
        self.assertEqual(len(self.world.launches), 1)
        self.assertEqual(old_state.read_bytes(), before)

    def test_direct_astra_review_opens_past_an_inherited_ended_run(self) -> None:
        owner = self.fixture.fixture.parent
        ended = self.fixture.run_dir
        state = unit_runs.read_run_fields(ended)
        state.update(status="completed", finished_at=1)
        old_state = ended / unit_runs.STATE_FILE
        _ = old_state.write_text(json.dumps(state))
        before = old_state.read_bytes()
        self.world.activate(str(owner.current_session), "w1:p0", "codex")
        self.fixture.agent.without_done = False
        environment = dict(self.environment, UNIT_RUN_DIR=str(ended), CODEX_THREAD_ID=str(owner.current_session))
        run = self.root / "runs" / "direct-review"
        run.mkdir(parents=True)
        reply = run / "review.md"
        arguments = ["--role", "review", "--operation", "astra-review", "--target", "staff-worker",
            "--policy", "astra-reviewer", "--new-worker", "astra-reviewer", "--session-dir", str(run),
            "--cwd", str(self.root), "--prompt", str(self.document), "--reply-file", str(reply)]
        with self.world.process_starts():
            result = invoke_cli(assign, assign.main, arguments, environment, self.root)

        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("submitted", result.stdout.splitlines())
        reviewer, = staff.snapshot().find(kind="worker", parent=owner.id)
        self.assertEqual(worker_panes.worker_pass(reviewer, run)["status"], "active")
        self.assertEqual(len(self.world.launches), 1)
        self.assertEqual(self.world.requests[-1][2]["UNIT_RUN_DIR"], str(run))
        self.assertEqual(old_state.read_bytes(), before)

    def test_direct_astra_review_uses_its_run_when_two_runs_are_open(self) -> None:
        owner = self.fixture.fixture.parent
        ended = self.fixture.run_dir.with_name("a-ended")
        ended.mkdir()
        _ = (ended / unit_runs.STATE_FILE).write_text(json.dumps({unit_runs.OWNER_FIELD: owner.id,
            "status": "completed", "finished_at": 1}))
        self.world.activate(str(owner.current_session), "w1:p0", "codex")
        self.fixture.agent.without_done = False
        environment = dict(self.environment, UNIT_RUN_DIR=str(ended), CODEX_THREAD_ID=str(owner.current_session))
        run = self.root / "runs" / "direct-review"
        run.mkdir(parents=True)
        arguments = ["--role", "review", "--operation", "astra-review", "--target", "staff-worker",
            "--policy", "astra-reviewer", "--new-worker", "astra-reviewer", "--session-dir", str(run),
            "--cwd", str(self.root), "--prompt", str(self.document), "--reply-file", str(run / "review.md")]
        with self.world.process_starts():
            result = invoke_cli(assign, assign.main, arguments, environment, self.root)

        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("submitted", result.stdout.splitlines())
        self.assertEqual(self.world.requests[-1][2]["UNIT_RUN_DIR"], str(run))
        reviewer, = staff.snapshot().find(kind="worker", parent=owner.id)
        self.assertEqual(worker_panes.worker_pass(reviewer, run)["status"], "active")


if __name__ == "__main__":
    _ = unittest.main()
