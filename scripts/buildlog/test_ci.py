#!/usr/bin/env python3
"""Check CI poll stamps and automatic rerun records."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.buildlog import ci, store
from scripts.buildlog.test_index import point_root_at


RUNNER_LOST = ("The self-hosted runner lost communication with the server. Verify the machine is running and has "
               + "a healthy network connection. Anything in your workflow that terminates the runner process, "
               + "starves it for CPU/Memory, or blocks its network access can cause this error.")


class CiPollTests(unittest.TestCase):
    root: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    gh_calls: int = 0
    warm_code: int = 0
    gh_response: object = None
    gh_error: str | None = None

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.gh_routes: dict[str, object] = {}
        self.gh_failures: dict[str, str] = {}
        self.gh_paths: list[str] = []
        self.reruns: list[list[str]] = []
        self.refuse_cold_rerun: bool = False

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
        if args[:4] == ["gh", "api", "-X", "GET"]:
            self.gh_calls += 1
            self.gh_paths.append(args[4])
            if self.gh_error is not None:
                return subprocess.CompletedProcess(args, 1, "", self.gh_error)
            if args[4] in self.gh_failures:
                return subprocess.CompletedProcess(args, 1, "", self.gh_failures[args[4]])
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

    def runner_loss_run(self, repo: str, run_id: int) -> dict[str, object]:
        path = f"repos/{repo}/actions/runs/{run_id}"
        stamp = store.utc_iso(time.time())
        run: dict[str, object] = {"id": run_id, "run_attempt": 1, "status": "completed", "conclusion": "failure",
                                  "updated_at": stamp}
        self.gh_routes[path] = run
        self.gh_routes[f"{path}/attempts/1/jobs"] = {"jobs": [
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

        self.assertEqual(ci.ci(), 0)

        self.assertEqual(path.read_bytes(), prior)
        self.assertEqual(self.gh_calls, 0)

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
                self.gh_routes[f"{path}/attempts/{attempt}/jobs"] = {"jobs": [{**mac_job, "id": job_id}]}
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
            self.gh_routes[f"{path}/attempts/1/jobs"] = {"jobs": [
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

        for run_id, at_budget_end in ((6, False), (7, True)):
            with self.subTest(refusal_at_budget_end=at_budget_end):
                self.check_cold_refusal(repo, run_id, at_budget_end)
        for run_id, partial in ((8, "no failed job"), (9, "unfinished failure"), (10, "unfinished success")):
            with self.subTest(incomplete_jobs=partial):
                self.check_incomplete_jobs(repo, run_id, partial)

    def check_cold_refusal(self, repo: str, run_id: int, at_budget_end: bool) -> None:
        listing = f"repos/{repo}/actions/runs"
        self.gh_routes[listing] = {"workflow_runs": [self.runner_loss_run(repo, run_id)]}
        self.refuse_cold_rerun = True
        request_count = len(self.reruns)
        prior_rows = self.rerun_records()
        elapsed = 0.0

        def clock() -> float:
            return elapsed

        def refuse_rerun(args: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal elapsed
            result = self.fake_run(args, **options)
            if at_budget_end and args[:3] == ["gh", "run", "rerun"] and result.returncode:
                elapsed += cast(float, options["timeout"])
            return result

        with (mock.patch.object(time, "monotonic", new=clock),
              mock.patch.object(subprocess, "run", new=refuse_rerun)):
            ci.check_runner_losses()
            self.assertEqual(len(self.reruns) - request_count, 1)
            self.assertEqual(self.rerun_records(), prior_rows)
            self.warm_code = 0
            ci.check_runner_losses()
            ci.check_runner_losses()
        command = ["gh", "run", "rerun", str(run_id), "--failed", "--repo", repo]
        self.assertEqual(self.reruns[request_count:], [command, command])
        events = self.rerun_records()[len(prior_rows):]
        self.assertEqual([(row["run_id"], row["outcome"]) for row in events], [(run_id, "requested")])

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
        }
        self.gh_routes[jobs_path] = {"jobs": incomplete[partial]}
        prior_requests = list(self.reruns)
        ci.check_runner_losses()
        self.assertEqual(self.reruns, prior_requests)
        self.gh_routes[jobs_path] = complete
        ci.check_runner_losses()
        self.assertEqual(self.reruns, [*prior_requests, ["gh", "run", "rerun", str(run_id), "--failed", "--repo", repo]])

    def test_minute_budget_stops_a_slow_pass_and_retries_unchecked_attempts(self) -> None:
        for newest, repeat_timeout in ((2, False), (4, True)):
            with self.subTest(repeat_timeout=repeat_timeout):
                self.check_minute_budget(newest, repeat_timeout)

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


if __name__ == "__main__":
    _ = unittest.main()
