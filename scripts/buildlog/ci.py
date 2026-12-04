"""GitHub Actions timings for the build log: one line per completed run attempt.

For each repo in REPOS, every completed run attempt not yet in <root>/ci/ is
written to ci/<YYYY-MM of its creation>.jsonl with its jobs and their steps,
so queue time, job time and step time sit beside the local builds. Only
natedev polls; sync carries ci/ to the Mac.

The GitHub token sits behind gpg-agent, which is cold after a reboot and a
week after each unlock. github-warm-status answers without prompting; when it
says cold this skips quietly and exits 0, and the next poll catches up. Never
`gh auth login`: a cold agent is not a lost login.

Paging: the first full pass reads every page (515 runs on 2026-10-02). Once a
pass has completed, a poll stops at the first page that is entirely known and
older than STOP_AGE_S. At most REQUEST_CAP requests for jobs and attempts per
poll; what is left over waits for the next one.

The minute sampler lists recent runs and can request one rerun for a run with
confirmed runner loss.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from scripts.buildlog import store
from scripts.lib.atomic_file import write_locked_atomic

REPOS = ("hanallc/hana",)
PER_PAGE = 100
REQUEST_CAP = 1000
STOP_AGE_S = 3 * 24 * 3600
GH_TIMEOUT_S = 60
STATE_NAME = "ci_state.json"
_RERUN_SECONDS = 5 * 60
_RECENT_RUN_SECONDS = 30 * 60
_RECENT_RUN_LIMIT = 20
_RUNNER_LOST = "The self-hosted runner lost communication with the server."
_SAFE_CONCLUSIONS = {"success", "skipped", "neutral"}


class GhRun(TypedDict):
    id: int
    run_attempt: int
    name: str | None
    event: str
    head_branch: str | None
    head_sha: str
    status: str
    conclusion: str | None
    created_at: str
    run_started_at: str | None
    updated_at: str
    html_url: str


class GhRuns(TypedDict):
    total_count: int
    workflow_runs: list[GhRun]


class GhStep(TypedDict):
    number: int
    name: str
    status: str
    conclusion: str | None
    started_at: str | None
    completed_at: str | None


class GhJob(TypedDict):
    id: int
    name: str
    status: str
    conclusion: str | None
    created_at: str | None
    started_at: str | None
    completed_at: str | None
    runner_name: str | None
    labels: list[str]
    steps: NotRequired[list[GhStep]]


class GhJobs(TypedDict):
    total_count: int
    jobs: list[GhJob]


class RepoState(TypedDict):
    backfill_complete: bool


class _RepoRecovery(TypedDict):
    # Each value is the last attempt with a saved request or a logged loss.
    requested: dict[str, int]


class _JobAnnotation(TypedDict):
    annotation_level: str
    message: str


@dataclass(frozen=True)
class CompletedPoll:
    polled_at: str


@dataclass(frozen=True)
class CappedPoll:
    polled_at: str


@dataclass(frozen=True)
class NeverPolled:
    pass


PollState = CompletedPoll | CappedPoll | NeverPolled


class GhError(Exception):
    pass


def warm() -> bool:
    try:
        result = subprocess.run(["github-warm-status"], capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def gh_get(path: str, fields: dict[str, str]) -> object:
    args = ["gh", "api", "-X", "GET", path]
    for name, value in fields.items():
        args += ["-f", f"{name}={value}"]
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=GH_TIMEOUT_S, stdin=subprocess.DEVNULL,
                                env={**os.environ, "GH_PROMPT_DISABLED": "1"})
    except (OSError, subprocess.SubprocessError) as error:
        raise GhError(f"gh api {path}: {error}") from error
    if result.returncode != 0:
        raise GhError(f"gh api {path}: {(result.stderr.strip().splitlines() or ['no output'])[-1]}")
    return cast(object, json.loads(result.stdout))


def known_attempts() -> set[tuple[int, int]]:
    known: set[tuple[int, int]] = set()
    for path in (store.root() / store.CI_DIR).glob("*.jsonl"):
        with path.open("rb") as handle:
            for raw in handle:
                try:
                    line = cast(dict[str, object], json.loads(raw))
                except ValueError:
                    continue
                run_id, attempt = line.get("run_id"), line.get("attempt")
                if line.get("kind") == "ci_run" and isinstance(run_id, int) and isinstance(attempt, int):
                    known.add((run_id, attempt))
    return known


def state_path() -> Path:
    return store.root() / STATE_NAME


def read_state() -> dict[str, RepoState]:
    try:
        return cast(dict[str, RepoState], json.loads(state_path().read_text()))
    except (OSError, ValueError):
        return {}


def write_state(state: dict[str, RepoState]) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".tmp")
    _ = partial.write_text(json.dumps(state, indent=2) + "\n")
    _ = partial.replace(path)


def polled_path() -> Path:
    return store.root() / store.CI_DIR / store.CI_POLLED_NAME


def _read_polled() -> dict[str, object]:
    try:
        data = cast(object, json.loads(polled_path().read_text()))
    except (OSError, ValueError):
        return {}
    return cast(dict[str, object], data) if isinstance(data, dict) else {}


def read_poll_state(repo: str) -> PollState:
    record = _read_polled().get(repo)
    if not isinstance(record, dict):
        return NeverPolled()
    fields = cast(dict[str, object], record)
    polled_at = fields.get("polled_at")
    complete = fields.get("complete")
    if not isinstance(polled_at, str) or not isinstance(complete, bool):
        return NeverPolled()
    try:
        at = datetime.fromisoformat(polled_at.replace("Z", "+00:00"))
    except ValueError:
        return NeverPolled()
    if at.tzinfo is None:
        return NeverPolled()
    return CompletedPoll(polled_at) if complete else CappedPoll(polled_at)


def write_polled(repo: str, complete: bool) -> None:
    records = _read_polled()
    records[repo] = {"polled_at": store.utc_iso(time.time()), "complete": complete}
    path = polled_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".tmp")
    _ = partial.write_text(json.dumps(records) + "\n")
    _ = partial.replace(path)


def epoch(stamp: str) -> float:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


class Poll:
    """One poll of one repo, counting its requests against REQUEST_CAP."""

    def __init__(self, repo: str, known: set[tuple[int, int]]) -> None:
        self.repo: str = repo
        self.known: set[tuple[int, int]] = known
        self.requests: int = 0
        self.written: int = 0
        self.jobs: int = 0

    def capped(self) -> bool:
        return self.requests >= REQUEST_CAP

    def jobs_of(self, run_id: int, attempt: int) -> list[GhJob]:
        jobs: list[GhJob] = []
        page = 1
        while True:
            self.requests += 1
            data = cast(
                GhJobs,
                gh_get(
                    f"repos/{self.repo}/actions/runs/{run_id}/attempts/{attempt}/jobs",
                    {"per_page": str(PER_PAGE), "page": str(page)},
                ),
            )
            jobs += data["jobs"]
            if len(data["jobs"]) < PER_PAGE or len(jobs) >= data["total_count"]:
                return jobs
            page += 1

    def write(self, run: GhRun, attempt: int) -> None:
        if attempt != run["run_attempt"]:
            # The listing describes the latest attempt; an earlier one has its own times.
            self.requests += 1
            run = cast(GhRun, gh_get(f"repos/{self.repo}/actions/runs/{run['id']}/attempts/{attempt}", {}))
        jobs = self.jobs_of(run["id"], attempt)
        record: dict[str, object] = {
            "kind": "ci_run",
            "v": 1,
            "repo": self.repo,
            "run_id": run["id"],
            "attempt": attempt,
            "workflow": run["name"],
            "event": run["event"],
            "branch": run["head_branch"],
            "sha": run["head_sha"],
            "status": run["status"],
            "conclusion": run["conclusion"],
            "created_at": run["created_at"],
            "started_at": run["run_started_at"],
            "updated_at": run["updated_at"],
            "url": run["html_url"],
            "jobs": [
                {
                    "job_id": job["id"],
                    "name": job["name"],
                    "status": job["status"],
                    "conclusion": job["conclusion"],
                    "created_at": job["created_at"],
                    "started_at": job["started_at"],
                    "completed_at": job["completed_at"],
                    "runner": job["runner_name"],
                    "labels": job["labels"],
                    "steps": [
                        {
                            "number": step["number"],
                            "name": step["name"],
                            "status": step["status"],
                            "conclusion": step["conclusion"],
                            "started_at": step["started_at"],
                            "completed_at": step["completed_at"],
                        }
                        for step in job.get("steps", [])
                    ],
                }
                for job in jobs
            ],
        }
        created = epoch(run["created_at"])
        store.append_line(store.root() / store.CI_DIR / f"{store.month(created)}.jsonl", record)
        self.known.add((run["id"], attempt))
        self.written += 1
        self.jobs += len(jobs)

    def page(self, runs: list[GhRun]) -> bool:
        """Write the page's new attempts; True when every attempt on it was already known."""
        all_known = True
        for run in runs:
            for attempt in range(1, run["run_attempt"] + 1):
                if (run["id"], attempt) in self.known:
                    continue
                all_known = False
                if attempt == run["run_attempt"] and run["status"] != "completed":
                    continue
                if self.capped():
                    return False
                self.write(run, attempt)
        return all_known

    def run(self, backfilled: bool) -> bool:
        """Poll every page it needs; True when it reached the end uncapped."""
        page = 1
        while True:
            self.requests += 1
            data = cast(
                GhRuns,
                gh_get(f"repos/{self.repo}/actions/runs", {"per_page": str(PER_PAGE), "page": str(page)}),
            )
            runs = data["workflow_runs"]
            if not runs:
                return not self.capped()
            all_known = self.page(runs)
            if self.capped():
                return False
            oldest = min(epoch(run["created_at"]) for run in runs)
            if backfilled and all_known and oldest < time.time() - STOP_AGE_S:
                return True
            if len(runs) < PER_PAGE:
                return True
            page += 1


