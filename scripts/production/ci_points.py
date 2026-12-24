#!/usr/bin/env python3
"""Count production CI points and verify their runs."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple, cast


from scripts.buildlog.repository import remote_identity
from scripts.copies import copies
from scripts.lib.process_failure import failure_detail
from scripts.production import promotion
from scripts.production.checkpoint_gate import CiRecord as CiRecord, InvalidCiRecord, NoCiRecord, Stop, read_ci_record
from scripts.production.production_doc import Production, Refusal, read_production
from scripts.production.production_names import CARGO_LINER_PRODUCTION
from scripts.lib.main_push_lock import merge_lock
from scripts.production.merge_checkpoint import git, live_file_refusal, merged_checkpoints


# These job names come from cargo-liner's CI workflow. The change filters
# control only the jobs in CARGO_LINER_CONDITIONAL_JOBS.
DETECT_CHANGES_JOB = "Detect Changes"
CARGO_LINER_REQUIRED_JOBS = frozenset({DETECT_CHANGES_JOB, "Format Check", "Taplo Check", "Clippy", "Mend Check"})
CARGO_LINER_CONDITIONAL_JOBS = frozenset({"Build Check", "Test Suite", "cargo-mend Build Check", "cargo-mend Test Suite",
                                         "Stable Without Bootstrap", "macOS cargo-tile", "Windows Build Check"})

REQUIRED_CI_JOB = "Test Suite"

# gh gives the year 0001 to a job that has not ended.
RUN_TIME = re.compile(r"[1-9][0-9]{3}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")

# GitHub sends the steps of each job. For a run with nine attempts, a page of 100 jobs gave HTTP 502.
JOB_ATTEMPTS_PAGE_SIZE = 30
# One row for each job of each attempt: name, conclusion, failed steps, attempt.
JOB_ATTEMPTS_FILTER = r"""
.jobs[] | [.name, .conclusion // "",
           ([.steps[]? | select(.conclusion == "failure" or .conclusion == "timed_out")
             | "step \(.name) \(.conclusion)"] | join(", ")),
           .run_attempt] | @tsv
