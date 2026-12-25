"""Test the shared GitHub answer with private GitHub replies."""
from __future__ import annotations

from concurrent.futures import Future
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import tempfile
import time
from typing import override
import unittest
from unittest.mock import patch

from scripts.build_queue import ci_runs, queue_view
from scripts.build_queue.admission_records import GitHubRun
from scripts.buildlog import ci
from scripts.lib import background_read

ROW_START = 1_700_000_100.0
RUN = GitHubRun("hanallc/hana", 4242, 2)
LINUX = ci_runs.RunnerJob(RUN, "hana-linux-2", "natedev", ROW_START - 10)
MAC = ci_runs.RunnerJob(RUN, "hana-macos", "mac", ROW_START - 10)


def job(runner: str | None, label: str, *, status: str = "in_progress", started: str | None = "2023-11-14T22:14:50Z",
        group: str = "Default") -> ci.GhJob:
    return {"id": 1, "name": "test", "status": status, "conclusion": None, "created_at": None, "started_at": started,
            "completed_at": None, "runner_name": runner, "runner_group_name": group, "labels": [label]}


class CiRunsTests(unittest.TestCase):
    path: Path = Path()

    @override
    def setUp(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "ci-runner-jobs.json"
        _ = self.enterContext(patch.object(queue_view, "mac_reading_path", return_value=Path(folder) / "mac-builds.json"))

    def test_a_row_belongs_to_the_one_job_that_ran_before_and_after_its_start(self) -> None:
        later = ci_runs.RunnerJob(RUN, "hana-linux-2", "natedev", ROW_START + 1)
        other = ci_runs.RunnerJob(RUN, "hana-linux-1", "natedev", ROW_START - 10)
        cases: tuple[tuple[str, float, tuple[ci_runs.RunnerJob, ...], str, str, ci_runs.RunnerJob | None], ...] = (
            ("the runner of the row", ROW_START, (LINUX, other, MAC), "natedev", "hana-linux-2", LINUX),
            ("the Mac row has no runner name", ROW_START, (LINUX, MAC), "mac", "", MAC),
            ("the answer is older than the row", ROW_START - 1, (LINUX,), "natedev", "hana-linux-2", None),
            ("the job started after the row", ROW_START + 5, (later,), "natedev", "hana-linux-2", None),
            ("another runner", ROW_START, (other,), "natedev", "hana-linux-2", None),
            ("another machine", ROW_START, (LINUX,), "mac", "", None),
            ("two Mac jobs", ROW_START, (MAC, MAC), "mac", "", None))
        for name, read_at, jobs, machine, runner, expected in cases:
            with self.subTest(name):
                self.assertEqual(ci_runs.RunnerJobs(read_at, jobs).owner(machine, runner, ROW_START), expected)

    def test_one_saved_answer_holds_the_running_jobs_on_our_runners(self) -> None:
        requests: list[str] = []

        def github(path: str, _fields: dict[str, str]) -> object:
            # The run is in both lists, as when its status changes between the two requests.
            requests.append(path)
            if path.endswith("/jobs"):
                return {"total_count": 6, "jobs": [
                    job("hana-linux-2", "hana-linux"), job("hana-macos", "hana-macos"),
                    job("hana-linux-1", "hana-linux", status="completed"), job(None, "hana-linux", started=None),
                    job("GitHub Actions 4", "macos-latest", group=ci_runs.HOSTED_RUNNERS)]}
            return {"total_count": 1, "workflow_runs": [{"id": RUN.run_id, "run_attempt": RUN.attempt}]}

        self.assertEqual(ci_runs.saved_answer(), ci_runs.RunnerJobs())
        with (patch.object(ci, "check_sign_in"), patch.object(ci, "gh_get", new=github),
              patch.object(time, "time", return_value=ROW_START)):
            ci_runs.refresh()
        self.assertEqual(requests, ["repos/hanallc/hana/actions/runs", "repos/hanallc/hana/actions/runs",
                                    "repos/hanallc/hana/actions/runs/4242/attempts/2/jobs"])
        self.assertEqual(ci_runs.saved_answer(), ci_runs.RunnerJobs(ROW_START, (LINUX, MAC)))
        with (patch.object(ci, "check_sign_in", side_effect=ci.GhError("cold")),
              patch.object(ci, "gh_get", side_effect=AssertionError("asked GitHub with no sign-in")),
              self.assertRaisesRegex(ci.GhError, "cold")):
            ci_runs.refresh()
        with (patch.object(ci, "check_sign_in"), patch.object(ci, "gh_get", side_effect=ci.GhError("no answer")),
              self.assertRaises(ci.GhError)):
            ci_runs.refresh()
        self.assertEqual(ci_runs.saved_answer().jobs, (LINUX, MAC))
        _ = self.path.write_text("damaged")
        with redirect_stderr(StringIO()):
            self.assertEqual(ci_runs.saved_answer(), ci_runs.RunnerJobs())

    def test_a_queued_run_gives_its_running_job(self) -> None:
        def github(path: str, fields: dict[str, str]) -> object:
            if path.endswith("/jobs"):
                return {"total_count": 2, "jobs": [job("hana-linux-2", "hana-linux"),
                                                   job(None, "hana-macos", status="queued", started=None)]}
            runs = [{"id": RUN.run_id, "run_attempt": RUN.attempt}] if fields["status"] == "queued" else []
            return {"total_count": len(runs), "workflow_runs": runs}

        with patch.object(ci, "gh_get", new=github):
            self.assertEqual(ci_runs.read_github().jobs, (LINUX,))

    def test_github_is_not_asked_again_before_the_wait_ends(self) -> None:
        reads: list[Future[None]] = []

        def start(_read: object, _name: str) -> Future[None]:
            reads.append(Future())
            return reads[-1]

        refresh = ci_runs.RunnerJobsRefresh()
        with (patch.object(background_read, "start", new=start),
              patch.object(queue_view, "mac_activity_refresh_seconds", return_value=30), redirect_stderr(StringIO())):
            refresh.update(100)
            refresh.update(200)
            self.assertEqual(len(reads), 1)
            reads[0].set_exception(ci.GhError("no answer"))
            refresh.update(129)
            self.assertEqual(len(reads), 1)
            refresh.update(130)
            self.assertEqual(len(reads), 2)

    def test_the_feed_reports_a_cause_again_only_after_a_change(self) -> None:
        reads: list[Future[None]] = []

        def start(_read: object, _name: str) -> Future[None]:
            reads.append(Future())
            return reads[-1]

        answers: tuple[tuple[ci.GhError | None, bool], ...] = (
            (ci.GhError("not installed"), True), (ci.GhError("not installed"), False), (ci.GhError("cold"), True),
            (ci.GhError("run 1: refused", "HTTP 403"), True), (ci.GhError("run 2: refused", "HTTP 403"), False),
            (None, False), (ci.GhError("run 3: refused", "HTTP 403"), True))
        refresh = ci_runs.RunnerJobsRefresh()
        with (patch.object(background_read, "start", new=start),
              patch.object(queue_view, "mac_activity_refresh_seconds", return_value=30)):
            refresh.update(0)
            for number, (error, reported) in enumerate(answers, 1):
                if error is None:
                    reads[-1].set_result(None)
                else:
                    reads[-1].set_exception(error)
                with self.subTest(number=number), redirect_stderr(StringIO()) as output:
                    refresh.update(number * 30)
                    self.assertEqual(output.getvalue(),
                                     f"Builds: cannot read the GitHub jobs: {error}\n" if reported else "")


if __name__ == "__main__":
    _ = unittest.main()
