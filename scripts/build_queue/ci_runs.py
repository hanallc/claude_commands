"""Find the GitHub run of a CI row that records no run.

The runners on natedev use a pinned copy that sends no run number, and the Mac reader cannot read the environment of
the user hana-ci. The feed reads the running jobs at GitHub while such a row is on the page and saves one answer.
Every page view and the page server use that saved answer.
"""
from __future__ import annotations

from concurrent.futures import Future
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sys
import time
from typing import TypedDict, cast, final

from scripts.build_queue import queue_view
from scripts.build_queue.admission_records import GitHubRun
from scripts.buildlog import ci
from scripts.lib import background_read, machines
from scripts.lib.atomic_file import write_text_atomic

HOSTED_RUNNERS = "GitHub Actions"


@dataclass(frozen=True)
class RunnerJob:
    """A running GitHub job on one of our runners."""
    run: GitHubRun
    runner: str
    machine: str
    started_at: float


@dataclass(frozen=True)
class RunnerJobs:
    """The running jobs that GitHub reported at read_at."""
    read_at: float = 0.0
    jobs: tuple[RunnerJob, ...] = ()

    def owner(self, machine: str, runner: str, started_at: float) -> RunnerJob | None:
        """The one job that ran before and after the row started. An empty runner name matches each runner of the machine."""
        if self.read_at < started_at:
            return None
        jobs = [job for job in self.jobs if job.machine == machine and runner in ("", job.runner)
                and job.started_at <= started_at]
        return jobs[0] if len(jobs) == 1 else None


class _JobRecord(TypedDict):
    run: dict[str, str | int]
    runner: str
    machine: str
    started_at: float


class _JobsRecord(TypedDict):
    read_at: float
    jobs: list[_JobRecord]


def job_machine(job: ci.GhJob) -> str:
    """The configured alias of the machine whose runner has the job."""
    platform = "darwin" if any("macos" in label.casefold() for label in job["labels"]) else "linux"
    return next(workstation.alias for workstation in machines.workstations() if workstation.platform == platform)


def answer_path() -> Path:
    return queue_view.mac_reading_path().with_name("ci-runner-jobs.json")


def saved_answer() -> RunnerJobs:
    """Read the shared answer without a network call."""
    try:
        data = cast(_JobsRecord, json.loads(answer_path().read_text(encoding="utf-8")))
        return RunnerJobs(float(data["read_at"]), tuple(
            RunnerJob(GitHubRun(str(job["run"]["repository"]), int(job["run"]["run_id"]), int(job["run"]["attempt"])),
                      job["runner"], job["machine"], float(job["started_at"])) for job in data["jobs"]))
    except FileNotFoundError:
        return RunnerJobs()
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(f"Builds: cannot read the GitHub jobs: {error}", file=sys.stderr)
        return RunnerJobs()


def read_github() -> RunnerJobs:
    """Ask GitHub for the running jobs on our runners: two requests for the runs, then one for the jobs of each run."""
    # A job that GitHub reports after this time still ran at this time.
    read_at = time.time()
    jobs: list[RunnerJob] = []
    for repository in ci.REPOS:
        for run in ci.running_runs(repository):
            identity = GitHubRun(repository, run["id"], run["run_attempt"])
            jobs.extend(
                RunnerJob(identity, job["runner_name"], job_machine(job), ci.epoch(job["started_at"]))
                for job in ci.running_jobs(repository, identity.run_id, identity.attempt)
                if job["runner_name"] and job["started_at"] and job.get("runner_group_name") != HOSTED_RUNNERS)
    return RunnerJobs(read_at, tuple(jobs))


def refresh() -> None:
    """Save a new answer. Without an answer from GitHub, the last one stays."""
    ci.check_sign_in()
    write_text_atomic(answer_path(), json.dumps(asdict(read_github())), new_file_mode=0o600)


@final
class RunnerJobsRefresh:
    """Ask GitHub beside the feed loop. The feed calls update only for a CI row whose run is not known."""

    def __init__(self) -> None:
        self._pending: Future[None] | None = None
        self._next_at: float = 0.0
        self._reported_cause: str = ""

    def update(self, now: float) -> None:
        if self._pending is not None:
            if not self._pending.done():
                return
            try:
                self._pending.result()
                self._reported_cause = ""
            except (ci.GhError, OSError, ValueError, KeyError, TypeError) as error:
                cause = error.cause if isinstance(error, ci.GhError) else repr(error)
                if cause != self._reported_cause:
                    print(f"Builds: cannot read the GitHub jobs: {error}", file=sys.stderr)
                self._reported_cause = cause
            self._pending = None
        if now >= self._next_at:
            self._next_at = now + queue_view.mac_activity_refresh_seconds()
            self._pending = background_read.start(refresh, "github-jobs-refresh")