"""
# A job with one of these ends did not fail. An open job has an empty conclusion.
UNFAILED_CONCLUSIONS = frozenset({"success", "skipped", "cancelled", ""})


class CiDue(NamedTuple):
    pass


class CiNotDue(NamedTuple):
    merges_since: int


class CiNotUsed(NamedTuple):
    pass


class CiRun(NamedTuple):
    repo: str
    run_id: str
    tip: str


class CiJob(NamedTuple):
    name: str
    status: str
    conclusion: str
    completed_at: str


class CiView(NamedTuple):
    run_id: str
    attempt: int
    head: str
    event: str
    workflow_id: int
    status: str
    conclusion: str
    jobs: tuple[CiJob, ...]
    jobs_fault: str


class RedCheck(NamedTuple):
    check: str
    reason: str


class NoOtherRun(NamedTuple):
    reason: str


class GreenRun(NamedTuple):
    run_id: str
    note: str


class RedRun(NamedTuple):
    reason: str


class CiPushRemote(NamedTuple):
    url: str
    repo: str


class PushStartsCi(NamedTuple):
    workflow: str


class DispatchStartsCi(NamedTuple):
    workflow: str


class NoCiTrigger(NamedTuple):
    workflow: str


class PassedValidation(NamedTuple):
    input_tip: str
    validated_commit: str


class NoReusableValidation(NamedTuple):
    pass


class PointFailure(Exception):
    def __init__(self, step: str, detail: str) -> None:
        super().__init__(detail)
        self.step: str = step
        self.detail: str = detail


def report(step: str, state: str, detail: str) -> None:
    print(f"{step}: {state} — {detail.replace(chr(10), '; ')}", flush=True)


def command(step: str, *argv: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
    except OSError as error:
        raise PointFailure(step, str(error)) from error


def required(result: subprocess.CompletedProcess[str], step: str) -> str:
    if result.returncode:
        raise PointFailure(step, failure_detail(result))
    return result.stdout.strip()


def branch_tip(production: Production) -> str:
    return required(git(production.checkout, "rev-parse", f"refs/heads/{production.merge_branch}"), "ci collect")


def ci_push_remote(checkout: Path) -> CiPushRemote:
    url = required(git(checkout, "remote", "get-url", "--push", "--all", "origin"), "ci start")
    if not url or "\n" in url:
        raise PointFailure("ci start", "origin must have one push URL")
    identity = remote_identity(url, str(checkout))
    match = re.fullmatch(r"https://([a-zA-Z0-9.-]+)/([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)", identity)
    if match is None:
        raise PointFailure("ci start", "origin push URL must name a GitHub repository")
    host, repo = match.groups()
    if host == "ssh.github.com":
        host = "github.com"
    return CiPushRemote(url, f"{host}/{repo}")


def ci_record(state_dir: Path) -> CiRecord | NoCiRecord:
    try:
        return read_ci_record(state_dir)
    except InvalidCiRecord as error:
        raise PointFailure("due", str(error)) from error


def due(production: Production, state_dir: Path, no_ci: bool) -> CiDue | CiNotDue | CiNotUsed:
    if no_ci:
        return CiNotUsed()
    count = len(merged_checkpoints(production))
    record = ci_record(state_dir)
    since = count - (record.merges_collected if isinstance(record, CiRecord) else 0)
    return CiDue() if since >= 5 or since < 0 else CiNotDue(since)


def write_json(path: Path, fields: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    _ = temporary.write_text(json.dumps(fields) + "\n", encoding="utf-8")
    _ = temporary.replace(path)


def read_run(state_dir: Path) -> CiRun:
    path = state_dir / "ci_run.json"
    if not path.exists():
        raise PointFailure("ci collect", "no started CI point; run ci start")
    raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
    if not isinstance(raw, dict):
        raise PointFailure("ci collect", f"invalid {path}")
    fields = cast(dict[str, object], raw)
    repo, run_id, tip = fields.get("repo"), fields.get("run_id"), fields.get("tip")
    if not all(isinstance(value, str) and value for value in (repo, run_id, tip)):
        raise PointFailure("ci collect", f"invalid {path}")
    return CiRun(cast(str, repo), cast(str, run_id), cast(str, tip))


def handoff(output: str) -> CiRun:
    block = output.rpartition("=== CI HANDOFF TO AGENT ===")[2]
    fields = dict(re.findall(r"(?m)^(repo|sha|run_id):\s*(\S+)", block))
    if any(key not in fields for key in ("repo", "sha", "run_id")) or fields["run_id"] == "none":
        raise PointFailure("ci start", "validation did not provide a CI run; rerun ci start")
    return CiRun(fields["repo"], fields["run_id"], fields["sha"])


def branch_matches(pattern: str, branch: str) -> bool:
    """Match the complete branch name with GitHub's filter syntax."""
    tokens = [match.group() for match in re.finditer(r"\\.|\*\*/|\*\*|\*|\[[a-zA-Z0-9-]+\]|.", pattern)]
    parts: list[str] = []
    for index, token in enumerate(tokens):
        if token == "**/":
            parts.append("(?:.*/)?")
        elif token == "**":
            parts.append(".*")
        elif token == "*":
            parts.append("[^/]*")
        elif token in ("?", "+") and index and tokens[index - 1] not in ("*", "**", "**/", "?", "+"):
            parts[-1] = f"(?:{parts[-1]}){token}"
        elif token.startswith("[") and len(token) > 1:
            parts.append(token)
        else:
            parts.append(re.escape(token.removeprefix("\\") if len(token) > 1 else token))
    return re.fullmatch("".join(parts), branch) is not None


def ci_workflow_events(checkout: Path, tip: str, workflow: str) -> dict[str, object]:
    source = git(checkout, "show", f"{tip}:{workflow}")
    _ = required(source, "ci start")
    # BaseLoader keeps the `on` key as text.
    parse = ("import json, sys, yaml; "
             "print(json.dumps(yaml.load(sys.stdin, Loader=yaml.BaseLoader)))")
    result = subprocess.run(["uv", "--no-config", "run", "--no-project", "--with", "PyYAML",
                             "--python", sys.executable, "--", "python", "-c", parse],
                            input=source.stdout, capture_output=True, text=True, check=False)
    if result.returncode:
        raise PointFailure("ci start", failure_detail(result, lines=1))
    document = cast(object, json.loads(result.stdout))
    if not isinstance(document, dict):
        return {}
    fields = cast(dict[str, object], document)
    jobs = fields.get("jobs")
    if not isinstance(jobs, dict) or not any(
        isinstance(job, dict) and cast(dict[str, object], job).get("name", job_id) == REQUIRED_CI_JOB
        for job_id, job in cast(dict[str, object], jobs).items()
    ):
        return {}
    events = fields.get("on")
    if isinstance(events, dict):
        return cast(dict[str, object], events)
    if isinstance(events, str):
        return {events: ""}
    if isinstance(events, list):
        return {event: "" for event in cast(list[object], events) if isinstance(event, str)}
    return {}


