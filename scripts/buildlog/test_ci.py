#!/usr/bin/env python3
"""Check CI poll stamps and automatic rerun records."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.buildlog import ci, store
from scripts.buildlog.test_index import point_root_at
from scripts.lib import installed_tools, machines
from scripts.message import send_budget
from scripts.production import duty_alert, staff


RUNNER_LOST = ("The self-hosted runner lost communication with the server. Verify the machine is running and has "
               + "a healthy network connection. Anything in your workflow that terminates the runner process, "
               + "starves it for CPU/Memory, or blocks its network access can cause this error.")


class InstalledToolTests(unittest.TestCase):
    """Run private programs that only a profile folder has, as in a system service."""

    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # With GH_TOKEN set, gh_get writes no sign-in state.
        self.enterContext(mock.patch.dict(os.environ, {"PATH": str(self.root / "path"), "GH_TOKEN": "fixture"}))
        _ = self.enterContext(mock.patch.object(installed_tools, "profile_tool_paths", new=self.profile_places))

    def profile_places(self, name: str) -> tuple[Path, ...]:
        return (self.root / "profile" / name,)

    def install(self, name: str, text: str) -> None:
        [program] = self.profile_places(name)
        program.parent.mkdir(exist_ok=True)
        _ = program.write_text(f"#!/bin/sh\n{text}\n")
        program.chmod(0o755)

    def test_both_programs_are_found_when_path_leaves_them_out(self) -> None:
        requests = self.root / "requests"
        self.install("github-warm-status", "exit 0")
        self.install("gh", f"echo \"$*\" >> '{requests}'\necho '{{}}'")
        self.assertTrue(ci.warm())
        self.assertEqual(ci.gh_get("rate_limit", {}), {})
        ci.cancel_run("fixture/repo", 7)
        self.assertEqual(requests.read_text().splitlines(),
                         ["api -X GET rate_limit", "run cancel 7 --repo fixture/repo"])

    def test_a_missing_program_and_a_cold_sign_in_have_different_causes(self) -> None:
        with self.assertRaisesRegex(ci.GhError, "github-warm-status is not installed"):
            ci.check_sign_in()
        self.assertFalse(ci.warm())
        self.install("github-warm-status", "exit 1")
        with self.assertRaisesRegex(ci.GhError, "the GitHub sign-in is cold"):
            ci.check_sign_in()
        self.assertFalse(ci.warm())
        with self.assertRaisesRegex(ci.GhError, "No such file or directory: 'gh'"):
            _ = ci.gh_get("rate_limit", {})


class CiPollTests(unittest.TestCase):
    root: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    gh_calls: int = 0
    warm_code: int = 0
    gh_response: object = None
    gh_error: str | None = None

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.gh_routes: dict[str, object] = {}
        self.gh_pages: dict[tuple[str, str], object] = {}
        self.gh_failures: dict[str, str] = {}
        self.gh_paths: list[str] = []
        self.reruns: list[list[str]] = []
        self.refuse_cold_rerun: bool = False
        self.alerts: list[list[str]] = []
        self.alert_accepted: bool = True

    @override
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary) / "buildlog"
        point_root_at(self, self.root)
        self.enterContext(mock.patch.dict(os.environ, {"HOME": temporary}))
        self.gh_calls = 0
        self.warm_code = 0
        self.gh_response = {"total_count": 0, "workflow_runs": []}
        self.gh_error = None
        _ = self.enterContext(mock.patch.object(subprocess, "run", new=self.fake_run))

    def fake_run(self, args: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        if args == ["github-warm-status"]:
            return subprocess.CompletedProcess(args, self.warm_code)
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        if len(args) > 1 and Path(args[1]).name == "send.py":
            self.alerts.append(args)
            if self.alert_accepted:
                return subprocess.CompletedProcess(args, 0, "SENT: fixture\n", "")
            return subprocess.CompletedProcess(args, 3, "FAILED: fixture\n", "")
        if args[:4] == ["gh", "api", "-X", "GET"]:
            self.gh_calls += 1
            self.gh_paths.append(args[4])
            if self.gh_error is not None:
                return subprocess.CompletedProcess(args, 1, "", self.gh_error)
            if args[4] in self.gh_failures:
                return subprocess.CompletedProcess(args, 1, "", self.gh_failures[args[4]])
            page = next((arg for arg in args[5:] if arg.startswith("page=")), "page=1")
            route = args[4], page
            if route in self.gh_pages:
                response = self.gh_pages[route]
            else:
                response = self.gh_routes[args[4]] if self.gh_routes else self.gh_response
            return subprocess.CompletedProcess(args, 0, json.dumps(response), "")
        self.assertEqual(args[:3], ["gh", "run", "rerun"])
        self.reruns.append(args)
        if self.refuse_cold_rerun:
            self.refuse_cold_rerun = False
            self.warm_code = 1
            return subprocess.CompletedProcess(args, 1, "", "To get started with GitHub CLI, please run: gh auth login")
        return subprocess.CompletedProcess(args, 0, "", "")

    def stamp(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads((self.root / "ci" / "polled.json").read_text()))

    def test_a_kill_reads_the_running_jobs_and_cancels_one_run(self) -> None:
        repo, run_id = "fixture/repo", 7
        attempt = f"repos/{repo}/actions/runs/{run_id}/attempts/2"
        self.gh_routes[attempt] = {"id": run_id, "status": "in_progress", "conclusion": None}
        self.gh_routes[f"{attempt}/jobs"] = {"total_count": 3, "jobs": [
            {"id": number, "status": status} for number, status in enumerate(("completed", "in_progress", "queued"))]}
        self.assertEqual([job["id"] for job in ci.running_jobs(repo, run_id, 2)], [1])
        self.assertEqual(ci.attempt_run(repo, run_id, 2)["status"], "in_progress")
        self.assertEqual(self.gh_paths, [f"{attempt}/jobs", attempt])

        calls: list[list[str]] = []
        answers: list[subprocess.CompletedProcess[str] | Exception] = [subprocess.CompletedProcess([], 0, "", "")]

        def github(args: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual((options["stdin"], options["timeout"]), (subprocess.DEVNULL, ci.GH_TIMEOUT_S))
            self.assertEqual(cast(dict[str, str], options["env"])["GH_PROMPT_DISABLED"], "1")
            calls.append(args)
            answer = answers[0]
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch.object(subprocess, "run", new=github):
            ci.cancel_run(repo, run_id)
            self.assertEqual(calls, [["gh", "run", "cancel", "7", "--repo", repo]])
            for failure in (subprocess.CompletedProcess([], 1, "", "HTTP 500"), subprocess.TimeoutExpired("gh", 1),
                            OSError("no gh")):
                answers[0] = failure
                with self.subTest(failure=type(failure).__name__):
                    with self.assertRaises(ci.GhError):
                        ci.cancel_run(repo, run_id)
                    with self.assertRaises(ci.GhError):
                        _ = ci.attempt_run(repo, run_id, 2)
                    with self.assertRaises(ci.GhError):
                        _ = ci.running_jobs(repo, run_id, 2)

    def test_one_cause_has_different_texts(self) -> None:
        def refusal(path: str, number: int) -> subprocess.CompletedProcess[str]:
            text = f"gh: rate limit exceeded, request ID {number} (HTTP 403)"
            return subprocess.CompletedProcess([path], 1, "", text)

        def lost_connection(path: str, number: int) -> subprocess.CompletedProcess[str]:
            text = (f'Get "https://api.github.com/{path}?per_page=100": '
                    + f"read tcp 192.0.2.1:{50000 + number}->192.0.2.2:443: read: connection reset by peer")
            return subprocess.CompletedProcess([path], 1, "", text)

        def timeout(path: str, _number: int) -> subprocess.TimeoutExpired:
            return subprocess.TimeoutExpired(["gh", "api", path], 1)

        for failure in (refusal, lost_connection, timeout):
            errors: list[ci.GhError] = []
            for number in (1, 2):
                path = f"runs/{number}/jobs"
                with (mock.patch.object(subprocess, "run", side_effect=[failure(path, number)]),
                      self.assertRaises(ci.GhError) as raised):
                    _ = ci.gh_get(path, {})
                errors.append(raised.exception)
            with self.subTest(failure=failure.__name__):
                self.assertEqual(errors[0].cause, errors[1].cause)
                self.assertNotEqual(str(errors[0]), str(errors[1]))

    def runner_loss_run(self, repo: str, run_id: int) -> dict[str, object]:
        path = f"repos/{repo}/actions/runs/{run_id}"
        stamp = store.utc_iso(time.time())
        run: dict[str, object] = {"id": run_id, "run_attempt": 1, "status": "completed", "conclusion": "failure",
                                  "updated_at": stamp}
        self.gh_routes[path] = run
        self.gh_routes[f"{path}/attempts/1/jobs"] = {"total_count": 1, "jobs": [
            {"id": run_id, "name": "macOS: Compile and Test", "runner_name": "hana-macos",
             "status": "completed", "conclusion": "failure", "completed_at": stamp}]}
        self.gh_routes[f"repos/{repo}/check-runs/{run_id}/annotations"] = [
            {"annotation_level": "failure", "message": RUNNER_LOST}]
        return run

    def rerun_records(self) -> list[dict[str, object]]:
        return [row for path in (self.root / "ci").glob("*.jsonl")
                for row in store.streamed_rows(path) if row["kind"] == "ci_rerun"]

    def test_complete_poll_records_utc_time_and_completion(self) -> None:
        self.assertEqual(ci.ci(), 0)

        state = cast(dict[str, object], self.stamp()[ci.REPOS[0]])
        self.assertIs(state["complete"], True)
        at = datetime.fromisoformat(cast(str, state["polled_at"]).replace("Z", "+00:00"))
        self.assertEqual(at.utcoffset(), timedelta(0))
        self.assertEqual(self.gh_calls, 1)

    def test_capped_poll_records_incomplete_stamp(self) -> None:
        with mock.patch.object(ci, "REQUEST_CAP", 1):
            self.assertEqual(ci.ci(), 0)

        state = cast(dict[str, object], self.stamp()[ci.REPOS[0]])
        self.assertIs(state["complete"], False)
        self.assertIsInstance(state["polled_at"], str)

    def test_cold_credentials_leave_prior_stamp_unchanged(self) -> None:
        path = self.root / "ci" / "polled.json"
        path.parent.mkdir(parents=True)
        prior = b'{"prior":true}\n'
        _ = path.write_bytes(prior)
        self.warm_code = 1

        with redirect_stdout(StringIO()) as output:
            self.assertEqual(ci.ci(), 0)

        self.assertEqual(path.read_bytes(), prior)
        self.assertEqual(self.gh_calls, 0)
        self.assertEqual(self.alerts, [])
        self.assertEqual(output.getvalue(),
                         "buildlog ci: GitHub credentials are cold (github-warm-status); skipped until github-warmup\n")

    def fixture_alert_route(self, machine: str) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"BUILDLOG_DIR": str(self.root)}, clear=True)))
        _ = self.enterContext(mock.patch.object(machines, "this_machine", return_value=machine))
        _ = self.enterContext(mock.patch.object(send_budget, "seconds", return_value=2.0))
        holder = duty_alert.Recipient(staff.StaffId("fixture-alerts"))
        route = self.enterContext(mock.patch.object(duty_alert, "recipient", return_value=holder))
        self.addCleanup(lambda: self.assertTrue(all(
            call.args == (staff.Duty.UNROUTED_ALERTS,) for call in route.call_args_list)))

    def assert_sign_in_alert(self, machine: str) -> None:
        [command] = self.alerts
        self.assertEqual(command[command.index("--text") + 1],
                         f"GitHub sign-in on {machine} is refused (HTTP 401): the stored gh token no longer works.")
        self.assertEqual(command[command.index("--to") + 1], "staff:fixture-alerts")
        self.assertIn("--once-per-key", command)

    def test_natedev_sign_in_refusal_alert(self) -> None:
        self.fixture_alert_route("natedev")
        self.gh_error = "gh: Bad credentials (HTTP 401)\nAdditional detail"
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(ci.ci(), 1)
        self.assertNotIn("github-warmup", output.getvalue())
        self.assertEqual(self.gh_calls, 1)
        self.assert_sign_in_alert("natedev")

    def test_mac_sign_in_refusal_alert(self) -> None:
        self.fixture_alert_route("mac")
        self.gh_error = "gh: Bad credentials"
        ci.check_runner_losses()
        self.assertEqual(self.gh_calls, 1)
        self.assert_sign_in_alert("mac")

    def test_agent_refusal_after_warm_check_does_not_send_sign_in_alert(self) -> None:
        self.fixture_alert_route("mac")
        self.gh_error = "gpg: agent refused operation\ngh: HTTP 401"
        self.assertEqual(ci.ci(), 1)
        self.assertEqual(self.alerts, [])

    def test_sign_in_alert_waits_for_a_success_before_sending_again(self) -> None:
        self.fixture_alert_route("natedev")
        self.gh_error = "gh: HTTP 401"
        self.assertEqual(ci.ci(), 1)
        ci.check_runner_losses()
        self.assert_sign_in_alert("natedev")
        original = self.alerts[0]

        self.gh_error = "connection unavailable"
        self.assertEqual(ci.ci(), 1)
        self.gh_error = "gh: HTTP 401"
        self.assertEqual(ci.ci(), 1)
        self.assertEqual(self.alerts, [original])

        self.gh_error = None
        self.assertEqual(ci.ci(), 0)
        self.gh_error = "gh: HTTP 401"
        self.assertEqual(ci.ci(), 1)
        self.assertEqual(len(self.alerts), 2)
        self.assertNotEqual(self.alerts[0], self.alerts[1])

    def test_sign_in_alert_reuses_key_after_delivery_failure(self) -> None:
        self.fixture_alert_route("natedev")
        self.gh_error = "gh: HTTP 401"
        self.alert_accepted = False
        self.assertEqual(ci.ci(), 1)
        self.alert_accepted = True
        self.assertEqual(ci.ci(), 1)
        self.assertEqual(ci.ci(), 1)
        self.assertEqual(len(self.alerts), 2)
        self.assertEqual(self.alerts[0], self.alerts[1])

    def test_github_error_leaves_prior_stamp_unchanged(self) -> None:
        path = self.root / "ci" / "polled.json"
        path.parent.mkdir(parents=True)
        prior = b'{"prior":true}\n'
        _ = path.write_bytes(prior)
        self.gh_error = "unavailable"

        self.assertEqual(ci.ci(), 1)

        self.assertEqual(path.read_bytes(), prior)

    def test_minute_checks_rerun_only_runner_loss_once(self) -> None:
        repo = "hanallc/hana"
        runs = f"repos/{repo}/actions/runs"
        run_id = 47133455031
        path = f"{runs}/{run_id}"
        now = time.time()
        stamp = store.utc_iso(now)
        active = {"id": run_id, "run_attempt": 2, "status": "in_progress", "created_at": stamp}
        earlier = {**active, "run_attempt": 1, "status": "completed", "conclusion": "success",
                   "name": "CI", "event": "push", "head_branch": "main", "head_sha": "source",
                   "run_started_at": stamp, "updated_at": stamp, "html_url": "https://example.test/run"}
        cut_step = {"name": "Run the macOS-gated tests", "started_at": stamp, "status": "in_progress",
                    "conclusion": None, "completed_at": None}
        mac_job_id = 144414973347
        mac_job = {"id": mac_job_id, "name": "macOS: Compile and Test", "runner_name": "hana-macos",
                   "status": "completed", "conclusion": "failure", "completed_at": stamp, "steps": [cut_step]}
        self.gh_routes.update({runs: {"workflow_runs": [active]}, path: active,
                               f"{path}/attempts/1": earlier, f"{path}/attempts/1/jobs": {"jobs": []}})
        self.assertEqual(ci.ci(), 0)
        self.assertEqual(self.reruns, [])

        command = ["gh", "run", "rerun", str(run_id), "--failed", "--repo", repo]
        rows = self.root / "ci" / f"{store.month(now)}.jsonl"
        cases = ((run_id, 2, "requested"), (run_id, 3, "already_requested"), (run_id + 1, 1, "requested"))
        for row_count, (current_run, attempt, expected) in enumerate(cases, 1):
            with self.subTest(run_id=current_run, attempt=attempt):
                job_id = mac_job_id + row_count - 1
                run = {**earlier, "id": current_run, "run_attempt": attempt, "conclusion": "failure"}
                path = f"{runs}/{current_run}"
                self.gh_routes[runs] = {"workflow_runs": [run]}
                self.gh_routes[path] = run
                completed_at = store.utc_iso(now - 6 * 60) if expected == "already_requested" else stamp
                self.gh_routes[f"{path}/attempts/{attempt}/jobs"] = {
                    "total_count": 1, "jobs": [{**mac_job, "id": job_id, "completed_at": completed_at}]}
                self.gh_routes[f"repos/{repo}/check-runs/{job_id}/annotations"] = [
                    {"annotation_level": "failure", "message": RUNNER_LOST}]
                ci.check_runner_losses()
                expected_commands = [command]
                if current_run != run_id:
                    expected_commands.append(["gh", "run", "rerun", str(current_run), "--failed", "--repo", repo])
                self.assertEqual(self.reruns, expected_commands)
                events = [row for row in store.streamed_rows(rows) if row["kind"] == "ci_rerun"]
                self.assertEqual(len(events), row_count)
                row = events[-1]
                self.assertEqual((row["repo"], row["run_id"], row["attempt"], row["outcome"]),
                                 (repo, current_run, attempt, expected))
                self.assertEqual(row["jobs"], [{"job_id": job_id, "name": mac_job["name"]}])
                self.assertIn(cast(str, row["reason"]), RUNNER_LOST)

        checked = self.gh_calls
        ci.check_runner_losses()
        self.assertEqual(self.gh_calls - checked, 1)

        with self.subTest(finding="F002"):
            self.check_rerun_target_change(repo, run_id + 2)
        with self.subTest(finding="F005"):
            self.check_rerun_log_after_stop(repo, run_id + 4)
        with self.subTest(finding="F013"):
            self.check_repeated_listing_row(repo, run_id + 11)
        for offset, case in enumerate(("empty", "two pages", "different failure", "budget ends on page two"), 7):
            with self.subTest(annotations=case):
                self.check_annotation_evidence(repo, run_id + offset, case)

    def check_repeated_listing_row(self, repo: str, run_id: int) -> None:
        runs = f"repos/{repo}/actions/runs"
        run = self.runner_loss_run(repo, run_id)
        self.gh_routes[runs] = {"workflow_runs": [{**run, "status": "in_progress"}, run, run]}
        before = list(self.reruns)
        self.gh_paths.clear()
        ci.check_runner_losses()
        self.assertEqual(self.reruns, [*before, ["gh", "run", "rerun", str(run_id), "--failed", "--repo", repo]])
        self.assertEqual([row["outcome"] for row in self.rerun_records() if row["run_id"] == run_id], ["requested"])
        self.assertEqual(self.gh_paths.count(f"{runs}/{run_id}/attempts/1/jobs"), 1)

    def check_annotation_evidence(self, repo: str, run_id: int, case: str) -> None:
        runs = f"repos/{repo}/actions/runs"
        self.gh_routes[runs] = {"workflow_runs": [self.runner_loss_run(repo, run_id)]}
        path = f"repos/{repo}/check-runs/{run_id}/annotations"
        loss = {"annotation_level": "failure", "message": RUNNER_LOST}
        self.gh_routes[path] = [] if case == "empty" else [loss] * 100
        other_failure = {"annotation_level": "failure", "message": "Process completed with exit code 1."}
        self.gh_pages[path, "page=2"] = [other_failure if case == "different failure" else loss]
        prior = list(self.reruns)
        command = ["gh", "run", "rerun", str(run_id), "--failed", "--repo", repo]
        self.gh_paths.clear()
        if case == "budget ends on page two":
            elapsed = 0.0

            def slow_page(args: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                nonlocal elapsed
                if path in args and "page=2" in args:
                    timeout = cast(float, options["timeout"])
                    elapsed += timeout
                    raise subprocess.TimeoutExpired(args, timeout)
                return self.fake_run(args, **options)

            with (mock.patch.object(time, "monotonic", new=lambda: elapsed),
                  mock.patch.object(subprocess, "run", new=slow_page)):
                ci.check_runner_losses()
            self.assertEqual(elapsed, 20)
        else:
            ci.check_runner_losses()
            self.assertEqual(self.gh_paths.count(path), 1 if case == "empty" else 2)
        if case in {"empty", "budget ends on page two"}:
            self.assertEqual(self.reruns, prior)
            self.assertIsNone(self.saved_verdict(repo, run_id))
            self.gh_routes[path] = [loss]
            ci.check_runner_losses()
        if case == "different failure":
            self.assertEqual(self.reruns, prior)
            self.assertEqual(self.saved_verdict(repo, run_id), "rejected")
        else:
            self.assertEqual(self.reruns, [*prior, command])

    def check_rerun_target_change(self, repo: str, run_id: int) -> None:
        runs = f"repos/{repo}/actions/runs"
        prior_requests = list(self.reruns)
        run = self.runner_loss_run(repo, run_id)
        self.gh_routes[runs] = {"workflow_runs": [run]}
        path = f"{runs}/{run_id}"
        self.gh_routes[path] = {**run, "run_attempt": 2}
        ci.check_runner_losses()
        self.assertEqual(self.reruns, prior_requests, "The request reached an unchecked attempt")

        # A later eligible attempt must still be able to request a rerun.
        next_run = cast(dict[str, object], self.gh_routes[path])
        self.gh_routes[runs] = {"workflow_runs": [next_run]}
        self.gh_routes[f"{path}/attempts/2/jobs"] = self.gh_routes[f"{path}/attempts/1/jobs"]
        ci.check_runner_losses()
        self.assertEqual(self.reruns, [*prior_requests, ["gh", "run", "rerun", str(run_id), "--failed", "--repo", repo]])

    def check_rerun_log_after_stop(self, repo: str, first_run: int) -> None:
        runs = f"repos/{repo}/actions/runs"
        append_line = store.append_line
        cases = ((first_run, False, False), (first_run + 1, True, False), (first_run + 2, True, True))
        for run_id, append_completed, sync_fails in cases:
            with self.subTest(append_completed=append_completed, sync_fails=sync_fails):
                self.gh_routes[runs] = {"workflow_runs": [self.runner_loss_run(repo, run_id)]}
                prior_requests = list(self.reruns)
                prior_rows = self.rerun_records()

                def stop_at_log(path: Path, record: object) -> None:
                    if append_completed:
                        append_line(path, record)
                    raise OSError("Fixture stopped at the log append")

                with mock.patch.object(store, "append_line", new=stop_at_log):
                    with self.assertRaisesRegex(OSError, "Fixture stopped at the log append"):
                        ci.check_runner_losses()
                expected = [*prior_requests, ["gh", "run", "rerun", str(run_id), "--failed", "--repo", repo]]
                self.assertEqual(self.reruns, expected)
                self.gh_routes[runs] = {"workflow_runs": []}
                if sync_fails:
                    self.check_rerun_log_sync_failure()
                ci.check_runner_losses()
                ci.check_runner_losses()
                events = self.rerun_records()[len(prior_rows):]
                self.assertEqual([(row["run_id"], row["attempt"], row["outcome"]) for row in events],
                                 [(run_id, 1, "requested" if append_completed else "unconfirmed")])
                self.assertEqual(self.reruns, expected)

    def check_rerun_log_sync_failure(self) -> None:
        recovery = self.root / "ci_recovery.json"
        before = recovery.read_bytes()
        log = self.root / "ci" / f"{store.month(time.time())}.jsonl"
        log_stat = log.stat()
        fsync = os.fsync

        def fail_log_sync(descriptor: int) -> None:
            if os.path.samestat(os.fstat(descriptor), log_stat):
                raise OSError("Fixture could not sync the rerun log")
            fsync(descriptor)

        with mock.patch.object(os, "fsync", new=fail_log_sync):
            with self.assertRaisesRegex(OSError, "Fixture could not sync the rerun log"):
                ci.check_runner_losses()
        self.assertEqual(recovery.read_bytes(), before)

    def test_minute_ignores_other_failures_and_retries_cold_credentials(self) -> None:
        repo = "hanallc/hana"
        runs = f"repos/{repo}/actions/runs"
        now = time.time()
        stamp = store.utc_iso(now)
        cases = ((1, "failure", "failure", "failure"), (2, "cancelled", "cancelled", None),
                 (3, "timed_out", "timed_out", None), (4, "failure", "failure", None))
        self.gh_routes[runs] = {"workflow_runs": [
            {"id": run_id, "run_attempt": 1, "status": "queued", "created_at": stamp} for run_id, *_ in cases]}
        self.assertEqual(ci.ci(), 0)
        completed: list[dict[str, object]] = []
        for run_id, conclusion, job_result, step_result in cases:
            path = f"{runs}/{run_id}"
            run: dict[str, object] = {
                "id": run_id, "status": "completed", "conclusion": conclusion, "run_attempt": 1, "updated_at": stamp,
            }
            completed.append(run)
            self.gh_routes[path] = run
            self.gh_routes[f"{path}/attempts/1/jobs"] = {"total_count": 1, "jobs": [
                {"id": run_id, "status": "completed", "conclusion": job_result, "runner_name": "hana-macos",
                 "completed_at": stamp, "steps": [{"conclusion": step_result}]}]}
            self.gh_routes[f"repos/{repo}/check-runs/{run_id}/annotations"] = [
                {"annotation_level": "failure", "message": "Process completed with exit code 1."}]
        # The minute check must skip the jobs for a failure outside its time window.
        completed.append({**completed[0], "id": 5, "updated_at": store.utc_iso(now - 31 * 60)})
        self.gh_routes[runs] = {"workflow_runs": completed}

        checked = self.gh_calls
        self.warm_code = 1
        ci.check_runner_losses()
        self.assertEqual(self.gh_calls, checked)
        self.warm_code = 0
        ci.check_runner_losses()
        self.assertGreater(self.gh_calls, checked)
        self.assertEqual(self.reruns, [])
        self.assertFalse(any(row["kind"] == "ci_rerun" for path in (self.root / "ci").glob("*.jsonl")
                             for row in store.streamed_rows(path)))

        with self.subTest(finding="F003", case="rejected"):
            self.gh_paths.clear()
            ci.check_runner_losses()
            self.assertEqual(self.gh_paths, [runs])

        with self.subTest(finding="F003", case="retry after GitHub error"):
            # A run that leaves the listing loses its verdict.
            self.gh_routes[runs] = {"workflow_runs": []}
            ci.check_runner_losses()
            annotations = f"repos/{repo}/check-runs/4/annotations"
            self.gh_routes[runs] = {"workflow_runs": [completed[3]]}
            self.gh_failures[annotations] = "Fixture GitHub API error"
            self.gh_paths.clear()
            ci.check_runner_losses()
            self.assertIn(annotations, self.gh_paths)
            del self.gh_failures[annotations]
            self.gh_paths.clear()
            ci.check_runner_losses()
            self.assertIn(annotations, self.gh_paths)
            self.assertEqual(self.reruns, [])

        self.gh_routes[runs] = {"workflow_runs": [self.runner_loss_run(repo, 6)]}
        self.refuse_cold_rerun = True
        ci.check_runner_losses()
        self.assertEqual(len(self.reruns), 1)
        self.assertEqual(self.rerun_records(), [])
        self.warm_code = 0
        ci.check_runner_losses()
        ci.check_runner_losses()
        command = ["gh", "run", "rerun", "6", "--failed", "--repo", repo]
        self.assertEqual(self.reruns, [command, command])
        self.assertEqual([(row["run_id"], row["outcome"]) for row in self.rerun_records()], [(6, "requested")])

        cases = ("no failed job", "unfinished failure", "unfinished success", "short jobs reply", "null conclusion")
        for run_id, partial in enumerate(cases, 8):
            with self.subTest(incomplete_jobs=partial):
                self.check_incomplete_jobs(repo, run_id, partial)
        with self.subTest(finding="F008", case="expired before annotations"):
            run = self.runner_loss_run(repo, 13)
            self.gh_routes[runs] = {"workflow_runs": [run]}
            jobs_path = f"{runs}/13/attempts/1/jobs"
            reply = cast(ci.GhJobs, self.gh_routes[jobs_path])
            reply["jobs"][0]["completed_at"] = store.utc_iso(now - 6 * 60)
            self.gh_paths.clear()
            prior = list(self.reruns)
            ci.check_runner_losses()
            self.assertEqual(self.gh_paths, [runs, jobs_path])
            self.assertEqual(self.saved_verdict(repo, 13), "rejected")
            self.assertEqual(self.reruns, prior)

    def test_minute_retries_cold_refusal_at_budget_end(self) -> None:
        repo = "hanallc/hana"
        run_id = 7
        listing = f"repos/{repo}/actions/runs"
        self.gh_routes[listing] = {"workflow_runs": [self.runner_loss_run(repo, run_id)]}
        self.refuse_cold_rerun = True
        elapsed = 0.0

        def clock() -> float:
            return elapsed

        def refuse_rerun(args: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal elapsed
            result = self.fake_run(args, **options)
            if args[:3] == ["gh", "run", "rerun"] and result.returncode:
                elapsed += cast(float, options["timeout"])
            return result

        with (mock.patch.object(time, "monotonic", new=clock),
              mock.patch.object(subprocess, "run", new=refuse_rerun)):
            ci.check_runner_losses()
            self.assertEqual(len(self.reruns), 1)
            self.assertEqual(self.rerun_records(), [])
            self.warm_code = 0
            ci.check_runner_losses()
            ci.check_runner_losses()
        command = ["gh", "run", "rerun", str(run_id), "--failed", "--repo", repo]
        self.assertEqual(self.reruns, [command, command])
        self.assertEqual([(row["run_id"], row["outcome"]) for row in self.rerun_records()], [(run_id, "requested")])

    def saved_verdict(self, repo: str, run_id: int) -> str | None:
        state = cast(dict[str, dict[str, dict[str, dict[str, str]]]],
                     json.loads((self.root / "ci_recovery.json").read_text()))
        return state[repo].get("verdicts", {}).get(str(run_id), {}).get("1")

    def check_incomplete_jobs(self, repo: str, run_id: int, partial: str) -> None:
        listing = f"repos/{repo}/actions/runs"
        run = self.runner_loss_run(repo, run_id)
        self.gh_routes[listing] = {"workflow_runs": [run]}
        jobs_path = f"{listing}/{run_id}/attempts/1/jobs"
        complete = cast(dict[str, list[dict[str, object]]], self.gh_routes[jobs_path])
        job = complete["jobs"][0]
        incomplete = {
            "no failed job": [{**job, "conclusion": "success"}],
            "unfinished failure": [{**job, "status": "in_progress", "conclusion": None}],
            "unfinished success": [job, {"id": run_id + 100, "status": "in_progress", "conclusion": "success"}],
            "short jobs reply": [job],
            "null conclusion": [job, {**job, "id": run_id + 100, "conclusion": None}],
        }
        shown = incomplete[partial]
        self.gh_routes[jobs_path] = {"total_count": 2 if partial == "short jobs reply" else len(shown), "jobs": shown}
        prior_requests = list(self.reruns)
        ci.check_runner_losses()
        self.assertEqual(self.reruns, prior_requests)
        self.assertIsNone(self.saved_verdict(repo, run_id))
        self.gh_routes[jobs_path] = complete
        ci.check_runner_losses()
        self.assertEqual(self.reruns, [*prior_requests, ["gh", "run", "rerun", str(run_id), "--failed", "--repo", repo]])

    def test_minute_budget_stops_a_slow_pass_and_retries_unchecked_attempts(self) -> None:
        for newest, repeat_timeout in ((2, False), (4, True)):
            with self.subTest(repeat_timeout=repeat_timeout):
                self.check_minute_budget(newest, repeat_timeout)
        with self.subTest(case="slow incomplete reply"):
            self.check_first_slot_after_incomplete_reply()
        with self.subTest(case="new arrivals"):
            self.check_waiting_attempt_with_new_arrivals()

    def saved_queue(self, repo: str) -> list[list[int]]:
        state = cast(dict[str, dict[str, list[list[int]]]], json.loads((self.root / "ci_recovery.json").read_text()))
        return state[repo].get("queue", [])

    def check_waiting_attempt_with_new_arrivals(self) -> None:
        repo = "hanallc/hana"
        runs = f"repos/{repo}/actions/runs"
        waiting, older = 8, 7
        annotations = f"repos/{repo}/check-runs/{waiting}/annotations"
        listed = [self.runner_loss_run(repo, waiting), self.runner_loss_run(repo, older)]
        self.gh_routes[annotations] = []
        self.reruns.clear()
        start = time.time()
        elapsed = 0.0
        first_checks: list[str] = []

        def slow_jobs(args: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal elapsed
            if args[:4] == ["gh", "api", "-X", "GET"] and args[4].endswith("/attempts/1/jobs"):
                if args[4] != f"{runs}/{waiting}/attempts/1/jobs":
                    timeout = cast(float, options["timeout"])
                    elapsed += timeout
                    self.gh_paths.append(args[4])
                    raise subprocess.TimeoutExpired(args, timeout)
            return self.fake_run(args, **options)

        with (mock.patch.object(time, "time", new=lambda: start + elapsed),
              mock.patch.object(time, "monotonic", new=lambda: elapsed),
              mock.patch.object(subprocess, "run", new=slow_jobs)):
            for index, arrival in enumerate((None, 9, 10, 11)):
                elapsed = 60.0 * index
                if arrival is not None:
                    listed.insert(0, self.runner_loss_run(repo, arrival))
                self.gh_routes[runs] = {"workflow_runs": listed}
                self.gh_paths.clear()
                ci.check_runner_losses()
                first_checks.append(self.gh_paths[1])
                if index == 0:
                    self.assertEqual(self.reruns, [])
                    self.assertIsNone(self.saved_verdict(repo, waiting))
                    self.gh_routes[annotations] = [{"annotation_level": "failure", "message": RUNNER_LOST}]

        self.assertEqual(self.reruns, [["gh", "run", "rerun", str(waiting), "--failed", "--repo", repo]])
        self.assertEqual(first_checks, [f"{runs}/{run_id}/attempts/1/jobs" for run_id in (waiting, older, waiting, 9)])
        self.assertEqual([row["outcome"] for row in self.rerun_records() if row["run_id"] == waiting], ["requested"])

    def check_first_slot_after_incomplete_reply(self) -> None:
        repo = "hanallc/hana"
        runs = f"repos/{repo}/actions/runs"
        newest, older = 6, 5
        self.gh_routes[runs] = {"workflow_runs": [self.runner_loss_run(repo, newest), self.runner_loss_run(repo, older)]}
        newest_jobs = f"{runs}/{newest}/attempts/1/jobs"
        older_jobs = f"{runs}/{older}/attempts/1/jobs"
        self.gh_routes[newest_jobs] = {"total_count": 0, "jobs": []}
        self.gh_paths.clear()
        self.reruns.clear()
        elapsed = 0.0

        def slow_github(args: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal elapsed
            if args[:4] == ["gh", "api", "-X", "GET"]:
                duration = {runs: 1, newest_jobs: 16, older_jobs: 4}.get(args[4], 0)
                timeout = cast(float, options["timeout"])
                elapsed += min(duration, timeout)
                if duration > timeout:
                    raise subprocess.TimeoutExpired(args, timeout)
            return self.fake_run(args, **options)

        with (mock.patch.object(time, "monotonic", new=lambda: elapsed),
              mock.patch.object(subprocess, "run", new=slow_github)):
            ci.check_runner_losses()
            self.assertEqual(self.gh_paths, [runs, newest_jobs])
            self.assertEqual(self.reruns, [])
            self.assertEqual(self.saved_queue(repo), [[older, 1], [newest, 1]])
            self.gh_paths.clear()
            ci.check_runner_losses()
        self.assertEqual(self.gh_paths[:2], [runs, older_jobs])
        self.assertEqual(self.reruns, [["gh", "run", "rerun", str(older), "--failed", "--repo", repo]])
        self.assertEqual(self.saved_queue(repo), [[newest, 1]])

    def check_minute_budget(self, newest: int, repeat_timeout: bool) -> None:
        repo = "hanallc/hana"
        runs = f"repos/{repo}/actions/runs"
        older = newest - 1
        self.gh_routes[runs] = {"workflow_runs": [self.runner_loss_run(repo, newest), self.runner_loss_run(repo, older)]}
        newest_jobs = f"{runs}/{newest}/attempts/1/jobs"
        older_jobs = f"{runs}/{older}/attempts/1/jobs"
        self.gh_paths.clear()
        self.reruns.clear()
        elapsed = 0.0
        delay = True
        timeouts: list[float] = []

        def clock() -> float:
            return elapsed

        def slow_github(args: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal elapsed
            if args[:4] == ["gh", "api", "-X", "GET"]:
                if args[4] == runs:
                    elapsed += 1
                elif args[4] == newest_jobs and delay:
                    if not timeouts:
                        self.assertEqual(self.saved_queue(repo), [[older, 1], [newest, 1]])
                    timeout = cast(float, options["timeout"])
                    timeouts.append(timeout)
                    elapsed += timeout
                    raise subprocess.TimeoutExpired(args, timeout)
            return self.fake_run(args, **options)

        with (mock.patch.object(time, "monotonic", new=clock),
              mock.patch.object(subprocess, "run", new=slow_github)):
            ci.check_runner_losses()
            self.assertEqual(self.gh_paths, [runs])
            self.assertEqual(timeouts, [19])
            self.assertEqual(self.reruns, [])
            delay = repeat_timeout
            ci.check_runner_losses()
            if repeat_timeout:
                self.assertEqual(timeouts, [19, 19])
                self.assertEqual(self.reruns, [["gh", "run", "rerun", str(older), "--failed", "--repo", repo]])
                delay = False
                ci.check_runner_losses()
        self.assertLess(self.gh_paths.index(older_jobs), self.gh_paths.index(newest_jobs))
        self.assertEqual(self.reruns, [["gh", "run", "rerun", str(run_id), "--failed", "--repo", repo]
                                      for run_id in (older, newest)])
        self.assertEqual(self.saved_queue(repo), [])


if __name__ == "__main__":
    _ = unittest.main()