def _recovery_path() -> Path:
    return store.root() / "ci_recovery.json"


@contextmanager
def _locked_recovery(path: Path) -> Generator[dict[str, _RepoRecovery]]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            state = cast(dict[str, _RepoRecovery], json.loads(path.read_text()))
        except FileNotFoundError:
            state = {}
        yield state


def _runner_loss(repo: str, job: GhJob) -> bool:
    if not job["runner_name"] or any(step["conclusion"] is not None and step["conclusion"] not in _SAFE_CONCLUSIONS
                                     for step in job.get("steps", [])):
        return False
    annotations = cast(list[_JobAnnotation], gh_get(
        f"repos/{repo}/check-runs/{job['id']}/annotations", {"per_page": str(PER_PAGE)}))
    failures = [item["message"] for item in annotations if item["annotation_level"] == "failure"]
    # A full page cannot prove that the remaining annotations contain no other failure.
    return bool(failures) and len(annotations) < PER_PAGE and all(message.startswith(_RUNNER_LOST) for message in failures)


def _request_rerun(repo: str, run_id: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["gh", "run", "rerun", str(run_id), "--failed", "--repo", repo],
                          timeout=GH_TIMEOUT_S, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          env={**os.environ, "GH_PROMPT_DISABLED": "1"})


def _log_rerun(repo: str, run: GhRun, jobs: list[GhJob], outcome: str) -> None:
    at = time.time()
    store.append_line(store.root() / store.CI_DIR / f"{store.month(at)}.jsonl", {
        "kind": "ci_rerun", "v": 1, "at": store.utc_iso(at), "repo": repo, "run_id": run["id"],
        "attempt": run["run_attempt"], "jobs": [{"job_id": job["id"], "name": job["name"]} for job in jobs],
        "reason": _RUNNER_LOST, "outcome": outcome,
    })