def push_covers_branch(filters: object, branch: str) -> bool:
    if not isinstance(filters, dict):
        return filters in ("", "null", "Null", "NULL", "~")
    fields = cast(dict[str, object], filters)
    if "paths" in fields or "paths-ignore" in fields:
        return False
    for key in ("branches", "branches-ignore"):
        if key not in fields:
            continue
        patterns = fields[key]
        if not isinstance(patterns, list):
            raise ValueError(f"{key} must be a list of patterns")
        included = key == "branches-ignore"
        for pattern in cast(list[object], patterns):
            if not isinstance(pattern, str):
                raise ValueError(f"{key} must contain only text patterns")
            negative = key == "branches" and pattern.startswith("!")
            if branch_matches(pattern[1:] if negative else pattern, branch):
                included = key == "branches" and not negative
        return included
    return "tags" not in fields and "tags-ignore" not in fields


def ci_trigger(production: Production, tip: str, remote: CiPushRemote) -> PushStartsCi | DispatchStartsCi | NoCiTrigger:
    try:
        workflows = promotion.ci_workflow_paths(production.checkout, tip)
    except Stop as error:
        raise PointFailure("ci start", error.detail) from error
    candidates: dict[str, bool] = {}
    for workflow in workflows:
        try:
            events = ci_workflow_events(production.checkout, tip, workflow)
            covers_push = "push" in events and push_covers_branch(events["push"], production.merge_branch)
        except (PointFailure, ValueError, re.error) as error:
            print(f"ci start: cannot use {workflow} — {' '.join(str(error).splitlines())}", file=sys.stderr)
            continue
        if covers_push or "workflow_dispatch" in events:
            candidates[workflow] = covers_push
    if not candidates:
        return NoCiTrigger(", ".join(workflows) or f"{promotion.CI_WORKFLOW_DIRECTORY}/ci.yml")
    host, _, repo = remote.repo.partition("/")
    rows = required(command("ci start", "gh", "api", "--hostname", host, "--paginate",
                            f"repos/{repo}/actions/workflows?per_page=100", "--jq",
                            ".workflows[] | [.path, .state] | @tsv",
                            cwd=production.checkout), "ci start").splitlines()
    registrations: dict[str, str] = {}
    for row in rows:
        path, state = row.split("\t", 1)
        registrations[path] = state
    push_workflows = [path for path, covers_push in candidates.items()
                      if covers_push and registrations.get(path, "active") == "active"]
    eligible = push_workflows or [path for path, covers_push in candidates.items()
                                  if not covers_push and registrations.get(path) == "active"]
    if not eligible:
        inactive_push = [path for path, covers_push in candidates.items() if covers_push and path in registrations]
        if inactive_push:
            raise PointFailure("ci start", f"inactive push CI workflow registration for {', '.join(inactive_push)}")
        raise PointFailure("ci start", f"no active CI workflow registration for {', '.join(candidates)}")
    if len(eligible) != 1:
        event = "push" if push_workflows else "dispatch"
        names = ", ".join(candidates)
        raise PointFailure(
            "ci start",
            f"multiple {event} workflows can start CI for {production.merge_branch}. Candidates are {names}",
        )
    workflow, = eligible
    name = Path(workflow).name
    return PushStartsCi(name) if push_workflows else DispatchStartsCi(name)


def require_ci_trigger(production: Production, tip: str, remote: CiPushRemote) -> PushStartsCi | DispatchStartsCi:
    trigger = ci_trigger(production, tip, remote)
    if isinstance(trigger, NoCiTrigger):
        raise PointFailure("ci start", f"{trigger.workflow}: no push trigger for {production.merge_branch} and no workflow_dispatch")
    return trigger


