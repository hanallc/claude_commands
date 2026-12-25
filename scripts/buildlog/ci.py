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
import re
import subprocess
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast

from scripts.alerts import github_sign_in
from scripts.buildlog import store
from scripts.lib import installed_tools
from scripts.lib.atomic_file import write_locked_atomic

REPOS = ("hanallc/hana",)
PER_PAGE = 100
REQUEST_CAP = 1000
STOP_AGE_S = 3 * 24 * 3600
GH_TIMEOUT_S = 60
STATE_NAME = "ci_state.json"
_RERUN_SECONDS = 5 * 60
_RERUN_PASS_SECONDS = 20
_RECENT_RUN_SECONDS = 30 * 60
_RUNNER_LOST = "The self-hosted runner lost communication with the server."
# GitHub gives a run the status "queued" while one of its jobs waits for a runner, also when other jobs run.
# Our workflow has no approval and no job group, so a run with another status has no running job.
_RUNNING_RUN_STATUSES = ("in_progress", "queued")
_SAFE_CONCLUSIONS = {"success", "skipped", "neutral"}
_SIGN_IN_REFUSAL = re.compile(r"\b(?:HTTP 401|Bad credentials)\b", re.IGNORECASE)
_HTTP_STATUS = re.compile(r"HTTP \d{3}")
# The parts of a connection fault that change with each request: the URL, and the two addresses with their ports.
_REQUEST_PARTS = re.compile(r"https?://\S+|\S+->\S+")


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
    runner_group_name: NotRequired[str | None]
    labels: list[str]
    steps: NotRequired[list[GhStep]]


class GhJobs(TypedDict):
    total_count: int
    jobs: list[GhJob]


class RepoState(TypedDict):
    backfill_complete: bool


class _RerunJob(TypedDict):
    job_id: int
    name: str


class _RerunEvidence(TypedDict):
    attempt: int
    jobs: list[_RerunJob]
    at: float


_AttemptVerdict = Literal["rejected", "requested"]
_AttemptEvidence = Literal["disqualified", "incomplete", "confirmed"]


class _RepoRecovery(TypedDict):
    # Each value is the last attempt with a saved request or a logged loss.
    requested: dict[str, int]
    verdicts: NotRequired[dict[str, dict[str, _AttemptVerdict]]]
    unwritten: NotRequired[dict[str, _RerunEvidence]]
    queue: NotRequired[list[list[int]]]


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
    """A failed call of gh or github-warm-status. Two errors with the same cause can have different texts."""

    def __init__(self, text: str, cause: str = "") -> None:
        super().__init__(text)
        self.cause: str = cause or text


class GitHubSignInRefused(GhError):
    pass