def _recover_run(poll: Poll, run: GhRun, state: dict[str, _RepoRecovery], path: Path) -> None:
    run_id = run["id"]
    key, attempt = str(run_id), run["run_attempt"]
    requested = state.setdefault(poll.repo, {"requested": {}})["requested"]
    if requested.get(key, 0) >= attempt:
        return
    jobs = [job for job in poll.jobs_of(run_id, attempt) if job["conclusion"] not in _SAFE_CONCLUSIONS]
    if not jobs or any(job["status"] != "completed" or job["conclusion"] != "failure" for job in jobs):
        return
    if not all(_runner_loss(poll.repo, job) for job in jobs):
        return
    if key in requested:
        # Check a later attempt only to log its loss.
        _log_rerun(poll.repo, run, jobs, "already_requested")
        requested[key] = attempt
        write_locked_atomic(path, json.dumps(state))
        return
    if not warm():
        return
    cutoff = time.time() - _RERUN_SECONDS
    if any(job["completed_at"] is None or epoch(job["completed_at"]) < cutoff for job in jobs):
        return
    # Persist the one request before starting gh. A lost reply cannot permit another request.
    requested[key] = attempt
    write_locked_atomic(path, json.dumps(state))
    try:
        result = _request_rerun(poll.repo, run_id)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"buildlog ci rerun: {poll.repo}/{run_id}: {error}")
        outcome = "unconfirmed"
    else:
        if result.returncode != 0 and "gh auth login" in result.stderr and not warm():
            del requested[key]
            write_locked_atomic(path, json.dumps(state))
            return
        outcome = "requested" if result.returncode == 0 else "unconfirmed"
        if result.returncode != 0:
            print(f"buildlog ci rerun: {poll.repo}/{run_id}: {result.stderr.strip()}")
    _log_rerun(poll.repo, run, jobs, outcome)