def reusable_validation(production: Production, record: Path, tip: str) -> PassedValidation | NoReusableValidation:
    try:
        raw = cast(object, json.loads(record.read_text(encoding="utf-8")))
    except (FileNotFoundError, UnicodeError, json.JSONDecodeError):
        return NoReusableValidation()
    if not isinstance(raw, dict):
        return NoReusableValidation()
    fields = cast(dict[str, object], raw)
    input_tip = fields.get("input_tip")
    validated = fields.get("validated_commit")
    if not isinstance(input_tip, str) or not isinstance(validated, str) or tip not in (input_tip, validated):
        return NoReusableValidation()
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", validated):
        return NoReusableValidation()
    commit = git(production.checkout, "cat-file", "-t", validated)
    if commit.returncode or commit.stdout.strip() != "commit":
        return NoReusableValidation()
    return PassedValidation(input_tip, validated)


def validate_commit(production: Production, tip: str, script: Path, validation_log: Path, push_origin: str) -> str:
    checkpoints = merged_checkpoints(production)
    checkpoint = (f"{checkpoints[-1].unit} phase {checkpoints[-1].phase}" if checkpoints else "production wrap")
    # The validation wrapper is OtherCommand and performs several validation operations.
    with copies.standing(str(production.owner.id), production.checkout, copies.CommittedSource(tip), step="ci") as checkout:
        source_url = required(git(checkout, "config", "--local", "--get", "remote.origin.url"), "ci start")
        settings = [(f"url.{push_origin}.pushInsteadOf", source_url)]
        for key in ("user.name", "user.email"):
            identity = git(production.checkout, "config", "--get", key)
            if identity.returncode == 0:
                settings.append((key, identity.stdout.strip()))
        # Git's command environment reaches validation's child commands without
        # changing the standing checkout's persistent configuration.
        inherited = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
        configuration = [f"GIT_CONFIG_COUNT={inherited + len(settings)}"]
        for index, (key, value) in enumerate(settings, inherited):
            configuration.extend((f"GIT_CONFIG_KEY_{index}={key}", f"GIT_CONFIG_VALUE_{index}={value}"))
        argv = ("env", *configuration, f"CARGO_TARGET_DIR={checkout / 'target'}", "bash", str(script.resolve()),
                "--validate-only", "--fix-commit",
                f"ci({production.name}): validation fixes after {checkpoint}")
        try:
            with validation_log.open("w", encoding="utf-8") as output:
                result = subprocess.run(argv, cwd=checkout, stdout=output, stderr=subprocess.STDOUT,
                                        text=True, check=False, pass_fds=copies.COMMAND_LOCKS.get())
            if result.returncode:
                detail = f"exit {result.returncode}, no step named"
                with validation_log.open(encoding="utf-8", errors="replace") as output:
                    for line in output:
                        marker = re.fullmatch(r"!!! VALIDATION FAILED at step: (.+) !!!", line.rstrip("\r\n"))
                        if marker is not None:
                            detail = f"step {marker.group(1)} failed"
                raise PointFailure("validation", f"{detail}; log {validation_log}")
        except OSError as error:
            raise PointFailure("validation", str(error)) from error
        validated = required(git(checkout, "rev-parse", "HEAD"), "ci start")
        _ = required(git(production.checkout, "fetch", "--no-tags", "--no-write-fetch-head", str(checkout), validated), "validation")
    return validated


