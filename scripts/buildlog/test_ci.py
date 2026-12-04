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


class CiPollTests(unittest.TestCase):
    root: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    gh_calls: int = 0
    warm_code: int = 0
    gh_response: object = None
    gh_error: str | None = None

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.gh_routes: dict[str, object] = {}
        self.reruns: list[list[str]] = []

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
            if self.gh_error is not None:
                return subprocess.CompletedProcess(args, 1, "", self.gh_error)
            response = self.gh_routes[args[4]] if self.gh_routes else self.gh_response
            return subprocess.CompletedProcess(args, 0, json.dumps(response), "")
        self.assertEqual(args[:3], ["gh", "run", "rerun"])
        self.reruns.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    def stamp(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads((self.root / "ci" / "polled.json").read_text()))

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
        runner_lost = ("The self-hosted runner lost communication with the server. Verify the machine is running and has "
                       + "a healthy network connection. Anything in your workflow that terminates the runner process, "
                       + "starves it for CPU/Memory, or blocks its network access can cause this error.")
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
                    {"annotation_level": "failure", "message": runner_lost}]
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
                self.assertIn(cast(str, row["reason"]), runner_lost)

        checked = self.gh_calls
        ci.check_runner_losses()
        self.assertEqual(self.gh_calls - checked, 1)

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


if __name__ == "__main__":
    _ = unittest.main()
