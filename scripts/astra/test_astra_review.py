"""Tests for the Codex review of test changes and its pane routes."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from threading import Lock
from typing import cast, override
from unittest.mock import patch

from scripts.lib.fixture_test_support import set_up_fixture
from scripts.agents import codex_test_support as codex_fixture
from scripts.agents import detached_runs, remote, stop_resume
from scripts.astra import astra_review  # noqa: E402
from scripts.astra import astra_work  # noqa: E402
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id, fixture_worker, transcript_fixture
from scripts.production import document_job, staff, worker, worker_admission, worker_capacity  # noqa: E402
from scripts.production.development_roles import document_job_caller_kind
from scripts.production.production_doc import EnrolledPaths
from scripts.direct.recorder_fixture import invoke_recorder
from scripts.production import test_worker as worker_tests
from scripts.production.cli_fixture import invoke_cli
from scripts.herdr.test_worker_panes import PaneWorld
from scripts.herdr import pane_reader, herdr, pass_notices, side_pane, turn_end, worker_panes
from scripts.direct import assign, progress_history, remove_run_scratch, workers
from scripts.message import send
from scripts.lib.signal_test_support import install_signal_pid_guard  # noqa: E402
from scripts.lib import conf, file_lock, models_registry, unit_runs
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.test_models_registry import write_registry


def setUpModule() -> None:
    install_signal_pid_guard()
    codex_fixture.setUpModule()


class BehaviorReviewRouteTests(StaffTestCase):
    root: Path = Path()
    document: Path = Path()
    environment: dict[str, str] = {}
    run_folder: Path = Path()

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
        self.document = self.root / "proposal.md"
        _ = self.document.write_text("# Proposal\n", encoding="utf-8")
        self.environment = {**os.environ,
                            "HERDR_PANE_ID": "w1:p0",
                            "CLAUDE_CODE_SESSION_ID": "",
                            "CODEX_THREAD_ID": fixture_runtime_id("unregistered-review-caller")}
        _ = self.enterContext(patch.object(unit_runs, "ASTRA_RUN_ROOT", self.root / "runs"))
        self.world.activate(self.environment["CODEX_THREAD_ID"], "w1:p0", "codex")

    def run_review(self, staff_open_lock: contextlib.AbstractContextManager[object] | None = None) -> int:
        """Run one behavior review from the caller in the environment."""
        with patch.dict(os.environ, self.environment, clear=True):
            self.run_folder = astra_review.review_attempt_folder()
            lock = file_lock.take_exclusive(self.run_folder / "review.lock")
            assert isinstance(lock, file_lock.ExclusiveLock)
            try:
                return astra_review.run_review(
                    self.review, "Review these test changes.\n", self.log_file, cwd=self.root, dispatch_lock=lock,
                    staff_open_lock=staff_open_lock or contextlib.nullcontext(),
                    prepare_evidence=lambda: astra_review.PreparedReviewEvidence("Review the evidence.\n", ()))
            finally:
                lock.release()

    @property
    def review(self) -> Path:
        return self.run_folder / "review.md"

    @property
    def log_file(self) -> Path:
        return self.run_folder / "codex.log"

    def retry(self, folder: Path) -> tuple[int, str]:
        with patch.dict(os.environ, self.environment, clear=True), contextlib.redirect_stdout(io.StringIO()) as output:
            return astra_review.retry_review(folder), output.getvalue()

    def staff_review(self, name: str = "staff-review") -> None:
        """Submit a review whose completion ends its staff worker, as a saved run can record it."""
        self.run_folder = self.root / "runs" / name
        self.run_folder.mkdir(parents=True, exist_ok=True)
        prompt = self.run_folder / "prompt.md"
        _ = prompt.write_text("Phase astra-review — Review\nReview the document.\n")
        session = self.environment["CODEX_THREAD_ID"]
        owner = staff.snapshot().by_current_session(session)
        assert owner is not None
        private_helper = not unit_runs.points_to_run(owner, self.run_folder)
        for arguments in (["start-run", "--session-dir", str(self.run_folder), "--working-dir", str(self.root),
                           "--main-session-id", session, "--main-family", "codex",
                           "--main-model", "gpt-main", "--main-effort", "xhigh"],
                          ["start-phase", "--session-dir", str(self.run_folder),
                           "--phase-id", "astra-review", "--phase-title", "Review"]):
            recorded = invoke_recorder(arguments, self.environment, self.root)
            self.assertEqual(recorded.returncode, 0, recorded.stderr)
        if private_helper:
            state_file = self.run_folder / unit_runs.STATE_FILE
            state = unit_runs.read_run_fields(self.run_folder)
            _ = state_file.write_text(json.dumps({**state, unit_runs.PRIVATE_HELPER_SLOT: "astra-reviewer"}))
        with patch.dict(os.environ, self.environment, clear=True):
            self.assertEqual(worker.dispatch(owner.id, staff.WorkerName.parse("astra-reviewer"), "astra-reviewer", prompt,
                session_dir=self.run_folder, slot="astra-reviewer", phase="astra-review", kind="astra",
                launcher_command=["review"], reply=self.review,
                completion_actions=progress_history.CompletionActions(end_worker=True,
                    finish_phase="astra-review" if private_helper else "", finish_run=private_helper)),
                worker.DispatchSubmission.SUBMITTED)

    def test_run_as_a_program_names_the_reviewer_command(self) -> None:
        scripts = Path(astra_review.__file__).resolve().parents[1]
        for arguments in ((), (str(self.document), "focus"), ("--read", "review.md"), ("--retry", str(self.root)), ("--help",)):
            with self.subTest(arguments=arguments):
                result = subprocess.run([str(scripts / "lib/py"), str(scripts / "astra/astra_review.py"), *arguments],
                                        text=True, capture_output=True, check=False)
                self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assertIn("/reviewer <document>", result.stderr)

    def test_fresh_review_holds_staff_open_lock(self) -> None:
        lock = Lock()
        self.environment["CODEX_THREAD_ID"] = fixture_member("producer", name="document-review-lock").current_session

        def check(*_args: object) -> int:
            self.assertTrue(lock.locked())
            return 0

        with patch.object(astra_review, "fresh_review", side_effect=check) as fresh:
            self.assertEqual(self.run_review(lock), 0)
        fresh.assert_called_once()
        self.assertFalse(lock.locked())

    def test_review_starts_fresh_for_producers(self) -> None:
        live = fixture_member("producer", name="document-review-producer")
        test = fixture_member("test_producer", name="i1716-document-review-producer")
        for caller in (live, test):
            with self.subTest(caller=caller.kind):
                self.environment["CODEX_THREAD_ID"] = caller.current_session
                with patch.object(astra_review, "fresh_review", return_value=worker.DispatchSubmission.SUBMITTED) as fresh:
                    result = self.run_review()
                self.assertIs(result, worker.DispatchSubmission.SUBMITTED)
                fresh.assert_called_once()
                self.assertEqual(fresh.call_args.args[1], "Review the evidence.\n")
                self.assertEqual(fresh.call_args.args[3], caller)

    def test_review_retry_starts_a_live_job(self) -> None:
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
            first = self.retry(folder)
            second = self.retry(folder)
        self.assertEqual(first, (0, f"Review pending in {folder}.\n"))
        self.assertEqual(second, first)
        start.assert_called_once()
        launch = astra_work.read_document_job(folder).launch
        assert isinstance(launch, astra_work.JobLaunchUnproved)
        self.assertEqual(launch.account_home, str(home))

    def test_review_retry_reads_a_live_reply(self) -> None:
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

        with (patch.object(models_registry, "preview_snapshot", side_effect=AssertionError("read the model registry")),
              patch.object(document_job, "start_document_job", side_effect=AssertionError("job restarted"))):
            self.assertEqual(self.retry(folder), (0, "Saved review.\n"))

    def test_document_job_admission_does_not_read_config(self) -> None:
        with patch.object(conf, "read", side_effect=AssertionError("read config for a test role or a worker")):
            self.assertTrue(document_job_caller_kind("producer"))
            self.assertTrue(document_job_caller_kind("test_producer"))
            self.assertFalse(document_job_caller_kind("worker"))

    def test_staff_read_failure_keeps_the_original_error(self) -> None:
        failure = staff.StaffUnreadable("fixture staff read failed")
        with (patch.object(staff, "snapshot", side_effect=failure) as snapshot,
              self.assertRaises(staff.StaffUnreadable) as caught):
            _ = self.run_review()
        self.assertIs(caught.exception, failure)
        snapshot.assert_called_once_with()

    def test_the_review_runs_astra_read_only_on_the_workers_account_and_saves_the_reply(self) -> None:
        _ = write_registry((Path(os.environ["CONF_DIR"]) / "models.conf"), {
            "roles": {"designer": "claude:sonnet:high", "design_reviewer": "claude:opus:high"},
        })
        self.assertEqual(self.run_review(), 0, self.log_file.read_text())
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
        self.assertEqual(self.run_folder.parent, self.root / "runs")
        self.assertEqual(self.review.read_text().strip(), self.fixture.agent.final)

    def test_consultation_launch_uses_the_supplied_review_model_and_effort(self) -> None:
        report = self.root / "selected-review.md"
        arguments = ["--role", "review", "--operation", "astra-review", "--target", "consultation-pane",
                     "--new-worker", "selected-reviewer",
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

    def test_consultation_without_a_model_or_effort_is_refused_before_a_pane_opens(self) -> None:
        arguments = ["--role", "review", "--operation", "astra-review", "--target", "consultation-pane",
                     "--new-worker", "selected-reviewer", "--prompt", str(self.document), "--reply-file", str(self.root / "selected-review.md")]
        no_model = "The Astra review needs a model. Give --model.\n"
        no_effort = "The Astra review needs an effort. Give --effort.\n"
        neither = "The Astra review needs a model and an effort. Give --model and --effort.\n"
        for flags, refusal in ((("--model", "", "--effort", "high"), no_model),
                               (("--model", " ", "--effort", "high"), no_model),
                               (("--model", "gpt-review-fixture", "--effort", ""), no_effort),
                               (("--model", "gpt-review-fixture", "--effort", " "), no_effort),
                               ((), neither)):
            with self.subTest(flags=flags):
                result = invoke_cli(assign, assign.main, [*arguments, *flags], self.environment, self.root)
                self.assertEqual((result.returncode, result.stderr), (worker_panes.ExitCode.REFUSED, refusal))
                self.assertEqual(self.world.requests, [])

    def test_consultation_waits_after_idle_until_the_question_and_reply_reach_the_transcript(self) -> None:
        self.fixture.agent.consultation_delivery = "second wait"
        self.assertEqual(self.run_review(), 0, self.log_file.read_text())
        self.assertGreaterEqual(self.fixture.agent.wait_count, 2)
        self.assertEqual(self.review.read_text().strip(), self.fixture.agent.final)
        self.assertEqual(len(self.world.closed), 1)

    def test_consultation_that_never_accepts_the_question_fails_and_closes_without_a_report(self) -> None:
        self.fixture.agent.consultation_delivery = "never"
        with patch.object(pane_reader, "PROGRAM_TIMEOUT_SECONDS", 0.05):
            result = self.run_review()
        self.assertNotEqual(result, 0)
        self.assertIn("question was not accepted", self.log_file.read_text())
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
            result = self.run_review()
        self.assertEqual(result, 1)
        printed = self.log_file.read_text()
        self.assertEqual(self.review.read_text().strip(), self.fixture.agent.final)
        self.assertEqual(self.world.closed, [])
        self.assertEqual(len(self.world.signals), 1)
        self.assertIn(f"assign.sh: consultation close unproved: {close_results[0].reason};", printed)
        label = self.world.locations[retained_panes[0]]["label"]
        self.assertIn(f"pane {retained_panes[0]} ({label}) stays open", printed)

    def test_a_codex_failure_returns_its_status_and_saves_the_error(self) -> None:
        self.fixture.agent.error = "model gpt-6-astra is not available on this plan"
        result = self.run_review()
        self.assertEqual(result, 8)
        self.assertIn("model gpt-6-astra is not available", self.log_file.read_text())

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
                def observe_prompt() -> None:
                    during.append(staff.snapshot().rows)

                self.fixture.agent.during_prompt = observe_prompt
                self.assertEqual(self.run_review(), 0, self.log_file.read_text())
                self.assertEqual(during, [before])
                self.assertEqual(staff.snapshot().rows, before)
                self.assertEqual(self.review.read_text().strip(), self.fixture.agent.final)
                self.assertEqual(self.router.worker_commands, [])
                command = self.router.commands[-1]
                self.assertEqual(command[command.index("--target") + 1], "consultation-pane")
                self.assertEqual([entry[:2] for entry in self.world.commands
                                  if entry[:2] in (("agent", "prompt"), ("agent", "wait"), ("pane", "close"))],
                                 [("agent", "prompt"), ("agent", "wait"), ("pane", "close")])
                self.assertEqual(self.world.report_reads_at_wait, [0])
                self.assertEqual(len(self.world.closed), 1)
                self.assertIn("w1:p0", self.world.locations)

    def test_staff_review_saves_the_report_for_units_and_explicit_showrunner_assignments(self) -> None:
        # The second reviewer gets work in another run, so its earlier agent ends.
        _ = self.enterContext(patch.object(stop_resume, "release_source", side_effect=self.fixture.fixture.release_source))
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
                    self.staff_review(reviewed_run.name)
                run = self.run_folder
                review = self.review
                self.assertFalse(review.exists())
                self.assertIsInstance(progress_history.read_completed_reply(run, review),
                                      progress_history.NoValidatedDispatchReply)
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
                            self.assertTrue(saved.finished and saved.pane_closed and saved.recording_done)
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
                saved_report = progress_history.read_completed_reply(run, review)
                assert isinstance(saved_report, progress_history.ValidatedDispatchReply)
                self.assertEqual(review.read_text().strip(), self.fixture.agent.last_replies[str(row.current_session)])
                self.assertIn(self.fixture.agent.last_replies[str(row.current_session)], saved_report.text)
                self.assertEqual(self.world.requests[-1][1][self.world.requests[-1][1].index("--sandbox") + 1], "read-only")

    def test_read_delivers_late_done_after_launcher_error_before_the_notice_stamp(self) -> None:
        self.environment["CODEX_THREAD_ID"] = str(self.fixture.fixture.parent.current_session)
        self.world.activate(self.environment["CODEX_THREAD_ID"], "w1:p0", "codex")
        self.fixture.agent.without_done = False
        self.fixture.agent.finish_after = 1
        with self.world.process_starts():
            self.staff_review()
        reply = self.review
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
        reads: list[progress_history.ValidatedDispatchReply | progress_history.NoValidatedDispatchReply] = []

        def read_during_delivery(options: send.Options) -> send.Result:
            delivered = send_notice(options)
            pending = worker_panes.worker_pass(row, run)
            self.assertFalse(pass_notices.is_settled(run, instance, "done"))
            self.assertEqual(pending["status"], "error")
            reads.append(progress_history.read_completed_reply(run, reply))
            return delivered

        with patch.dict(os.environ, self.environment), patch.object(send, "send", side_effect=read_during_delivery):
            self.assertEqual(self.fixture.finish(row.name), turn_end.TurnOutcome.DONE)
        during_delivery, = reads
        after_delivery = progress_history.read_completed_reply(run, reply)
        for result in (during_delivery, after_delivery):
            assert isinstance(result, progress_history.ValidatedDispatchReply)
            self.assertIn(self.fixture.agent.replies[-1], result.text)
        state = cast(dict[str, dict[str, dict[str, object]]], json.loads((run / unit_runs.STATE_FILE).read_text()))
        saved = state["pass"][row.name]
        self.assertEqual((saved["instance_id"], saved["status"], saved["finished_at"]),
                         (instance, "error", ended["finished_at"]))
        self.assertTrue(pass_notices.is_settled(run, instance, "done"))
        self.assertEqual(tuple(self.fixture.agent.submitted), prompts)

    def test_read_returns_the_validated_reply_when_the_file_changes(self) -> None:
        self.environment["CODEX_THREAD_ID"] = str(self.fixture.fixture.parent.current_session)
        self.world.activate(self.environment["CODEX_THREAD_ID"], "w1:p0", "codex")
        self.fixture.agent.without_done = False
        self.fixture.agent.finish_after = 1
        with self.world.process_starts():
            self.staff_review()
        pane = self.fixture.agent.submitted[-1][0]
        self.fixture.agent.complete(pane)
        with patch.dict(os.environ, self.environment):
            self.assertEqual(self.fixture.finish(self.fixture.agent.row(pane).name), turn_end.TurnOutcome.DONE)
        reply = self.review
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
                    result = progress_history.read_completed_reply(reply.parent, reply)
                assert isinstance(result, progress_history.ValidatedDispatchReply)
                self.assertEqual(result.text, original)
                if delete_reply:
                    self.assertFalse(reply.exists())
                else:
                    self.assertIn("DONE stale-id", reply.read_text(encoding="utf-8"))


if __name__ == "__main__":
    _ = unittest.main()