def ci_start(production: Production, state_dir: Path, no_ci: bool, cancel_prior: bool) -> None:
    if no_ci:
        report("ci start", "ok", "skipped: no CI")
        return
    script = Path(os.environ.get("CI_POINTS_VALIDATE_SCRIPT", str(Path.home() / ".claude/scripts/validate_and_push/validate_and_push.sh"))).resolve()
    tip = branch_tip(production)
    remote = ci_push_remote(production.checkout)
    trigger = require_ci_trigger(production, tip, remote)
    state_dir.mkdir(parents=True, exist_ok=True)
    validation_record = state_dir / "ci_validation.json"
    saved = reusable_validation(production, validation_record, tip)
    if isinstance(saved, NoReusableValidation):
        saved = PassedValidation(tip, validate_commit(production, tip, script,
                                                      state_dir.resolve() / "ci_validation.log", remote.url))
        write_json(validation_record, {"input_tip": saved.input_tip, "validated_commit": saved.validated_commit})
    validated = saved.validated_commit
    push = ("env", f"PUSH_TARGET_BRANCH={production.merge_branch}", f"CI_VALIDATED_BASE={tip}",
            f"CI_PUSH_ORIGIN={remote.url}", f"CI_PUSH_REPO={remote.repo}",
            f"PRODUCTION_INTEGRATION_PUSH={promotion.integration_push_script(production)}",
            f"CANCEL_PRIOR={str(cancel_prior).lower()}", "bash", str(script.with_name("push_direct.sh")))
    with merge_lock(production.checkout, production.name):
        if ci_push_remote(production.checkout) != remote:
            raise PointFailure("ci start", "origin push URL changed during validation")
        if refusal := live_file_refusal(production.checkout, validated):
            raise PointFailure("validation", refusal)
        if validated != tip:
            current_branch = required(git(production.checkout, "branch", "--show-current"), "validation")
            if branch_tip(production) != tip or current_branch != production.merge_branch:
                raise PointFailure("validation", "merge branch moved during validation")
            _ = required(git(production.checkout, "merge", "--no-overwrite-ignore", "--ff-only", validated), "validation")
        published = required(command("validation", *push, "--publish-only", validated,
                                     cwd=production.checkout), "validation")
        publication = published.splitlines()[-1].split() if published else []
        if len(publication) != 2 or publication[1] not in ("pushed", "contained"):
            raise PointFailure("ci start", "push did not provide a published commit; rerun ci start")
        published_commit, publication_state = publication
        if published_commit != tip and required(git(production.checkout, "diff", "--name-only", tip, published_commit,
                                                   "--", ".github/workflows/"), "ci start"):
            trigger = require_ci_trigger(production, published_commit, remote)
        follow_args: tuple[str, ...] = (trigger.workflow, "push")
        if isinstance(trigger, DispatchStartsCi):
            dispatch_result = required(command("ci start", *push, "--dispatch-published", published_commit,
                                               trigger.workflow, cwd=production.checkout), "ci start")
            follow_args = (trigger.workflow, "workflow_dispatch", dispatch_result)
    followed = required(command("ci start", *push, "--follow-published", *publication, *follow_args,
                                cwd=production.checkout), "ci start")
    run = handoff(followed)
    if run.repo != remote.repo:
        raise PointFailure("ci start", f"CI run {run.run_id} is in {run.repo}, expected {remote.repo}")
    if run.tip != published_commit:
        raise PointFailure("ci start", f"CI run {run.run_id} is for {run.tip}, expected {published_commit}")
    if publication_state == "contained":
        report("validation", "ok", f"validated {tip}; no push; following {run.tip}")
    else:
        report("validation", "ok", f"validated {validated}; fast-forward push to origin/{production.merge_branch}")
    write_json(state_dir / "ci_run.json", {"repo": run.repo, "run_id": run.run_id, "tip": run.tip})
    report("ci start", "ok", f"run {run.run_id} on {run.tip} ({run.repo})")


def text_field(fields: dict[str, object], key: str) -> str:
    value = fields.get(key)
    return value if isinstance(value, str) else ""


def run_view(run_id: str, repo: str, checkout: Path) -> CiView:
    output = required(command("ci collect", "gh", "run", "view", run_id, "--repo", repo, "--json",
                              "attempt,headSha,event,workflowDatabaseId,status,conclusion,jobs", cwd=checkout), "ci collect")
    raw = cast(object, json.loads(output))
    if not isinstance(raw, dict):
        raise PointFailure("ci collect", "invalid GitHub run result")
    view = cast(dict[str, object], raw)
    head = text_field(view, "headSha")
    attempt, workflow_id = view.get("attempt"), view.get("workflowDatabaseId")
    jobs: list[CiJob] = []
    jobs_fault = ""
    raw_jobs = view.get("jobs")
    if isinstance(raw_jobs, list):
        for item in cast(list[object], raw_jobs):
            if not isinstance(item, dict):
                jobs_fault = f"invalid job result on {head}"
                break
            job = cast(dict[str, object], item)
            jobs.append(CiJob(text_field(job, "name"), text_field(job, "status"), text_field(job, "conclusion"),
                              text_field(job, "completedAt")))
    else:
        jobs_fault = f"CI on {head} has no job results"
    return CiView(run_id, attempt if isinstance(attempt, int) else 0, head, text_field(view, "event"),
                  workflow_id if isinstance(workflow_id, int) else 0, text_field(view, "status"),
                  text_field(view, "conclusion"), tuple(jobs), jobs_fault)