def check_runner_losses() -> None:
    """List the newest runs and check recent failures."""
    if not warm():
        return
    path = _recovery_path()
    with _locked_recovery(path) as state:
        for repo in REPOS:
            try:
                runs = cast(GhRuns, gh_get(f"repos/{repo}/actions/runs",
                                          {"per_page": str(_RECENT_RUN_LIMIT)}))["workflow_runs"]
            except GhError as error:
                if warm():
                    print(f"buildlog ci rerun: {repo}: {error}")
                continue
            poll = Poll(repo, set())
            cutoff = time.time() - _RECENT_RUN_SECONDS
            for run in runs:
                if (run["status"] != "completed" or run["conclusion"] != "failure"
                        or epoch(run["updated_at"]) < cutoff):
                    continue
                try:
                    _recover_run(poll, run, state, path)
                except GhError as error:
                    if warm():
                        print(f"buildlog ci rerun: {repo}: {error}")


def ci() -> int:
    if not warm():
        print("buildlog ci: GitHub credentials are cold (github-warm-status); skipped until github-warmup")
        return 0
    known = known_attempts()
    state = read_state()
    status = 0
    for repo in REPOS:
        poll = Poll(repo, known)
        backfilled = state.get(repo, {"backfill_complete": False})["backfill_complete"]
        try:
            complete = poll.run(backfilled)
        except GhError as error:
            print(f"buildlog ci: {repo}: {error}")
            status = 1
            complete = False
        else:
            write_polled(repo, complete)
        if complete and not backfilled:
            state[repo] = {"backfill_complete": True}
            write_state(state)
        left = " (request cap reached; the rest next poll)" if poll.capped() else ""
        print(
            f"buildlog ci: {repo}: {poll.written} run attempts, {poll.jobs} jobs added"
            + f" in {poll.requests} requests{left}"
        )
    return status