def _run_tool(args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run gh or github-warm-status, also when PATH leaves out the profile folders."""
    # A name that is in no place gives the normal FileNotFoundError, which names the tool.
    executable = str(installed_tools.installed_tool(args[0]) or args[0])
    return subprocess.run(args, executable=executable, timeout=timeout, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, env={**os.environ, "GH_PROMPT_DISABLED": "1"})


def check_sign_in(timeout: float = 30) -> None:
    """Raise GhError with the cause when the GitHub sign-in is not ready."""
    try:
        result = _run_tool(["github-warm-status"], timeout)
    except FileNotFoundError as error:
        raise GhError("github-warm-status is not installed") from error
    except (OSError, subprocess.SubprocessError) as error:
        raise GhError(f"github-warm-status: {error}") from error
    if result.returncode != 0:
        raise GhError("the GitHub sign-in is cold; run github-warmup")


def warm() -> bool:
    return _credentials_warm(30)


def _credentials_warm(timeout: float) -> bool:
    try:
        check_sign_in(timeout)
    except GhError:
        return False
    return True


def gh_get(path: str, fields: dict[str, str]) -> object:
    return _gh_get(path, fields, GH_TIMEOUT_S)


def _gh_get(path: str, fields: dict[str, str], timeout: float) -> object:
    args = ["gh", "api", "-X", "GET", path]
    for name, value in fields.items():
        args += ["-f", f"{name}={value}"]
    try:
        result = _run_tool(args, timeout)
    except (OSError, subprocess.SubprocessError) as error:
        raise GhError(f"gh api {path}: {error}", f"gh: {type(error).__name__}") from error
    if result.returncode != 0:
        if ("agent refused operation" not in result.stderr.casefold()
                and _SIGN_IN_REFUSAL.search(result.stderr)):
            if "GH_TOKEN" not in os.environ:
                github_sign_in.refused(store.root())
            raise GitHubSignInRefused(f"gh api {path}: GitHub refused sign-in (HTTP 401)", "HTTP 401")
        reason = (result.stderr.strip().splitlines() or ["no output"])[-1]
        # The text of a refusal can hold a request ID and a time, which are new in each answer.
        status = _HTTP_STATUS.search(reason)
        raise GhError(f"gh api {path}: {reason}", status.group() if status else _REQUEST_PARTS.sub("", reason))
    if "GH_TOKEN" not in os.environ:
        github_sign_in.accepted(store.root())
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


def _attempt_jobs(repo: str, run_id: int, attempt: int,
                  get: Callable[[str, dict[str, str]], object]) -> tuple[list[GhJob], int]:
    jobs: list[GhJob] = []
    total = 0
    page = 1
    while True:
        data = cast(GhJobs, get(f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs",
                                {"per_page": str(PER_PAGE), "page": str(page)}))
        jobs += data["jobs"]
        total = max(total, data.get("total_count", 0))
        if len(data["jobs"]) < PER_PAGE or len(jobs) >= data["total_count"]:
            return jobs, total
        page += 1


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
        def counted_get(path: str, fields: dict[str, str]) -> object:
            self.requests += 1
            return gh_get(path, fields)

        jobs, _ = _attempt_jobs(self.repo, run_id, attempt, counted_get)
        return jobs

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


class _BudgetExhausted(Exception):
    pass


@dataclass(frozen=True)
class _RerunBudget:
    deadline: float

    def timeout(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise _BudgetExhausted
        return min(GH_TIMEOUT_S, remaining)

    def get(self, path: str, fields: dict[str, str]) -> object:
        return _gh_get(path, fields, self.timeout())

    def warm(self) -> bool:
        return _credentials_warm(self.timeout())


def _annotation_evidence(repo: str, job: GhJob, budget: _RerunBudget) -> _AttemptEvidence:
    path = f"repos/{repo}/check-runs/{job['id']}/annotations"
    found_loss = False
    page = 1
    while True:
        annotations = cast(list[_JobAnnotation], budget.get(path, {"per_page": str(PER_PAGE), "page": str(page)}))
        for annotation in annotations:
            if annotation["annotation_level"] != "failure":
                continue
            if not annotation["message"].startswith(_RUNNER_LOST):
                return "disqualified"
            found_loss = True
        if len(annotations) < PER_PAGE:
            return "confirmed" if found_loss else "incomplete"
        page += 1


def _attempt_evidence(repo: str, run_id: int, attempt: int, budget: _RerunBudget,
                      first_request: bool) -> tuple[_AttemptEvidence, list[GhJob]]:
    all_jobs, total = _attempt_jobs(repo, run_id, attempt, budget.get)
    jobs = [job for job in all_jobs if job["status"] == "completed"
            and job["conclusion"] is not None and job["conclusion"] not in _SAFE_CONCLUSIONS]
    if any(job["conclusion"] != "failure" or not job["runner_name"]
           or any(step["conclusion"] is not None and step["conclusion"] not in _SAFE_CONCLUSIONS
                  for step in job.get("steps", [])) for job in jobs):
        return "disqualified", jobs
    if (len({job["id"] for job in all_jobs}) != total or not jobs
            or any(job["status"] != "completed" or job["conclusion"] is None for job in all_jobs)):
        return "incomplete", jobs
    cutoff = time.time() - _RERUN_SECONDS
    if first_request and all(job["completed_at"] is not None and epoch(job["completed_at"]) < cutoff for job in jobs):
        return "disqualified", jobs

    evidence: _AttemptEvidence = "confirmed"
    for job in jobs:
        result = _annotation_evidence(repo, job, budget)
        if result == "disqualified":
            return result, jobs
        if result == "incomplete":
            evidence = result
    return evidence, jobs


def _request_rerun(repo: str, run_id: int, timeout: float) -> subprocess.CompletedProcess[str]:
    return _run_tool(["gh", "run", "rerun", str(run_id), "--failed", "--repo", repo], timeout)


def attempt_run(repo: str, run_id: int, attempt: int) -> GhRun:
    """Read one attempt of a run. A later attempt does not change this answer."""
    return cast(GhRun, gh_get(f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}", {}))


def running_runs(repo: str) -> list[GhRun]:
    """The runs that can have a running job, each one time."""
    runs: dict[int, GhRun] = {}
    for status in _RUNNING_RUN_STATUSES:
        data = cast(GhRuns, gh_get(f"repos/{repo}/actions/runs", {"status": status, "per_page": str(PER_PAGE)}))
        # A run that changes its status between the two requests can be in both answers.
        runs.update((run["id"], run) for run in data["workflow_runs"])
    return list(runs.values())


def running_jobs(repo: str, run_id: int, attempt: int) -> list[GhJob]:
    jobs, _ = _attempt_jobs(repo, run_id, attempt, gh_get)
    return [job for job in jobs if job["status"] == "in_progress"]


def cancel_run(repo: str, run_id: int) -> None:
    """Ask GitHub to cancel the whole run. The run ends later; attempt_run shows its end."""
    try:
        result = _run_tool(["gh", "run", "cancel", str(run_id), "--repo", repo], GH_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as error:
        raise GhError(f"gh run cancel {run_id}: {error}") from error
    if result.returncode != 0:
        raise GhError(f"gh run cancel {run_id}: {(result.stderr.strip().splitlines() or ['no output'])[-1]}")


def _rerun_evidence(attempt: int, jobs: list[GhJob]) -> _RerunEvidence:
    return {"attempt": attempt, "at": time.time(),
            "jobs": [{"job_id": job["id"], "name": job["name"]} for job in jobs]}


def _rerun_log(evidence: _RerunEvidence) -> Path:
    return store.root() / store.CI_DIR / f"{store.month(evidence['at'])}.jsonl"


def _log_rerun(repo: str, run_id: int, evidence: _RerunEvidence, outcome: str) -> None:
    store.append_line(_rerun_log(evidence), {
        "kind": "ci_rerun", "v": 1, "at": store.utc_iso(evidence["at"]), "repo": repo,
        "run_id": run_id, "attempt": evidence["attempt"], "jobs": evidence["jobs"],
        "reason": _RUNNER_LOST, "outcome": outcome,
    })


def _remove_queued_attempt(recovery: _RepoRecovery, run_id: int, attempt: int) -> None:
    queue = recovery.get("queue", [])
    pair = [run_id, attempt]
    if pair in queue:
        queue.remove(pair)


def _restore_rerun_logs(state: dict[str, _RepoRecovery], path: Path) -> None:
    for repo, recovery in state.items():
        unwritten = recovery.get("unwritten", {})
        if not unwritten:
            continue
        for key, evidence in unwritten.items():
            run_id = int(key)
            log = _rerun_log(evidence)
            # A stop after the append can leave the request marked as unwritten.
            if any(row.get("kind") == "ci_rerun" and row.get("repo") == repo and row.get("run_id") == run_id
                   and row.get("attempt") == evidence["attempt"] for row in store.streamed_rows(log)):
                with log.open("rb") as stream:
                    os.fsync(stream.fileno())
            else:
                _log_rerun(repo, run_id, evidence, "unconfirmed")
            _remove_queued_attempt(recovery, run_id, evidence["attempt"])
        unwritten.clear()
        write_locked_atomic(path, json.dumps(state))


def _submit_rerun(repo: str, run_id: int, evidence: _RerunEvidence, budget: _RerunBudget,
                  state: dict[str, _RepoRecovery], path: Path) -> None:
    key = str(run_id)
    recovery = state[repo]
    requested = recovery["requested"]
    unwritten = recovery.setdefault("unwritten", {})
    requested[key] = evidence["attempt"]
    unwritten[key] = evidence
    write_locked_atomic(path, json.dumps(state))
    try:
        timeout = budget.timeout()
    except _BudgetExhausted:
        del requested[key]
        del unwritten[key]
        write_locked_atomic(path, json.dumps(state))
        raise
    outcome = "unconfirmed"
    try:
        result = _request_rerun(repo, run_id, timeout)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"buildlog ci rerun: {repo}/{run_id}: {error}")
    else:
        if result.returncode == 0:
            outcome = "requested"
        elif "gh auth login" in result.stderr:
            del requested[key]
            del unwritten[key]
            write_locked_atomic(path, json.dumps(state))
            return
        else:
            print(f"buildlog ci rerun: {repo}/{run_id}: {result.stderr.strip()}")
    _log_rerun(repo, run_id, evidence, outcome)
    del unwritten[key]
    _remove_queued_attempt(recovery, run_id, evidence["attempt"])
    if outcome == "requested":
        recovery.setdefault("verdicts", {}).setdefault(key, {})[str(evidence["attempt"])] = "requested"
    write_locked_atomic(path, json.dumps(state))


def _jobs_in_rerun_window(jobs: list[GhJob]) -> bool:
    cutoff = time.time() - _RERUN_SECONDS
    return all(job["completed_at"] is not None and epoch(job["completed_at"]) >= cutoff for job in jobs)


def _recover_run(repo: str, run: GhRun, budget: _RerunBudget, state: dict[str, _RepoRecovery], path: Path) -> None:
    run_id = run["id"]
    key, attempt = str(run_id), run["run_attempt"]
    recovery = state[repo]
    requested = recovery["requested"]
    verdicts = recovery.setdefault("verdicts", {})
    first_request = key not in requested
    evidence, jobs = _attempt_evidence(repo, run_id, attempt, budget, first_request)
    if evidence == "incomplete":
        return
    if evidence == "disqualified":
        verdicts.setdefault(key, {})[str(attempt)] = "rejected"
    elif not first_request:
        # Check a later attempt only to log its loss.
        _log_rerun(repo, run_id, _rerun_evidence(attempt, jobs), "already_requested")
        requested[key] = max(requested[key], attempt)
    else:
        if not _jobs_in_rerun_window(jobs) or not budget.warm():
            return
        current = cast(GhRun, budget.get(f"repos/{repo}/actions/runs/{run_id}", {}))
        if current["run_attempt"] == attempt and current["status"] == "completed" and _jobs_in_rerun_window(jobs):
            _submit_rerun(repo, run_id, _rerun_evidence(attempt, jobs), budget, state, path)
        return
    _remove_queued_attempt(recovery, run_id, attempt)
    write_locked_atomic(path, json.dumps(state))


def _check_recovery_repo(repo: str, budget: _RerunBudget, state: dict[str, _RepoRecovery], path: Path) -> None:
    try:
        runs = cast(GhRuns, budget.get(f"repos/{repo}/actions/runs",
                                      {"per_page": str(PER_PAGE)}))["workflow_runs"]
    except GhError as error:
        if isinstance(error, GitHubSignInRefused) or budget.warm():
            print(f"buildlog ci rerun: {repo}: {error}")
        return
    recovery = state.setdefault(repo, {"requested": {}})
    verdicts = recovery.setdefault("verdicts", {})
    requested = recovery["requested"]
    listed = {str(run["id"]) for run in runs}
    expired = verdicts.keys() - listed
    for key in expired:
        del verdicts[key]
    cutoff = time.time() - _RECENT_RUN_SECONDS
    eligible: dict[tuple[int, int], GhRun] = {}
    for run in runs:
        run_id, attempt = run["id"], run["run_attempt"]
        key = str(run_id)
        if (run["status"] == "completed" and run["conclusion"] == "failure" and epoch(run["updated_at"]) >= cutoff
                and requested.get(key, 0) < attempt and str(attempt) not in verdicts.get(key, {})):
            _ = eligible.setdefault((run_id, attempt), run)

    queue = recovery.get("queue", [])
    saved = ((run_id, attempt) for run_id, attempt in queue if (run_id, attempt) in eligible)
    ordered = list(dict.fromkeys([*saved, *eligible]))
    if ordered:
        _ = budget.timeout()
        recovery["queue"] = [list(pair) for pair in [*ordered[1:], ordered[0]]]
        write_locked_atomic(path, json.dumps(state))
    elif queue or expired:
        recovery["queue"] = []
        write_locked_atomic(path, json.dumps(state))

    for pair in ordered:
        try:
            _ = budget.timeout()
            _recover_run(repo, eligible[pair], budget, state, path)
        except _BudgetExhausted:
            return
        except GhError as error:
            if isinstance(error, GitHubSignInRefused) or budget.warm():
                print(f"buildlog ci rerun: {repo}: {error}")


def check_runner_losses() -> None:
    """List the newest runs and check recent failures within one time budget."""
    budget = _RerunBudget(time.monotonic() + _RERUN_PASS_SECONDS)
    path = _recovery_path()
    try:
        with _locked_recovery(path) as state:
            _restore_rerun_logs(state, path)
            if budget.warm():
                for repo in REPOS:
                    _check_recovery_repo(repo, budget, state, path)
    except _BudgetExhausted:
        return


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