def recorded_view(run: CiRun, tip: str, checkout: Path) -> CiView:
    view = run_view(run.run_id, run.repo, checkout)
    if not view.head:
        raise PointFailure("ci collect", f"rerun CI on {tip}: CI result names no head commit")
    if view.head != run.tip or view.head != tip:
        raise PointFailure("ci collect", f"rerun CI on {tip}: CI ran on {view.head}")
    return view


def red_check(view: CiView, cargo_liner: bool) -> RedCheck | None:
    if view.status != "completed":
        return RedCheck("CI", f"CI on {view.head} is unfinished")
    if view.jobs_fault:
        return RedCheck("CI", view.jobs_fault)
    seen: set[str] = set()
    for job in view.jobs:
        may_skip = job.name in CARGO_LINER_CONDITIONAL_JOBS if cargo_liner else job.name != REQUIRED_CI_JOB
        red = job.conclusion != "success" and not (job.conclusion == "skipped" and may_skip)
        if cargo_liner:
            red = red or not job.name or job.name in seen or job.status != "completed"
        if red:
            return RedCheck(job.name or "job", f"CI ran on {view.head} ({job.conclusion or 'unfinished'})")
        seen.add(job.name)
    if cargo_liner:
        missing = (CARGO_LINER_REQUIRED_JOBS | CARGO_LINER_CONDITIONAL_JOBS) - seen
        if missing:
            return RedCheck("CI", f"missing jobs {', '.join(sorted(missing))}")
        return None if view.conclusion == "success" else RedCheck("CI", f"CI on {view.head} did not succeed")
    if REQUIRED_CI_JOB in seen and view.conclusion == "success":
        return None
    return RedCheck("CI" if REQUIRED_CI_JOB in seen else REQUIRED_CI_JOB,
                    f"CI ran on {view.head} ({view.conclusion or 'unfinished'})")


def double_names(view: CiView) -> set[str]:
    names = [job.name for job in view.jobs]
    return {name for name in names if names.count(name) > 1}


def failed_jobs_refusal(failed: list[str]) -> str:
    return f"another run cannot replace failed jobs: {', '.join(failed)}"


def search_refusal(recorded: CiView, cargo_liner: bool) -> str:
    """Say why no other run can replace the recorded run, or return an empty text."""
    if recorded.jobs_fault or not recorded.jobs:
        return f"run {recorded.run_id} has no job results to compare with another run"
    failed = [f"{job.name} (attempt {recorded.attempt}: {job.conclusion or 'no conclusion'})" for job in recorded.jobs
              if job.conclusion not in UNFAILED_CONCLUSIONS or (job.status == "completed" and not job.conclusion)]
    if failed:
        return failed_jobs_refusal(failed)
    if doubles := double_names(recorded):
        return f"run {recorded.run_id} has a double job name: {', '.join(sorted(doubles))}"
    detect = [job for job in recorded.jobs if job.name == DETECT_CHANGES_JOB]
    if detect or cargo_liner:
        if not any(job.status == "completed" and job.conclusion == "success" for job in detect):
            return f"{DETECT_CHANGES_JOB} of run {recorded.run_id} is not green"
    elif recorded.status != "completed":
        return f"run {recorded.run_id} is unfinished and has no {DETECT_CHANGES_JOB} job"
    return "" if recorded.workflow_id else f"run {recorded.run_id} names no workflow"


def attempts_refusal(run: CiRun, recorded: CiView, checkout: Path) -> str:
    """Name each job that failed in an attempt and is not green now, or return an empty text.

    The run view shows only the newest attempt, so a rerun hides a failure there.
    An open or cancelled job can already have a failed step.
    """
    host, _, repo = run.repo.partition("/")
    rows = required(command("ci collect", "gh", "api", "--hostname", host, "--paginate",
                            f"repos/{repo}/actions/runs/{run.run_id}/jobs?filter=all&per_page={JOB_ATTEMPTS_PAGE_SIZE}",
                            "--jq", JOB_ATTEMPTS_FILTER, cwd=checkout), "ci collect").splitlines()
    green = {job.name for job in recorded.jobs if job.status == "completed" and job.conclusion == "success"}
    listed: set[str] = set()
    failed: list[str] = []
    for row in rows:
        name, conclusion, failed_steps, attempt = row.split("\t")
        listed.add(name)
        end = failed_steps if conclusion in UNFAILED_CONCLUSIONS else conclusion
        if end and name not in green:
            failed.append(f"{name} (attempt {attempt}: {end})")
    if failed:
        return failed_jobs_refusal(failed)
    missing = {job.name for job in recorded.jobs} - listed
    return f"the attempts of run {run.run_id} do not list {', '.join(sorted(missing))}" if missing else ""


def proven_skips(recorded: CiView) -> set[str]:
    """Return the jobs that ended as skipped before the first cancelled job ended.

    GitHub also skips a job when a job that it needs is cancelled. GitHub times
    have whole seconds, so a skip in the same second proves nothing. A cancel of
    the whole run can skip a waiting job before a running job stops.
    """
    if recorded.conclusion == "cancelled":
        return set()
    cancelled = [job.completed_at for job in recorded.jobs if job.conclusion == "cancelled"]
    if not all(RUN_TIME.fullmatch(ended) for ended in cancelled):
        return set()
    return {job.name for job in recorded.jobs
            if job.conclusion == "skipped" and RUN_TIME.fullmatch(job.completed_at)
            and all(job.completed_at < ended for ended in cancelled)}


def other_run_refusal(recorded: CiView, other: CiView, cargo_liner: bool) -> str:
    """Say why the other run cannot replace the recorded run, or return an empty text."""
    if other.head != recorded.head:
        return f"ran on {other.head or 'no commit'}"
    if other.event != "push":
        return f"event is {other.event or 'unknown'}, not push"
    if other.workflow_id != recorded.workflow_id:
        return "is a run of another workflow"
    if doubles := double_names(other):
        return f"double job name {', '.join(sorted(doubles))}"
    if red := red_check(other, cargo_liner):
        return f"{red.check}: {red.reason}"
    recorded_names = {job.name for job in recorded.jobs}
    conclusions = {job.name: job.conclusion for job in other.jobs}
    if DETECT_CHANGES_JOB in conclusions and DETECT_CHANGES_JOB not in recorded_names:
        return f"run {recorded.run_id} has no {DETECT_CHANGES_JOB} job"
    needed = (recorded_names | conclusions.keys()) - proven_skips(recorded)
    unproven = [f"{name} ({conclusions.get(name, 'missing')})" for name in sorted(needed)
                if conclusions.get(name) != "success"]
    return f"no success for {', '.join(unproven)}" if unproven else ""


def other_green_run(run: CiRun, recorded: CiView, cargo_liner: bool, checkout: Path) -> CiView | NoOtherRun:
    if refusal := search_refusal(recorded, cargo_liner):
        return NoOtherRun(refusal)
    try:
        refusal = attempts_refusal(run, recorded, checkout)
    except (PointFailure, ValueError) as error:
        refusal = f"cannot read the attempts of run {run.run_id}: {error}"
    if refusal:
        return NoOtherRun(refusal)
    try:
        run_ids = required(command("ci collect", "gh", "run", "list", "--repo", run.repo,
                                   "--workflow", str(recorded.workflow_id), "--commit", run.tip,
                                   "--event", "push", "--status", "success", "--limit", "100",
                                   "--json", "databaseId", "--jq", ".[].databaseId", cwd=checkout),
                           "ci collect").split()
    except PointFailure as error:
        return NoOtherRun(f"cannot list other runs: {error}")
    refusals: list[str] = []
    for run_id in run_ids:
        if run_id == run.run_id:
            continue
        try:
            other = run_view(run_id, run.repo, checkout)
            refusal = other_run_refusal(recorded, other, cargo_liner)
        except (PointFailure, ValueError) as error:
            refusals.append(f"run {run_id}: cannot read the run: {error}")
            continue
        if not refusal:
            return other
        refusals.append(f"run {run_id}: {refusal}")
    return NoOtherRun("; ".join(refusals) or "no other complete green push run exists")


def collected_run(run: CiRun, recorded: CiView, cargo_liner: bool, checkout: Path) -> GreenRun | RedRun:
    red = red_check(recorded, cargo_liner)
    if red is None:
        return GreenRun(run.run_id, "")
    other = other_green_run(run, recorded, cargo_liner, checkout)
    if isinstance(other, NoOtherRun):
        return RedRun(f"rerun {red.check} on {run.tip}: {red.reason}; {other.reason}")
    not_green = [f"{job.name} {job.conclusion or 'unfinished'}" for job in recorded.jobs
                 if job.conclusion not in ("success", "skipped")]
    return GreenRun(other.run_id, f"; accepted for run {run.run_id} ({', '.join(not_green) or f'{red.check}: {red.reason}'}): "
                    + "a push run of the same workflow and commit with success for each job that "
                    + f"run {run.run_id} did not skip")


def ci_collect(production: Production, state_dir: Path, no_ci: bool) -> None:
    from scripts.production.production_doc import EnrolledPaths, ProductionPathsError, resolve_production_paths

    try:
        paths = resolve_production_paths(production.doc)
    except ProductionPathsError as error:
        raise PointFailure("ci collect", str(error)) from error
    cargo_liner = isinstance(paths, EnrolledPaths) and production.name == CARGO_LINER_PRODUCTION
    if no_ci:
        if cargo_liner:
            raise PointFailure("ci collect", "cargo-liner requires CI on its integration tip")
        report("ci collect", "ok", "skipped: no CI")
        return
    run = read_run(state_dir)
    tip = branch_tip(production)
    count = len(merged_checkpoints(production))
    recorded = recorded_view(run, tip, production.checkout)
    result = collected_run(run, recorded, cargo_liner, production.checkout)
    settled = result.run_id != run.run_id if isinstance(result, GreenRun) else recorded.status == "completed"
    if not settled:
        _ = command("ci collect", "gh", "run", "watch", run.run_id, "--repo", run.repo,
                    "--exit-status", cwd=production.checkout)
        recorded = recorded_view(run, tip, production.checkout)
        result = collected_run(run, recorded, cargo_liner, production.checkout)
    if isinstance(result, RedRun):
        raise PointFailure("ci collect", result.reason)
    if cargo_liner:
        with merge_lock(production.checkout, production.name):
            current = branch_tip(production)
            if current != tip:
                raise PointFailure("ci collect", f"rerun CI on {current}: integration moved during collection")
            write_json(state_dir / "ci_points.json", {"count": count, "tip": tip, "policy": "cargo-liner"})
    else:
        write_json(state_dir / "ci_points.json", {"count": count, "tip": tip})
    report("ci collect", "ok", f"run {result.run_id} green on {tip}; {count} code merges recorded{result.note}")
    print(f"--ci-green {tip}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    due_parser = commands.add_parser("due")
    ci_parser = commands.add_parser("ci")
    ci_commands = ci_parser.add_subparsers(dest="ci_action", required=True)
    start_parser = ci_commands.add_parser("start")
    _ = start_parser.add_argument("--cancel-prior", action="store_true")
    collect_parser = ci_commands.add_parser("collect")
    for subparser in (due_parser, start_parser, collect_parser):
        _ = subparser.add_argument("--production", required=True)
        _ = subparser.add_argument("--state-dir", required=True, type=Path)
        _ = subparser.add_argument("--no-ci", action="store_true")
    args = parser.parse_args()
    action = cast(str, args.action)
    step = action + (f" {cast(str, args.ci_action)}" if action == "ci" else "")
    try:
        production = read_production(cast(str, args.production))
        if action == "due":
            state = due(production, cast(Path, args.state_dir), cast(bool, args.no_ci))
            if isinstance(state, CiNotUsed):
                report("due", "ok", "skipped: no CI")
            elif isinstance(state, CiDue):
                report("due", "ok", "CI point due")
            else:
                report("due", "ok", f"{state.merges_since} of 5 code merges since last CI point")
        else:
            if cast(str, args.ci_action) == "start":
                ci_start(production, cast(Path, args.state_dir), cast(bool, args.no_ci),
                         cast(bool, args.cancel_prior))
            else:
                ci_collect(production, cast(Path, args.state_dir), cast(bool, args.no_ci))
        return 0
    except (copies.CopyError, PointFailure, Refusal, OSError, ValueError, json.JSONDecodeError) as error:
        report(error.step if isinstance(error, PointFailure) else step, "failed", str(error))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
