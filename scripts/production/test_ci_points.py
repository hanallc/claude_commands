"""Exercise CI points in disposable productions."""

from __future__ import annotations

from scripts.copies.copies_test_support import copies_environment
from scripts.lib import build_folders
from scripts.lib.git_test_support import fixture_git_environment

import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from typing import ClassVar, TypedDict, cast, final, override

from scripts.agents import remote
from scripts.production import ci_points, production_lifecycle, promotion
from scripts.production.cli_fixture import invoke_cli
from scripts.lib.main_push_lock import merge_lock
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


# Script completion deadlines only bound hangs; startup can be slow under load.
SCRIPT = Path(__file__).with_name("ci_points.py")
PUSH_REPO = "github.com/example/example"
PUSH_URL = f"git@{PUSH_REPO.replace('/', ':', 1)}.git"
PUSH_URL_443 = "ssh://git@ssh.github.com:443/example/example.git"
STUB = '''#!__PYTHON__
import json
import os
from pathlib import Path
import sys

state = Path(os.environ["CI_POINTS_TEST_STATE"])
name = Path(sys.argv[0]).name
args = sys.argv[1:]
with (state / "calls.jsonl").open("a", encoding="utf-8") as output:
    output.write(json.dumps({"name": name, "args": args}) + "\\n")
if name in ("send.py", "claude", "systemd-run", "ssh", "nix", "cargo-berth", "notifier.sh", "showrunners.py", "py"):
    raise SystemExit(0)
raise SystemExit(99)
'''
# A shell stub: each ci start runs it once for each workflow, and sh with jq starts fast.
# The x keeps the last newline of the source.
WORKFLOW_PARSER_STUB = r'''#!/bin/sh
source=$(cat; printf x)
source=${source%x}
printf '%s' "$source" | jq -Rs . >> "$CI_POINTS_TEST_STATE/workflow-sources.jsonl"
printf '%s' "$source" | jq -c . 2>/dev/null || { echo "Invalid workflow syntax" >&2; exit 1; }
'''
# A shell stub: each fetch and push of a test runs it, and sh starts fast. Git quotes the path in single quotes.
GIT_SSH_STUB = r'''#!/bin/sh
eval "host=\${$(($# - 1))} request=\${$#}"
case "$host" in
    git@github.com|git@ssh.github.com) ;;
    *) echo "Unexpected Git SSH request" >&2; exit 1 ;;
esac
case "$request" in
    "git-receive-pack 'example/example.git'"|"git-receive-pack '/example/example.git'") command=git-receive-pack ;;
    "git-upload-pack 'example/example.git'"|"git-upload-pack '/example/example.git'") command=git-upload-pack ;;
    *) echo "Unexpected Git SSH request" >&2; exit 1 ;;
esac
exec "$command" "$CI_POINTS_TEST_ORIGIN"
'''
GH_STUB = r'''#!/bin/bash
set -euo pipefail
state=${CI_POINTS_TEST_STATE:?}
reply=$(jq -cn --slurpfile result "$state/ci-result.json" --slurpfile others "$state/other-runs.json" --args '
    $ARGS.positional as $args | {name:"gh", args:$args},
    (if $args[0:2] == ["repo", "view"] then {nameWithOwner:"example/example"}
     elif $args[0:2] == ["run", "list"] then [$result[0] | {databaseId:123, headSha, status, conclusion}]
     elif $args[0:2] == ["run", "view"] then
         ($args[($args | index("--json")) + 1] / ",") as $fields |
         (first($others[0][] | select((.databaseId | tostring) == $args[2])) // $result[0]) |
         with_entries(select(.key as $key | $fields | index($key)))
     elif $args[0:2] == ["run", "watch"] then {code:(if $result[0].conclusion == "success" then 0 else 1 end)}
     else {code:99} end)' -- "$@")
printf '%s\n' "${reply%%$'\n'*}" >> "$state/calls.jsonl"
answer=${reply#*$'\n'}
if [[ ${1:-} == repo && ${2:-} == view ]]; then
    if [[ " $* " == *' defaultBranchRef '* ]]; then
        printf 'main\n'
    else
        printf 'example/example\n'
    fi
    exit 0
fi
if [[ ${1:-} == api && " $* " == *'/actions/workflows?'* ]]; then
    [[ " $* " == *' --hostname github.com '* && " $* " == *' repos/example/example/actions/workflows?'* ]]
    if [[ "${CI_POINTS_TEST_REGISTRATION_ERROR:-}" == true ]]; then
        printf 'Could not list workflow registrations\n' >&2
        exit 9
    fi
    jq -r "${@: -1}" "$state/registered-workflows.json"
    exit 0
fi
if [[ ${1:-} == api && " $* " == *'/actions/runs/'* ]]; then
    [[ " $* " == *' --hostname github.com --paginate repos/example/'*'/actions/runs/123/jobs?filter=all&per_page=30 --jq '* ]]
    if [[ -f "$state/fail-attempts" ]]; then
        printf 'Could not list jobs\n' >&2
        exit 9
    fi
    if [[ -f "$state/no-attempts" ]]; then
        exit 0
    fi
    # The two documents are two pages.
    { cat "$state/earlier-attempts.json"
      jq '{jobs: [.attempt as $attempt | .jobs[] | {name, conclusion, steps, run_attempt: $attempt}]}' "$state/ci-result.json"
    } | jq -r "${@: -1}"
    exit 0
fi
if [[ ${GH_REPO:-} == github.com/fork/other && " $* " != *' --repo github.com/example/example '* ]]; then
    printf 'GitHub selected the fork\n' >&2
    exit 9
fi
if [[ ${1:-} == workflow && ${2:-} == run ]]; then
    [[ $# == 8 && $3 == --repo && $4 == github.com/example/example && $5 == --ref && $6 == production && $7 == -- ]]
    sha=$(git ls-remote origin "refs/heads/$6" | cut -f1)
    jq -cn --arg sha "$sha" --arg workflow "$8" --arg branch "$6" '
        [{databaseId:124, headSha:$sha, workflow:$workflow, headBranch:$branch,
          status:"queued", conclusion:"", createdAt:"2026-10-30T00:01:00Z"}]' > "$state/dispatched-runs.json"
    if [[ -f "$state/delay-dispatch" ]]; then
        mv "$state/delay-dispatch" "$state/hide-dispatch-once"
    fi
    exit 0
fi
if [[ ${1:-} == run && ${2:-} == list && " $* " == *' --event workflow_dispatch '* ]]; then
    [[ " $* " == *' --limit 100 --json databaseId,status,conclusion,createdAt,headSha '* ]]
    branch= sha= workflow=
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --branch) branch=$2; shift ;;
            --commit) sha=$2; shift ;;
            --workflow) workflow=$2; shift ;;
        esac
        shift
    done
    listings=("$state/dispatch-runs.json")
    if [[ -f "$state/hide-dispatch-once" ]]; then
        rm "$state/hide-dispatch-once"
    else
        listings+=("$state/dispatched-runs.json")
    fi
    jq -cs --arg branch "$branch" --arg sha "$sha" --arg workflow "$workflow" '
        add | map(select(($branch == "" or .headBranch == $branch) and
                        ($sha == "" or (.querySha // .headSha) == $sha) and
                        ($workflow == "" or .workflow == $workflow)))' "${listings[@]}"
    exit 0
fi
if [[ ${1:-} == run && ${2:-} == list && " $* " == *' --status success '* ]]; then
    [[ " $* " == *' --workflow 7 --commit '*' --event push --status success --limit 100 --json databaseId --jq .[].databaseId '* ]]
    if [[ -f "$state/fail-search" ]]; then
        printf 'Could not list runs\n' >&2
        exit 9
    fi
    if [[ -f "$state/on-search" ]]; then
        sh "$state/on-search"
    fi
    printf '123\n'
    jq '.[].databaseId' "$state/other-runs.json"
    exit 0
fi
if [[ ${1:-} == run && ${2:-} == list && " $* " == *' databaseId,createdAt '* ]]; then
    if [[ -f "$state/fail-handoff" ]]; then
        rm "$state/fail-handoff"
        printf 'none 2026-10-30 00:00:00 UTC\n'
        exit 0
    fi
    printf '123 2026-10-30 00:00:00 UTC\n'
    exit 0
fi
if [[ ${1:-} == run && ${2:-} == watch && -n ${CI_POINTS_TEST_WATCH_HOOK:-} ]]; then
    "${TEST_PYTHON:?}" "$CI_POINTS_TEST_WATCH_HOOK"
fi
if [[ ${1:-} == run && ${2:-} == view && -f "$state/fail-view-${3:-}" ]]; then
    printf 'Could not read the run\n' >&2
    exit 9
fi
case "$answer" in
    '{"code":0}') exit 0 ;;
    '{"code":1}') exit 1 ;;
    '{"code":99}') exit 99 ;;
    *) printf '%s\n' "$answer" ;;
esac
'''
VALIDATE_STUB = '''#!/bin/sh
printf '%s\\n' "$*" >> "$CI_POINTS_TEST_STATE/validate-calls"
exit 0
'''
PUSH_STUB = '''#!/bin/sh
printf '%s|%s\\n' "$CANCEL_PRIOR" "$*" >> "$CI_POINTS_TEST_STATE/publish-calls"
if [ "$1" = --publish-only ]; then
    printf '%s contained\\n' "$2"
    exit 0
fi
printf '=== CI HANDOFF TO AGENT ===\\n'
printf 'repo: %s\\n' "$CI_PUSH_REPO"
printf 'sha: %s\\n' "$2"
printf 'run_id: 123\\n'
exit 0
'''


def workflow_source(events: object, job_name: str = "Test Suite") -> str:
    job = {"name": job_name, "runs-on": "ubuntu-latest", "steps": [{"run": "true"}]}
    return json.dumps({"on": events, "jobs": {"checks": job}}) + "\n"


class CiStepResult(TypedDict):
    name: str
    conclusion: str


class CiJobResult(TypedDict):
    name: str
    status: str
    conclusion: str
    completedAt: str
    steps: list[CiStepResult]


def ci_job(name: str, conclusion: str = "success", ended: str = "2026-12-24T16:30:00Z", *,
           test_step: str = "success") -> CiJobResult:
    """Return a job as gh shows it. An empty conclusion is an open job."""
    return {"name": name, "status": "completed" if conclusion else "queued", "conclusion": conclusion,
            "completedAt": ended if conclusion else "0001-01-01T00:00:00Z",
            "steps": [{"name": "Run tests", "conclusion": test_step}]}


def replace_job(jobs: tuple[CiJobResult, ...], *changed: CiJobResult) -> tuple[CiJobResult, ...]:
    names = {job["name"] for job in changed}
    return (*(job for job in jobs if job["name"] not in names), *changed)


def without_job(jobs: tuple[CiJobResult, ...], name: str) -> tuple[CiJobResult, ...]:
    return tuple(job for job in jobs if job["name"] != name)


CANCELLED_AT = "2026-12-24T16:43:29Z"
GREEN_JOBS = (ci_job("Detect Changes"), ci_job("Test Suite"), ci_job("macOS"), ci_job("Docs", "skipped"))
CANCELLED_JOBS = replace_job(GREEN_JOBS, ci_job("macOS", "cancelled", CANCELLED_AT))
CARGO_GREEN_JOBS = tuple(
    ci_job(name, "skipped" if name.startswith("cargo-mend") else "success")
    for name in sorted(ci_points.CARGO_LINER_REQUIRED_JOBS | ci_points.CARGO_LINER_CONDITIONAL_JOBS)
)
CARGO_CANCELLED_JOBS = replace_job(CARGO_GREEN_JOBS, ci_job("macOS cargo-tile", "cancelled", CANCELLED_AT))


class ValidationObservation(TypedDict):
    directory: str
    initial: str
    validated: str
    origin: str
    push_origin: str
    remote_tip: str
    cargo_target: str
    local_config: str
    slot_git: bool
    cache: str


@final
class CiPointsTests(unittest.TestCase):

    root: Path = Path()
    home: Path = Path()
    origin: Path = Path()
    checkout: Path = Path()
    state: Path = Path()
    stub_state: Path = Path()
    bin: Path = Path()
    doc: Path = Path()
    log: Path = Path()
    env: dict[str, str] = {}
    fixture_root: ClassVar[Path]
    fixture_seed: ClassVar[Path]
    fixture_environment: ClassVar[dict[str, str]]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        builder = cls(methodName="runTest")
        cls.addClassCleanup(builder.doCleanups)
        builder.build_fixture()
        cls.fixture_root = builder.root
        cls.fixture_environment = dict(builder.env)
        seed_root = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="ci-points-seed-")))
        cls.fixture_seed = seed_root / "case"
        _ = shutil.copytree(builder.root, cls.fixture_seed, symlinks=True)
        shutil.rmtree(builder.root)

    @override
    def setUp(self) -> None:
        self.root = self.fixture_root
        self.addCleanup(shutil.rmtree, self.root)
        _ = shutil.copytree(self.fixture_seed, self.root, symlinks=True)
        self.home = self.root / "home"
        self.origin = self.root / "origin.git"
        self.checkout = self.root / "checkout"
        self.state = self.root / "state"
        self.stub_state = self.root / "stub-state"
        self.bin = self.root / "bin"
        self.doc = self.checkout / "tool-based-ui-production.md"
        self.log = self.checkout / "production.log"
        self.env = dict(self.fixture_environment)
        _ = self.git("update-index", "--refresh")

    def build_fixture(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "home"
        self.home.mkdir()
        self.origin = self.root / "origin.git"
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()
        self.stub_state = self.root / "stub-state"
        self.stub_state.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.doc = self.checkout / "tool-based-ui-production.md"
        self.log = self.checkout / "production.log"
        for name in ("gh", "claude",
                     "systemd-run", "ssh", "nix", "cargo-berth"):
            self.stub(self.bin / name)
        parser = self.bin / "uv"
        self.write(parser, WORKFLOW_PARSER_STUB)
        parser.chmod(0o755)
        git_ssh = self.bin / "fixture-git-ssh"
        self.write(git_ssh, GIT_SSH_STUB.replace("__PYTHON__", sys.executable))
        git_ssh.chmod(0o755)
        for path in (self.bin / "validate_and_push.sh",
                     self.home / ".claude/scripts/validate_and_push/validate_and_push.sh"):
            path.parent.mkdir(parents=True, exist_ok=True)
            self.write(path, VALIDATE_STUB)
            path.chmod(0o755)
            self.write(path.with_name("push_direct.sh"), PUSH_STUB)
        for relative in (".claude/scripts/message/send.py", ".claude/scripts/message/notifier.sh",
                         ".claude/scripts/production/showrunners.py", ".claude/scripts/lib/py"):
            self.stub(self.home / relative)
        self.env = {**fixture_git_environment(self.root), **copies_environment(self.root, repository="origin"),
                    "GIT_CONFIG_SYSTEM": os.devnull, "HOME": str(self.home), "CI_POINTS_TEST_STATE": str(self.stub_state), "TEST_PYTHON": sys.executable,
                    "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
                    "XDG_CACHE_HOME": str(self.home / ".cache"),
                    "GIT_SSH_COMMAND": shlex.quote(str(git_ssh)), "GIT_SSH_VARIANT": "ssh",
                    "CI_POINTS_TEST_ORIGIN": str(self.origin), "GH_REPO": PUSH_REPO,
                    "CLAUDE_CODE_SESSION_ID": "test-showrunner",
                    "UNIT_HISTORY_DIR": str(self.root / "history"),
                    "NOTIFIER_STATE_DIR": str(self.state / "notifier"),
                    "NOTIFIER_SESSIONS_DIR": str(self.state / "sessions")}
        _ = self.git("init", "--bare", str(self.origin), cwd=self.root)
        _ = self.git("init", "-b", "main")
        with (self.checkout / ".git/info/exclude").open("a", encoding="utf-8") as stream:
            _ = stream.write(f"\n/{self.doc.name}\n")
        _ = self.git("config", "user.name", "CI Points Test")
        _ = self.git("config", "user.email", "ci-points@example.invalid")
        _ = self.git("remote", "add", "origin", str(self.origin))
        _ = self.git("remote", "set-url", "--push", "origin", PUSH_URL)
        self.write(self.checkout / "README.md", "base\n")
        self.write(self.checkout / "Cargo.toml", "[workspace]\n")
        self.write(self.checkout / ".github/workflows/ci.yml", workflow_source("push"))
        _ = self.git("add", "README.md", "Cargo.toml", ".github/workflows/ci.yml")
        _ = self.git("commit", "-m", "initial")
        _ = self.git("push", "-u", "origin", "main")
        _ = self.git("switch", "-c", "production")
        with (self.checkout / ".git/info/exclude").open("a", encoding="utf-8") as excluded:
            _ = excluded.write("production.log\n")
        self.write(self.log, "# Production log — example\n\n### STATE\n")
        self.production_doc()
        from scripts.production.staff_test_support import fixture_member, isolated_staff_file
        from scripts.production import staff
        self.env["STAFF_FILE"] = str(self.root / "staff.json")
        with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
            machine = remote.local_machine()
            owner = fixture_member("showrunner", name="example", doc=staff.LiveDoc(machine, self.doc))
            _ = fixture_member("unit", name="alpha", parent=owner.id,
                               worktree=staff.PresentWorktree(machine, self.checkout))
        _ = self.git("push", "-u", "origin", "production")
        self.ci_result(self.git("rev-parse", "HEAD"))
        self.write(self.stub_state / "registered-workflows.json", json.dumps({
            "workflows": [{"path": ".github/workflows/ci.yml", "state": "active"}],
        }))
        self.write(self.stub_state / "dispatch-runs.json", "[]\n")
        self.write(self.stub_state / "dispatched-runs.json", "[]\n")
        self.write(self.stub_state / "other-runs.json", "[]\n")
        self.write(self.stub_state / "earlier-attempts.json", '{"jobs": []}\n')

    def stub(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.write(path, GH_STUB if path.name == "gh" else STUB.replace("__PYTHON__", sys.executable))
        path.chmod(0o755)

    def write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text, encoding="utf-8")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        result = subprocess.run(["git", *args], cwd=cwd or self.checkout, env=self.env,
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout.strip()

    def production_doc(self) -> None:
        self.write(self.doc, "\n".join((
            "# Production — example", "", "> **Status: PRODUCTION — running.** Example production.",
            "", "## Production Context", "", "- **Merge branch:** `production`",
            "- **Showrunner session:** test-showrunner",
            "- **User zone:** America/Los_Angeles",
            "- **Updates:** every 15 minutes", "- **Push:** git", "",
            "## Production rules", "", "- CI runs on the production branch.", "",
        )))

    def run_ci(self, *args: str, production: str = "example") -> subprocess.CompletedProcess[str]:
        arguments = [*args, "--production", production]
        return invoke_cli(ci_points, ci_points.main, arguments, self.env, self.checkout)

    def promote_main(self, *args: str) -> subprocess.CompletedProcess[str]:
        # In process, as production_lifecycle_test_support.run_lifecycle runs the lifecycle CLI.
        return invoke_cli(production_lifecycle, production_lifecycle.main,
                          ["promote-main", "--production", "example", *args], self.env, self.checkout,
                          production_state=True)

    def calls(self, name: str) -> list[list[str]]:
        path = self.stub_state / "calls.jsonl"
        if not path.exists():
            return []
        rows = (cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines())
        return [cast(list[str], row["args"]) for row in rows if row["name"] == name]

    def ci_result(self, head: str, *, conclusion: str = "success",
                  status: str = "completed", test_suite: str = "success") -> None:
        record = {"databaseId": 123, "headSha": head, "status": status,
                  "conclusion": conclusion, "jobs": [
                      {"name": "Test Suite", "conclusion": test_suite, "status": status},
                      {"name": "macOS: Compile and Test", "conclusion": "skipped", "status": "completed"}]}
        self.write(self.stub_state / "ci-result.json", json.dumps(record))

    def fixed_commit_validation(self, *, move_branch: bool = False,
                                fix_commit: bool = False, fail: bool = False) -> None:
        self.env.update({"CI_POINTS_TEST_CHECKOUT": str(self.checkout),
                         "CI_POINTS_TEST_MOVE": str(int(move_branch)),
                         "CI_POINTS_TEST_FIX": str(int(fix_commit)),
                         "CI_POINTS_TEST_FAIL": str(int(fail))})
        validate = self.bin / "validate_and_push.sh"
        self.env["CI_POINTS_VALIDATE_SCRIPT"] = str(validate)
        scripts = SCRIPT.parents[1] / "validate_and_push"
        for name in ("validate_and_push.sh", "push_direct.sh"):
            _ = shutil.copy2(scripts / name, self.bin / name)
        library = self.bin.parent / "lib"
        shim = library / "py"
        self.write(shim, f'#!/bin/sh\nexec {shlex.quote(str(scripts.parent / "lib/py"))} "$@"\n')
        shim.chmod(0o755)
        for name in ("land_main.py", "main_push_lock.py"):
            _ = shutil.copy2(scripts.parent / "lib" / name, library / name)
        self.write(self.bin / "run_validation.sh", '''#!/bin/sh
set -eu
"$TEST_PYTHON" - <<'PY'
import json
import os
from pathlib import Path
import subprocess

state = Path(os.environ["CI_POINTS_TEST_STATE"])
checkout = Path(os.environ["CI_POINTS_TEST_CHECKOUT"])
directory = Path.cwd()

def git(*args, cwd=directory):
    return subprocess.run(["git", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()

initial = git("rev-parse", "HEAD")
origin = git("remote", "get-url", "origin")
if os.environ["CI_POINTS_TEST_FIX"] == "1" and (directory / "README.md").read_text() != "validation fix\\n":
    (directory / "README.md").write_text("validation fix\\n")
    git("add", "README.md")
    git("-c", "user.name=CI Points Test", "-c", "user.email=ci-points@example.invalid",
        "commit", "-m", "validation fix")
validated = git("rev-parse", "HEAD")
if os.environ["CI_POINTS_TEST_MOVE"] == "1":
    git("commit", "--allow-empty", "-m", "concurrent merge", cwd=checkout)
    git("push", "origin", "production", cwd=checkout)
remote_tip = git("ls-remote", "origin", "refs/heads/production").split()[0]
observation = {
    "directory": str(directory), "initial": initial, "validated": validated,
    "origin": origin, "push_origin": git("remote", "get-url", "--push", "origin"), "remote_tip": remote_tip,
    "cargo_target": os.environ.get("CARGO_TARGET_DIR", ""),
    "local_config": Path(git("rev-parse", "--path-format=absolute", "--git-path", "config")).read_text(),
    "slot_git": (directory / ".git").is_file(),
    "cache": str((directory / "target").resolve()),
}
(state / "validation-observation.json").write_text(json.dumps(observation))
with (state / "validation-attempts.jsonl").open("a") as attempts:
    attempts.write(json.dumps(observation) + "\\n")
result = json.loads((state / "ci-result.json").read_text())
result["headSha"] = validated if os.environ["CI_POINTS_TEST_FIX"] == "1" else remote_tip
(state / "ci-result.json").write_text(json.dumps(result))
if os.environ["CI_POINTS_TEST_FAIL"] == "1":
    print("FAILED: fixed-commit validation")
    raise SystemExit(7)
PY
''')
        update = self.origin / "hooks/update"
        self.write(update, '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CI_POINTS_TEST_STATE/pushes"\n')
        update.chmod(0o755)

    def validation_observation(self) -> ValidationObservation:
        return cast(ValidationObservation, json.loads(
            (self.stub_state / "validation-observation.json").read_text(encoding="utf-8")))

    def test_validation_without_a_build_cache_publishes_the_fix_and_removes_its_copy(self) -> None:
        _ = self.git("rm", "Cargo.toml")
        _ = self.git("commit", "-m", "repository without a build cache")
        _ = self.git("push", "origin", "production")
        self.fixed_commit_validation(fix_commit=True)

        result = self.start_point()

        observed = self.validation_observation()
        checkout = Path(observed["directory"])
        self.assertNotEqual(checkout, self.checkout)
        self.assertEqual(observed["origin"], str(self.origin))
        self.assertNotEqual(observed["validated"], observed["initial"])
        self.assertEqual(ci_points.read_run(self.state).tip, observed["validated"])
        self.assertEqual(self.git("rev-parse", "HEAD"), observed["validated"])
        self.assertIn("fast-forward push", result.stdout)
        self.assertTrue(checkout.exists())
        self.assertEqual(build_folders.build_folder_state(checkout), "free")

    def test_failed_validation_without_a_build_cache_keeps_its_log_and_removes_its_copy(self) -> None:
        _ = self.git("rm", "Cargo.toml")
        _ = self.git("commit", "-m", "repository without a build cache")
        _ = self.git("push", "origin", "production")
        self.fixed_commit_validation(fail=True)

        result = self.run_ci("ci", "start", "--state-dir", str(self.state))

        self.assert_step(result, "validation", False)
        checkout = Path(self.validation_observation()["directory"])
        self.assertNotEqual(checkout, self.checkout)
        self.assertTrue(checkout.exists())
        self.assertEqual(build_folders.build_folder_state(checkout), "free")
        log = self.state / "ci_validation.log"
        self.assertIn(str(log), result.stdout)
        self.assertIn("FAILED: fixed-commit validation", log.read_text())
        self.assertNotIn(str(checkout), result.stdout)
        self.assertFalse((self.state / "ci_run.json").exists())

    def test_a_contained_validated_commit_passes_after_the_branch_moves_without_pushing(self) -> None:
        initial = self.git("rev-parse", "HEAD")
        self.fixed_commit_validation(move_branch=True)

        result = self.start_point()

        observed = self.validation_observation()
        self.assertEqual(observed["initial"], initial)
        self.assertEqual(observed["validated"], initial)
        self.assertNotEqual(observed["remote_tip"], initial)
        self.assertIn(f"validation: ok — validated {initial}; no push; following {observed['remote_tip']}",
                      result.stdout)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), observed["remote_tip"])
        pushes = (self.stub_state / "pushes").read_text().splitlines()
        self.assertEqual(pushes, [f"refs/heads/production {initial} {observed['remote_tip']}"])
        self.assertEqual(ci_points.read_run(self.state).tip, observed["remote_tip"])
        self.assertTrue(any("--commit" in call and observed["remote_tip"] in call
                            for call in self.calls("gh")), self.calls("gh"))
        self.assertTrue(observed["slot_git"])
        self.assertTrue(Path(observed["directory"]).exists())
        self.assertEqual(build_folders.build_folder_state(Path(observed["directory"])), "free")
        self.assertTrue(Path(observed["cache"]).is_dir())

        main = self.git("rev-parse", "main", cwd=self.origin)
        for branch in ("main", "refs/heads/main"):
            with self.subTest(integration_destination=branch):
                result = subprocess.run(["bash", str(self.bin / "push_direct.sh"), "--publish-only", initial],
                                        cwd=self.checkout, text=True, capture_output=True,
                                        env={**self.env, "PUSH_TARGET_BRANCH": branch,
                                             "PRODUCTION_INTEGRATION_PUSH": str(Path(promotion.__file__).resolve())},
                                        timeout=TEST_HANG_GUARD_SECS, check=False)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("refs/heads/main is not an integration branch", result.stderr)
                self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), main)
                self.assertEqual((self.stub_state / "pushes").read_text().splitlines(), pushes)

    def test_a_validation_fix_fast_forwards_an_unchanged_remote_branch(self) -> None:
        initial = self.git("rev-parse", "HEAD")
        self.fixed_commit_validation(fix_commit=True)

        result = self.start_point()

        observed = self.validation_observation()
        fixed = observed["validated"]
        self.assertNotEqual(fixed, initial)
        self.assertIn(f"validation: ok — validated {fixed}; fast-forward push to origin/production",
                      result.stdout)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), fixed)
        self.assertEqual(self.git("rev-parse", f"{fixed}^", cwd=self.origin), initial)
        self.assertEqual((self.stub_state / "pushes").read_text().splitlines(),
                         [f"refs/heads/production {initial} {fixed}"])
        self.assertEqual(ci_points.read_run(self.state).tip, fixed)
        self.assertEqual(self.git("rev-parse", "HEAD"), fixed)
        self.assertEqual(self.git("show", "production:README.md", cwd=self.origin), "validation fix")
        self.assertEqual((self.checkout / "README.md").read_text(), "validation fix\n")
        self.assertTrue(observed["slot_git"])
        self.assertTrue(Path(observed["directory"]).exists())
        self.assertEqual(build_folders.build_folder_state(Path(observed["directory"])), "free")
        self.assertTrue(Path(observed["cache"]).is_dir())

    def test_ci_start_selects_a_trigger_from_the_committed_workflow(self) -> None:
        directory = self.checkout / ".github/workflows"
        parser_log = self.stub_state / "workflow-sources.jsonl"
        self.fixed_commit_validation()
        cases: tuple[tuple[str, dict[str, object], str, str | dict[str, str]], ...] = (
            ("push", {"ci.yml": {"push": {"branches": ["*", "!prod*", "production"]},
                                 "workflow_dispatch": {}}}, "push", "active"),
            ("dispatch", {"ci.yml": {"push": {"branches-ignore": ["prod**"]},
                                     "workflow_dispatch": {}}}, "ci.yml", "active"),
            ("refuse", {"ci.yml": {"push": {"branches": ["main", "init/**"]}}}, "no trigger", "active"),
            ("paths", {"ci.yml": {"push": {"branches": ["production"], "paths": ["src/**"]},
                                  "workflow_dispatch": {}}}, "ci.yml", "active"),
            ("paths-ignore", {"ci.yml": {"push": {"branches": ["production"], "paths-ignore": ["docs/**"]},
                                         "workflow_dispatch": {}}}, "ci.yml", "active"),
            ("unregistered", {"ci.yml": "workflow_dispatch"}, "no registration", "missing"),
            ("disabled", {"ci.yml": "workflow_dispatch"}, "no registration", "disabled_manually"),
            ("unregistered push", {"branch-only.yml": "push"}, "push:branch-only.yml", "missing"),
            ("push before dispatch", {"branch-only.yml": "push", "build.yml": "workflow_dispatch"},
             "push:branch-only.yml", {"build.yml": "active"}),
            ("ambiguous push before dispatch", {"branch-only.yml": "push", "build.yml": "workflow_dispatch",
                                                 "ci.yml": "push"},
             "ambiguous push", {"build.yml": "active", "ci.yml": "active"}),
            ("disabled push", {"ci.yml": "push"}, "inactive push", "disabled_manually"),
            ("registration query error", {"ci.yml": "push"}, "query error", "active"),
            ("secondary", {"ci.yml": "pull_request", "build.yml": "workflow_dispatch"}, "build.yml", "active"),
            ("malformed", {"aux.yml": None, "build.yml": "workflow_dispatch"}, "build.yml", "active"),
            ("lint push", {"ci.yml": "workflow_dispatch", "lint.yml": "push"}, "ci.yml", "active"),
            ("fork override", {"ci.yml": "workflow_dispatch"}, "ci.yml", "active"),
            ("disabled first", {"a.yml": "push", "z.yml": "push"}, "push:z.yml",
             {"a.yml": "disabled_manually", "z.yml": "active"}),
            ("ssh over 443", {"ci.yml": "workflow_dispatch"}, "ci.yml", "active"),
        )
        registration_errors = {
            "no registration": "no active CI workflow registration for .github/workflows/ci.yml",
            "inactive push": "inactive push CI workflow registration for .github/workflows/ci.yml",
            "query error": "stderr: Could not list workflow registrations",
            "ambiguous push": (
                "multiple push workflows can start CI for production. "
                + "Candidates are .github/workflows/branch-only.yml, .github/workflows/build.yml, "
                + ".github/workflows/ci.yml"
            ),
        }
        for case, workflows, expected, registration in cases:
            with self.subTest(trigger=case):
                _ = self.git("rm", "-rf", ".github/workflows")
                sources = {name: ("on: [\n" if events is None else
                                  workflow_source(events, "Lint" if name == "lint.yml" else "Test Suite"))
                           for name, events in workflows.items()}
                for name, source in sources.items():
                    self.write(directory / name, source)
                _ = self.git("add", str(directory))
                _ = self.git("commit", "--allow-empty", "-m", f"Set CI trigger for {case}")
                tip = self.git("rev-parse", "HEAD")
                for name in workflows:
                    self.write(directory / name, workflow_source("pull_request"))
                states = dict.fromkeys(workflows, registration) if isinstance(registration, str) else registration
                registrations = [{"path": f".github/workflows/{name}", "state": state}
                                 for name, state in states.items() if state != "missing"]
                self.write(self.stub_state / "registered-workflows.json", json.dumps({"workflows": registrations}))
                self.write(parser_log, "")
                calls_before = len(self.calls("gh"))
                attempts = self.stub_state / "validation-attempts.jsonl"
                previous = attempts.read_text() if attempts.is_file() else ""
                self.env["GH_REPO"] = "github.com/fork/other" if case == "fork override" else PUSH_REPO
                self.env["CI_POINTS_TEST_REGISTRATION_ERROR"] = str(expected == "query error").lower()
                if case == "ssh over 443":
                    _ = self.git("remote", "set-url", "--push", "origin", PUSH_URL_443)

                result = self.run_ci("ci", "start", "--state-dir", str(self.state))

                calls = self.calls("gh")[calls_before:]
                self.assertEqual([json.loads(line) for line in parser_log.read_text().splitlines()],
                                 [sources[name] for name in sorted(sources)])
                if case == "malformed":
                    self.assertIn("cannot use .github/workflows/aux.yml", result.stderr)
                    self.assertIn("Invalid workflow syntax", result.stderr)
                if expected == "no trigger":
                    self.assert_step(result, "ci start", False)
                    self.assertEqual(result.stdout.splitlines(), [
                        "ci start: failed — .github/workflows/ci.yml: no push trigger for production and no workflow_dispatch",
                    ])
                    self.assertEqual(attempts.read_text(), previous)
                    self.assertEqual(calls, [])
                    continue
                if expected in registration_errors:
                    self.assert_step(result, "ci start", False)
                    self.assertEqual(result.stdout.splitlines(), [
                        f"ci start: failed — {registration_errors[expected]}",
                    ])
                    self.assertEqual(attempts.read_text(), previous)
                    self.assertEqual([call[0] for call in calls], ["api"])
                    continue
                self.assert_step(result, "ci start", True)
                run = ci_points.read_run(self.state)
                self.assertEqual(run.tip, tip)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tip)
                if case in ("fork override", "ssh over 443"):
                    self.assertEqual(run.repo, PUSH_REPO)
                if case == "ssh over 443":
                    self.assertEqual(self.validation_observation()["push_origin"], PUSH_URL_443)
                if expected == "push" or expected.startswith("push:"):
                    workflow = expected.partition(":")[2] or "ci.yml"
                    self.assertFalse(any(call[:2] == ["workflow", "run"] for call in calls))
                    self.assertTrue(any("--commit" in call and tip in call and workflow in call
                                        and "push" in call for call in calls))
                else:
                    dispatch = ["workflow", "run", "--repo", PUSH_REPO, "--ref", "production", "--", expected]
                    self.assertIn(dispatch, calls)
                    discovery = [index for index, call in enumerate(calls) if "--commit" in call]
                    self.assertEqual(len(discovery), 2)
                    self.assertLess(discovery[0], calls.index(dispatch))
                    self.assertLess(calls.index(dispatch), discovery[1])
                    self.assertTrue(all("workflow_dispatch" in calls[index] for index in discovery))
                    self.assertEqual(run.run_id, "124")

    def test_validation_keeps_the_standing_git_configuration_clean(self) -> None:
        push_origin = f"ssh://git@{PUSH_REPO}.git"
        _ = self.git("remote", "set-url", "--push", "origin", push_origin)
        self.fixed_commit_validation()
        original = self.git("config", "--local", "--list").splitlines()
        result = self.run_ci("ci", "start", "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        expected = [line for line in original if not line.startswith(("core.bare=", "core.worktree="))]
        expected.append("extensions.worktreeconfig=true")
        self.assertCountEqual(self.git("config", "--local", "--list").splitlines(), expected)
        observed = self.validation_observation()
        checkout = Path(observed["directory"])
        self.assertEqual(observed["origin"], str(self.origin))
        self.assertEqual(observed["push_origin"], push_origin)
        self.assertTrue(checkout.exists())
        self.assertEqual(build_folders.build_folder_state(checkout), "free")
        before = observed["local_config"]
        self.assertIn(str(self.origin), before)
        config = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "config"))
        self.assertEqual(before, config.read_text())
        result = self.run_ci("ci", "start", "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        current = self.validation_observation()
        self.assertEqual(current["directory"], observed["directory"])
        self.assertTrue(Path(current["directory"]).exists())
        self.assertEqual(build_folders.build_folder_state(Path(current["directory"])), "free")
        self.assertEqual(current["local_config"], before)
        self.assertEqual(current["cache"], observed["cache"])

    def test_collect_accepts_green_ci_on_the_published_validation_fix(self) -> None:
        self.fixed_commit_validation(fix_commit=True)
        _ = self.start_point()
        fixed = self.validation_observation()["validated"]

        result = self.collect_point()

        self.assert_step(result, "ci collect", True)
        self.assertEqual(result.stdout.splitlines()[-1], f"--ci-green {fixed}")
        self.assertEqual(json.loads((self.state / "ci_points.json").read_text()),
                         {"count": 0, "tip": fixed})
        self.assertEqual(self.git("rev-parse", "production"), fixed)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), fixed)

    def test_rerun_after_a_pushed_fix_with_no_handoff_reuses_the_fix_commit(self) -> None:
        initial = self.git("rev-parse", "HEAD")
        self.fixed_commit_validation(fix_commit=True)
        _ = (self.stub_state / "fail-handoff").touch()

        first = self.run_ci("ci", "start", "--state-dir", str(self.state))

        self.assert_step(first, "ci start", False)
        self.assertIn("validation did not provide a CI run", first.stdout)
        fixed = self.validation_observation()["validated"]
        self.assertNotEqual(fixed, initial)
        self.assertEqual(self.git("rev-parse", "production"), fixed)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), fixed)
        self.assertFalse((self.state / "ci_run.json").exists())
        self.assertTrue(self.validation_observation()["slot_git"])
        self.assertTrue(Path(self.validation_observation()["directory"]).exists())
        self.assertEqual(build_folders.build_folder_state(Path(self.validation_observation()["directory"])), "free")
        self.assertTrue(Path(self.validation_observation()["cache"]).is_dir())

        result = self.start_point()

        attempts = [cast(ValidationObservation, json.loads(line)) for line in
                    (self.stub_state / "validation-attempts.jsonl").read_text().splitlines()]
        self.assertEqual([(attempt["initial"], attempt["validated"]) for attempt in attempts],
                         [(initial, fixed)])
        self.assertEqual(self.git("rev-list", f"{initial}..production").splitlines(), [fixed])
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), fixed)
        self.assertEqual((self.stub_state / "pushes").read_text().splitlines(),
                         [f"refs/heads/production {initial} {fixed}"])
        self.assertIn(f"validation: ok — validated {fixed}; no push; following {fixed}", result.stdout)
        self.assertEqual(ci_points.read_run(self.state).tip, fixed)
        self.assertTrue(any("--commit" in call and fixed in call for call in self.calls("gh")))
        self.assertTrue(all(attempt["slot_git"] for attempt in attempts))
        self.assertTrue(all(Path(attempt["directory"]).exists() for attempt in attempts))
        self.assertEqual({build_folders.build_folder_state(Path(attempt["directory"])) for attempt in attempts}, {"free"})
        self.assertEqual(len({attempt["directory"] for attempt in attempts}), 1)
        self.assertEqual(len({attempt["cache"] for attempt in attempts}), 1)
        self.assertTrue(Path(attempts[0]["cache"]).is_dir())

        validation = self.stub_state / "validation-attempts.jsonl"
        with self.subTest(trigger="push"):
            self.write(self.stub_state / "fail-handoff", "fail\n")
            _ = self.git("commit", "--allow-empty", "-m", "A new merge tip for push")
            tip = self.git("rev-parse", "HEAD")
            self.fixed_commit_validation()
            before = len(self.calls("gh"))
            attempts_before = validation.read_text().splitlines()

            failed = self.run_ci("ci", "start", "--state-dir", str(self.state))

            self.assert_step(failed, "ci start", False)
            self.assertIn("validation did not provide a CI run", failed.stdout)
            self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tip)
            saved_attempts = validation.read_text().splitlines()
            self.assertEqual(len(saved_attempts), len(attempts_before) + 1)

            retried = self.start_point()

            self.assertEqual(validation.read_text().splitlines(), saved_attempts)
            self.assertIn(f"validated {tip}; no push; following {tip}", retried.stdout)
            self.assertEqual(ci_points.read_run(self.state).tip, tip)
            follow = [call for call in self.calls("gh")[before:] if "--commit" in call]
            self.assertEqual(len(follow), 2)
            self.assertTrue(all(tip in call for call in follow))

        workflow = ".github/workflows/ci.yml"
        self.write(self.checkout / workflow, workflow_source("workflow_dispatch"))
        _ = self.git("add", workflow)
        self.write(self.bin / "sleep", "#!/bin/sh\nexit 0\n")
        (self.bin / "sleep").chmod(0o755)
        older = "2026-10-29T00:00:00Z"
        newer = "2026-10-30T00:00:00Z"
        success = (120, "completed", "success", older)
        failure = (122, "completed", "failure", newer)
        cases = (
            ("newer unfinished", (success, (121, "queued", "", newer),
                                  (122, "in_progress", "", newer), (123, "queued", "", older)), "122", 0),
            ("reused success", ((121, "completed", "failure", older),
                                (120, "completed", "success", newer)), "120", 0),
            ("failed", (failure, success), "124", 1),
            ("cancelled", (success, (121, "completed", "cancelled", older)), "124", 1),
            ("deleted", (success,), "124", 1),
            ("delayed visibility", (success, failure), "124", 1),
            ("other branch", (success,), "124", 1),
            ("wrong head", (success,), "124", 1),
        )
        for case, listed_runs, expected_id, expected_dispatches in cases:
            with self.subTest(trigger="workflow_dispatch", case=case):
                _ = self.git("commit", "--allow-empty", "-m", f"A new merge tip for {case}")
                tip = self.git("rev-parse", "HEAD")
                attempts_before = validation.read_text().splitlines()
                records: list[dict[str, object]] = [
                    {"databaseId": run_id, "status": status, "conclusion": conclusion,
                     "createdAt": created_at, "headSha": tip, "workflow": "ci.yml",
                     "headBranch": "release" if case == "other branch" else "production"}
                    for run_id, status, conclusion, created_at in listed_runs
                ]
                if case == "wrong head":
                    records[0].update(headSha="wrong-head", querySha=tip)
                listings = self.stub_state / "dispatch-runs.json"
                self.write(listings, json.dumps(records))
                if case == "deleted":
                    _ = self.start_point()
                    self.assertEqual(ci_points.read_run(self.state).run_id, "120")
                    self.write(listings, "[]\n")
                if case == "delayed visibility":
                    self.write(self.stub_state / "delay-dispatch", "delay the first listing\n")
                before = len(self.calls("gh"))

                _ = self.start_point()

                self.assertEqual(ci_points.read_run(self.state).run_id, expected_id)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), tip)
                saved_attempts = validation.read_text().splitlines()
                self.assertEqual(len(saved_attempts), len(attempts_before) + 1)
                if case == "delayed visibility":
                    listings_before_retry = [call for call in self.calls("gh")[before:] if "--commit" in call]
                    self.assertEqual(len(listings_before_retry), 3)

                retried = self.start_point()

                self.assertEqual(validation.read_text().splitlines(), saved_attempts)
                self.assertIn(f"validated {tip}; no push; following {tip}", retried.stdout)
                run = ci_points.read_run(self.state)
                self.assertEqual(run.tip, tip)
                self.assertEqual(run.run_id, expected_id)
                calls = self.calls("gh")[before:]
                follow = [call for call in calls if "--commit" in call]
                self.assertTrue(all(tip in call for call in follow))
                dispatches = [call for call in calls if call[:2] == ["workflow", "run"]]
                dispatch = ["workflow", "run", "--repo", PUSH_REPO, "--ref", "production", "--", "ci.yml"]
                self.assertEqual(dispatches, [dispatch] * expected_dispatches)

    def test_retry_after_a_failed_push_publishes_the_existing_fix_without_a_sibling_commit(self) -> None:
        initial = self.git("rev-parse", "HEAD")
        self.fixed_commit_validation(fix_commit=True)
        reject = self.origin / "hooks/pre-receive"
        self.write(reject, '#!/bin/sh\nprintf "simulated push failure\\n" >&2\nexit 1\n')
        reject.chmod(0o755)

        first = self.run_ci("ci", "start", "--state-dir", str(self.state))

        self.assert_step(first, "validation", False)
        self.assertIn("simulated push failure", first.stdout)
        fixed = self.validation_observation()["validated"]
        self.assertNotEqual(fixed, initial)
        self.assertEqual(self.git("rev-parse", "production"), fixed)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), initial)
        self.assertFalse((self.stub_state / "pushes").exists())
        self.assertFalse((self.state / "ci_run.json").exists())
        self.assertEqual([call[0] for call in self.calls("gh")], ["api"])
        self.assertTrue(self.validation_observation()["slot_git"])
        self.assertTrue(Path(self.validation_observation()["directory"]).exists())
        self.assertEqual(build_folders.build_folder_state(Path(self.validation_observation()["directory"])), "free")
        self.assertTrue(Path(self.validation_observation()["cache"]).is_dir())
        reject.unlink()

        result = self.start_point()

        attempts = [cast(ValidationObservation, json.loads(line)) for line in
                    (self.stub_state / "validation-attempts.jsonl").read_text().splitlines()]
        self.assertEqual([(attempt["initial"], attempt["validated"]) for attempt in attempts],
                         [(initial, fixed)])
        self.assertEqual(self.git("rev-list", f"{initial}..production").splitlines(), [fixed])
        self.assertEqual(self.git("rev-parse", "production"), fixed)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), fixed)
        self.assertEqual((self.stub_state / "pushes").read_text().splitlines(),
                         [f"refs/heads/production {initial} {fixed}"])
        self.assertIn(f"validation: ok — validated {fixed}; fast-forward push to origin/production",
                      result.stdout)
        self.assertEqual(ci_points.read_run(self.state).tip, fixed)
        self.assertTrue(any("--commit" in call and fixed in call for call in self.calls("gh")))
        self.assertTrue(all(attempt["slot_git"] for attempt in attempts))
        self.assertTrue(all(Path(attempt["directory"]).exists() for attempt in attempts))
        self.assertEqual({build_folders.build_folder_state(Path(attempt["directory"])) for attempt in attempts}, {"free"})
        self.assertEqual(len({attempt["directory"] for attempt in attempts}), 1)
        self.assertEqual(len({attempt["cache"] for attempt in attempts}), 1)
        self.assertTrue(Path(attempts[0]["cache"]).is_dir())

    def test_a_later_merge_push_fast_forwards_from_the_published_ci_fix(self) -> None:
        initial = self.git("rev-parse", "HEAD")
        self.fixed_commit_validation(fix_commit=True)
        _ = self.start_point()
        fixed = self.validation_observation()["validated"]
        self.assertEqual(self.git("rev-parse", "production"), fixed)

        merged = self.merge(1)

        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), merged)
        self.assertEqual(self.git("merge-base", fixed, merged), fixed)
        self.assertEqual((self.checkout / "README.md").read_text(), "validation fix\n")
        self.assertEqual((self.stub_state / "pushes").read_text().splitlines(),
                         [f"refs/heads/production {initial} {fixed}",
                          f"refs/heads/production {fixed} {merged}"])

    def test_a_merge_landing_while_ci_publish_waits_for_the_lock_is_preserved(self) -> None:
        initial = self.git("rev-parse", "HEAD")
        self.fixed_commit_validation(fix_commit=True)
        with merge_lock(self.checkout, "example"):
            _ = self.git("fetch", "origin", "main")
            fetch_head = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD"))
            merge_fetch = fetch_head.read_bytes()
            process = subprocess.Popen(
                [sys.executable, str(SCRIPT), "ci", "start", "--production", "example",
                 "--state-dir", str(self.state)],
                cwd=self.checkout, env=self.env, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
            )
            self.assertIsNotNone(process.stdout)
            assert process.stdout is not None
            output = process.stdout
            try:
                descriptor = output.fileno()
                readable, _, _ = select.select([descriptor], [], [], 300)
                self.assertEqual(readable, [descriptor], "CI publish never reached the merge lock")
                waiting = cast(str, output.readline())
                self.assertTrue(waiting.startswith("merge lock: waiting —"), waiting)
                self.assertIsNone(process.poll(), "CI publish did not wait for the held merge lock")
                observed = self.validation_observation()
                self.assertNotEqual(observed["validated"], initial)
                self.assertEqual(self.git("rev-parse", "production"), initial)
                self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), initial)
                self.assertFalse((self.stub_state / "pushes").exists())
                self.assertEqual(fetch_head.read_bytes(), merge_fetch)
                merged = self.merge(1)
            except BaseException:
                if process.poll() is None:
                    process.kill()
                _ = process.communicate(timeout=300)
                raise
        try:
            stdout, stderr = process.communicate(timeout=300)
        finally:
            if process.poll() is None:
                process.kill()
                _ = process.communicate(timeout=300)

        self.assertEqual(process.returncode, 2, waiting + stdout + stderr)
        self.assertIn("merge branch moved during validation", stdout)
        self.assertEqual(self.git("rev-parse", "production"), merged)
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), merged)
        self.assertEqual(self.git("merge-base", initial, merged), initial)
        self.assertEqual((self.checkout / "README.md").read_text(), "base\n")
        self.assertEqual((self.stub_state / "pushes").read_text().splitlines(),
                         [f"refs/heads/production {initial} {merged}"])
        self.assertFalse((self.state / "ci_run.json").exists())
        self.assertTrue(observed["slot_git"])
        self.assertTrue(Path(observed["directory"]).exists())
        self.assertEqual(build_folders.build_folder_state(Path(observed["directory"])), "free")
        self.assertTrue(Path(observed["cache"]).is_dir())

    def test_a_validation_fix_cannot_overwrite_a_branch_that_moves_during_validation(self) -> None:
        initial = self.git("rev-parse", "HEAD")
        self.fixed_commit_validation(move_branch=True, fix_commit=True)

        result = self.run_ci("ci", "start", "--state-dir", str(self.state))

        self.assert_step(result, "validation", False)
        self.assertIn("merge branch moved during validation", result.stdout)
        observed = self.validation_observation()
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), observed["remote_tip"])
        self.assertNotEqual(observed["remote_tip"], observed["validated"])
        self.assertEqual((self.stub_state / "pushes").read_text().splitlines(),
                         [f"refs/heads/production {initial} {observed['remote_tip']}"])
        self.assertFalse((self.state / "ci_run.json").exists())
        self.assertTrue(observed["slot_git"])
        self.assertTrue(Path(observed["directory"]).exists())
        self.assertEqual(build_folders.build_folder_state(Path(observed["directory"])), "free")
        self.assertTrue(Path(observed["cache"]).is_dir())

    def test_validation_uses_a_private_copy_and_leaves_the_production_checkout_unchanged(self) -> None:
        initial = self.git("rev-parse", "HEAD")
        before_status = self.git("status", "--porcelain")
        before_readme = (self.checkout / "README.md").read_bytes()
        self.fixed_commit_validation()

        _ = self.start_point()

        observed = self.validation_observation()
        self.assertNotEqual(Path(observed["directory"]), self.checkout)
        self.assertEqual(observed["initial"], initial)
        self.assertEqual(observed["origin"], str(self.origin))
        self.assertEqual(Path(observed["cargo_target"]), Path(observed["directory"]) / "target")
        self.assertEqual(self.git("rev-parse", "HEAD"), initial)
        self.assertEqual(self.git("status", "--porcelain"), before_status)
        self.assertEqual((self.checkout / "README.md").read_bytes(), before_readme)
        self.assertFalse((self.stub_state / "pushes").exists())
        self.assertTrue(observed["slot_git"])
        self.assertTrue(Path(observed["directory"]).exists())
        self.assertEqual(build_folders.build_folder_state(Path(observed["directory"])), "free")
        self.assertTrue(Path(observed["cache"]).is_dir())

    def test_a_failed_validation_keeps_its_cache_without_pushing(self) -> None:
        initial = self.git("rev-parse", "HEAD")
        self.fixed_commit_validation(fail=True)

        result = self.run_ci("ci", "start", "--state-dir", str(self.state))

        self.assert_step(result, "validation", False)
        self.assertEqual(
            result.stdout,
            f"validation: failed — exit 7, no step named; log {self.state / 'ci_validation.log'}\n",
        )
        self.assertEqual((self.state / "ci_validation.log").read_text(),
                         "=== STEP: validation ===\nFAILED: fixed-commit validation\n")
        observed = self.validation_observation()
        self.assertTrue(observed["slot_git"])
        self.assertTrue(Path(observed["directory"]).exists())
        self.assertEqual(build_folders.build_folder_state(Path(observed["directory"])), "free")
        self.assertTrue(Path(observed["cache"]).is_dir())
        self.assertEqual(self.git("rev-parse", "production", cwd=self.origin), initial)
        self.assertEqual(self.git("rev-parse", "HEAD"), initial)
        self.assertFalse((self.stub_state / "pushes").exists())
        self.assertFalse((self.state / "ci_run.json").exists())

    def merge(self, number: int, *, shrink: bool = False, unit: str = "alpha") -> str:
        branch = f"unit-{number}{'-shrink' if shrink else ''}"
        _ = self.git("switch", "-c", branch)
        self.write(self.checkout / f"{branch}.txt", branch + "\n")
        _ = self.git("add", f"{branch}.txt")
        _ = self.git("commit", "-m", f"work {branch}")
        unit_tip = self.git("rev-parse", "HEAD")
        if not shrink:
            path = self.root / "history/runs/unit.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as output:
                _ = output.write(json.dumps({"schema_version": 1, "event_type": "checkpoint",
                    "working_dir": str(self.checkout), "checkpoint_commit": unit_tip,
                    "phase_id": str(number), "timestamp_epoch": number}) + "\n")
        _ = self.git("switch", "production")
        subject = f"Merge {unit} phase {number}{' shrink' if shrink else ''} ({unit_tip[:7]}) into production"
        _ = self.git("merge", "--no-ff", "-m", subject, branch)
        _ = self.git("push", "origin", "production")
        return self.git("rev-parse", "HEAD")

    def assert_step(self, result: subprocess.CompletedProcess[str], step: str, ok: bool) -> None:
        self.assertEqual(result.returncode, 0 if ok else 2, result.stdout + result.stderr)
        self.assertIn(f"{step}: {'ok' if ok else 'failed'} — ", result.stdout)

    def start_point(self) -> subprocess.CompletedProcess[str]:
        result = self.run_ci("ci", "start", "--state-dir", str(self.state))
        self.assert_step(result, "ci start", True)
        return result

    def collect_point(self) -> subprocess.CompletedProcess[str]:
        return self.run_ci("ci", "collect", "--state-dir", str(self.state))

    def test_due_counts_code_merges_across_restarts_and_ignores_shrink(self) -> None:
        for number in range(1, 5):
            _ = self.merge(number)
        fourth = self.run_ci("due", "--state-dir", str(self.state))
        self.assert_step(fourth, "due", True)
        self.assertIn("4 of 5 code merges", fourth.stdout)
        _ = self.merge(40, shrink=True)
        shrink = self.run_ci("due", "--state-dir", str(self.state))
        self.assert_step(shrink, "due", True)
        self.assertIn("4 of 5 code merges", shrink.stdout)
        _ = self.merge(5)
        for _ in range(2):
            fifth = self.run_ci("due", "--state-dir", str(self.state))
            self.assert_step(fifth, "due", True)
            self.assertIn("CI point due", fifth.stdout)
        _ = self.merge(6)
        sixth = self.run_ci("due", "--state-dir", str(self.state))
        self.assert_step(sixth, "due", True)
        self.assertIn("CI point due", sixth.stdout)

    def test_a_lower_checkpoint_count_starts_a_new_ci_interval(self) -> None:
        _ = self.merge(1)
        self.write(self.state / "ci_points.json", json.dumps({"count": 50, "tip": self.git("rev-parse", "HEAD")}))
        result = self.run_ci("due", "--state-dir", str(self.state))
        self.assert_step(result, "due", True)
        self.assertIn("CI point due", result.stdout)
        self.ci_result(self.git("rev-parse", "HEAD"))
        _ = self.start_point()
        self.assert_step(self.collect_point(), "ci collect", True)
        record = cast(dict[str, object], json.loads((self.state / "ci_points.json").read_text()))
        self.assertEqual(record["count"], 1)
        after = self.run_ci("due", "--state-dir", str(self.state))
        self.assert_step(after, "due", True)
        self.assertIn("0 of 5 code merges", after.stdout)

    def test_no_ci_skips_due_start_and_collect_without_side_effects(self) -> None:
        for args, step in (("due", "due"), ("ci start", "ci start"), ("ci collect", "ci collect")):
            with self.subTest(command=args):
                result = self.run_ci(*args.split(), "--state-dir", str(self.state), "--no-ci")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.strip(), f"{step}: ok — skipped: no CI")
        self.assertFalse((self.state / "ci_points.json").exists())
        self.assertFalse((self.state / "ci_run.json").exists())
        self.assertFalse((self.stub_state / "validate-calls").exists())
        self.assertEqual(self.calls("gh"), [])

    def test_showrunner_uses_one_ci_point_state_directory(self) -> None:
        root = Path(__file__).resolve().parents[2]
        produce = (root / "commands/showrunner/produce.md").read_text(encoding="utf-8")
        state_list = produce.split("State:\n\n", 1)[1].split("\n\n", 1)[0]
        self.assertRegex(state_list, r"`WAITING_STATE_DIR`\s+—\s+`<STATE_DIR>/waiting_state`")
        calls = cast(list[tuple[str, str]], re.findall(
            r"ci_points\.py\s+(due|ci start|ci collect)\b([^`]*)`",
            produce, flags=re.DOTALL))
        self.assertCountEqual([command for command, _ in calls], ["due", "ci start", "ci collect"])
        for command, body in calls:
            with self.subTest(command=command):
                self.assertRegex(body, r"--state-dir\s+WAITING_STATE_DIR\b")
                self.assertNotRegex(body, r"--state-dir\s+SCRATCH\b")

    def test_ci_start_passes_cancel_prior_only_when_requested(self) -> None:
        tip = self.git("rev-parse", "HEAD")
        flagged = self.run_ci("ci", "start", "--state-dir", str(self.state), "--cancel-prior")
        self.assert_step(flagged, "ci start", True)
        calls = (self.stub_state / "validate-calls").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 1)
        publication = (self.stub_state / "publish-calls").read_text().splitlines()
        self.assertEqual(publication, [f"true|--publish-only {tip}",
                                       f"true|--follow-published {tip} contained ci.yml push"])
        plain = self.start_point()
        self.assert_step(plain, "ci start", True)
        self.assertEqual((self.stub_state / "validate-calls").read_text(encoding="utf-8").splitlines(), calls)
        publication += [f"false|--publish-only {tip}",
                        f"false|--follow-published {tip} contained ci.yml push"]
        self.assertEqual((self.stub_state / "publish-calls").read_text().splitlines(), publication)
        skipped = self.run_ci("ci", "start", "--state-dir", str(self.state), "--no-ci", "--cancel-prior")
        self.assertEqual(skipped.returncode, 0, skipped.stdout + skipped.stderr)
        self.assertEqual(skipped.stdout.strip(), "ci start: ok — skipped: no CI")
        self.assertEqual((self.stub_state / "validate-calls").read_text().splitlines(), calls)
        self.assertEqual((self.stub_state / "publish-calls").read_text().splitlines(), publication)

    def test_validation_failure_names_the_failed_check_when_stderr_only_reports_memory_waits(self) -> None:
        validate = self.bin / "validate_and_push.sh"
        self.write(validate, "\n".join((
            "#!/bin/sh",
            "printf '!!! VALIDATION FAILED at step: earlier attempt !!!\\n'",
            "i=1",
            'while [ "$i" -le 25 ]; do',
            '    printf "waiting for memory: %s GiB available\\n" "$i" >&2',
            "    i=$((i+1))",
            "done",
            "printf 'Killed: cargo nextest\\n!!! VALIDATION FAILED at step: nextest !!!\\n'",
            "exit 7",
            "",
        )))
        self.env["CI_POINTS_VALIDATE_SCRIPT"] = str(validate)

        result = self.run_ci("ci", "start", "--state-dir", str(self.state))

        self.assert_step(result, "validation", False)
        validation_log = self.state / "ci_validation.log"
        self.assertEqual(result.stdout.strip(),
                         f"validation: failed — step nextest failed; log {validation_log}")
        self.assertNotIn("waiting for memory", result.stdout)
        self.assertEqual(validation_log.read_text().splitlines(), [
            "!!! VALIDATION FAILED at step: earlier attempt !!!",
            *(f"waiting for memory: {available} GiB available" for available in range(1, 26)),
            "Killed: cargo nextest",
            "!!! VALIDATION FAILED at step: nextest !!!",
        ])
        self.assertEqual(result.stderr, "")
        self.assertFalse((self.state / "ci_run.json").exists())
        self.assertEqual(list(self.state.glob("ci-point-*")), [])

    def test_validation_failure_with_invalid_bytes_still_names_step_and_log(self) -> None:
        validate = self.bin / "validate_and_push.sh"
        self.write(validate, "\n".join((
            "#!/bin/sh",
            "printf '\\377\\n' >&2",
            "printf '!!! VALIDATION FAILED at step: nextest !!!\\n'",
            "printf '\\377\\n'",
            "exit 7",
            "",
        )))
        self.env["CI_POINTS_VALIDATE_SCRIPT"] = str(validate)

        result = self.run_ci("ci", "start", "--state-dir", str(self.state))

        self.assert_step(result, "validation", False)
        validation_log = self.state / "ci_validation.log"
        self.assertEqual(result.stdout.strip(),
                         f"validation: failed — step nextest failed; log {validation_log}")
        self.assertEqual(validation_log.read_bytes(),
                         b"\xff\n!!! VALIDATION FAILED at step: nextest !!!\n\xff\n")
        self.assertEqual(result.stderr, "")
        self.assertFalse((self.state / "ci_run.json").exists())
        self.assertEqual(list(self.state.glob("ci-point-*")), [])

    def test_validation_failure_without_a_marker_names_exit_and_log(self) -> None:
        validate = self.bin / "validate_and_push.sh"
        self.write(validate, "#!/bin/sh\nexit 9\n")
        self.env["CI_POINTS_VALIDATE_SCRIPT"] = str(validate)

        result = self.run_ci("ci", "start", "--state-dir", str(self.state))

        self.assert_step(result, "validation", False)
        validation_log = self.state / "ci_validation.log"
        self.assertEqual(result.stdout.strip(),
                         f"validation: failed — exit 9, no step named; log {validation_log}")
        self.assertEqual(validation_log.read_bytes(), b"")
        self.assertFalse((self.state / "ci_run.json").exists())
        self.assertEqual(list(self.state.glob("ci-point-*")), [])

    def test_passing_validation_replaces_and_keeps_its_log_after_copy_removal(self) -> None:
        validation_log = self.state / "ci_validation.log"
        self.write(validation_log, "previous failure\n")
        validate = self.bin / "validate_and_push.sh"
        self.write(validate, "#!/bin/sh\nprintf 'check started\\n' >&2\nprintf 'check passed\\n'\n")
        self.env["CI_POINTS_VALIDATE_SCRIPT"] = str(validate)

        _ = self.start_point()

        self.assertEqual(validation_log.read_text(), "check started\ncheck passed\n")
        self.assertEqual(list(self.state.glob("ci-point-*")), [])
        self.assertEqual(ci_points.read_run(self.state).tip, self.git("rev-parse", "HEAD"))

    def test_validation_log_open_failure_is_reported_as_validation(self) -> None:
        validation_log = self.state / "ci_validation.log"
        validation_log.mkdir()

        result = self.run_ci("ci", "start", "--state-dir", str(self.state))

        self.assert_step(result, "validation", False)
        self.assertIn(str(validation_log), result.stdout)
        self.assertFalse((self.stub_state / "validate-calls").exists())
        self.assertFalse((self.state / "ci_run.json").exists())
        self.assertEqual(list(self.state.glob("ci-point-*")), [])

    def test_collect_records_green_tip_and_resets_five_merge_interval(self) -> None:
        for number in range(1, 5):
            _ = self.merge(number)
        tip = self.merge(5)
        self.ci_result(tip)
        _ = self.start_point()
        collected = self.collect_point()
        self.assert_step(collected, "ci collect", True)
        self.assertEqual(collected.stdout.splitlines()[-1], f"--ci-green {tip}")
        self.assertEqual(json.loads((self.state / "ci_points.json").read_text()),
                         {"count": 5, "tip": tip})
        self.assertTrue(any(call[:2] == ["run", "watch"] for call in self.calls("gh")),
                        self.calls("gh"))
        recorded = self.run_ci("due", "--state-dir", str(self.state))
        self.assert_step(recorded, "due", True)
        self.assertIn("0 of 5 code merges", recorded.stdout)
        _ = self.merge(6)
        one_after = self.run_ci("due", "--state-dir", str(self.state))
        self.assertIn("1 of 5 code merges", one_after.stdout)
        _ = self.merge(60, shrink=True)
        after_shrink = self.run_ci("due", "--state-dir", str(self.state))
        self.assertIn("1 of 5 code merges", after_shrink.stdout)
        for number in range(7, 10):
            _ = self.merge(number)
        fourth_after = self.run_ci("due", "--state-dir", str(self.state))
        self.assert_step(fourth_after, "due", True)
        self.assertIn("4 of 5 code merges", fourth_after.stdout)
        _ = self.merge(10)
        fifth_after = self.run_ci("due", "--state-dir", str(self.state))
        self.assert_step(fifth_after, "due", True)
        self.assertIn("CI point due", fifth_after.stdout)

    def test_collect_rejects_run_on_pre_validation_tip_and_names_rerun(self) -> None:
        old_tip = self.merge(1)
        self.ci_result(old_tip)
        _ = self.start_point()
        new_tip = self.merge(2)
        collected = self.collect_point()
        self.assert_step(collected, "ci collect", False)
        self.assertIn("CI", collected.stdout)
        self.assertIn(old_tip, collected.stdout)
        self.assertIn(new_tip, collected.stdout)
        self.assertNotIn("--ci-green", collected.stdout)
        self.assertFalse((self.state / "ci_points.json").exists())

    def test_collect_records_code_merges_at_tested_tip_before_wait(self) -> None:
        for number in range(1, 5):
            _ = self.merge(number)
        tip = self.merge(5)
        self.ci_result(tip)
        _ = self.start_point()
        hook = self.stub_state / "merge-during-watch.py"
        self.write(hook, textwrap.dedent('''\
            import json, os, subprocess
            from pathlib import Path

            def git(*args: str) -> str:
                result = subprocess.run(["git", *args], check=True, capture_output=True, text=True)
                return result.stdout.strip()

            git("switch", "-c", "unit-6")
            git("commit", "--allow-empty", "-m", "work unit-6")
            unit_tip = git("rev-parse", "HEAD")
            with (Path(os.environ["UNIT_HISTORY_DIR"]) / "runs/unit.jsonl").open("a") as output:
                output.write(json.dumps({"schema_version": 1, "event_type": "checkpoint",
                    "working_dir": str(Path.cwd()), "checkpoint_commit": unit_tip,
                    "phase_id": "6", "timestamp_epoch": 6}) + "\\n")
            git("switch", "production")
            git("merge", "--no-ff", "-m", f"Merge alpha phase 6 ({unit_tip[:7]}) into production", "unit-6")
            git("push", "origin", "production")
            '''))
        self.env["CI_POINTS_TEST_WATCH_HOOK"] = str(hook)
        collected = self.collect_point()
        self.assert_step(collected, "ci collect", True)
        self.assertEqual(collected.stdout.splitlines()[-1], f"--ci-green {tip}")
        self.assertEqual(json.loads((self.state / "ci_points.json").read_text()),
                         {"count": 5, "tip": tip})
        due = self.run_ci("due", "--state-dir", str(self.state))
        self.assert_step(due, "due", True)
        self.assertIn("1 of 5 code merges", due.stdout)

    def test_collect_rejects_missing_or_empty_head_commit(self) -> None:
        tip = self.merge(1)
        self.ci_result(tip)
        _ = self.start_point()
        path = self.stub_state / "ci-result.json"
        for head in (None, ""):
            with self.subTest(head=head):
                record = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
                if head is None:
                    del record["headSha"]
                else:
                    record["headSha"] = head
                self.write(path, json.dumps(record))
                collected = self.collect_point()
                self.assert_step(collected, "ci collect", False)
                self.assertIn(f"rerun CI on {tip}", collected.stdout)
                self.assertNotIn("--ci-green", collected.stdout)
                self.assertFalse((self.state / "ci_points.json").exists())

    def cargo_liner_state(self) -> Path:
        """Move the production branch to a cargo-liner production and return its state directory."""
        from scripts.agents.remote import local_machine
        from scripts.production import showrunners, staff
        from scripts.production.staff_test_support import fixture_member, isolated_staff_file

        tip = self.git("rev-parse", "production")
        _ = self.git("switch", "main")
        integration = self.root / "integration"
        _ = self.git("worktree", "add", str(integration), "production")
        legacy = integration / self.doc.name
        self.write(legacy, self.doc.read_text(encoding="utf-8"))
        document = self.checkout / "docs/plans/cargo-liner-production-live.md"
        self.write(document, legacy.read_text(encoding="utf-8") + f"- **Merge checkout:** `{integration}`\n")
        with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
            owner = showrunners.owner_for("example")
            _ = staff.set_doc(owner.id, staff.LiveDoc(local_machine(), legacy))
            _ = fixture_member("showrunner", name="cargo-liner", doc=staff.LiveDoc(local_machine(), document))
        cargo_state = self.state / "cargo-liner"
        self.write(cargo_state / "ci_run.json", json.dumps({"repo": "github.com/example/cargo-liner", "run_id": "123", "tip": tip}))
        return cargo_state

    def test_collect_checks_required_jobs_on_the_production_tip(self) -> None:
        tip = self.merge(1)
        self.ci_result(tip)
        _ = self.start_point()
        cargo_state = self.cargo_liner_state()
        for production, conclusion, status, test_suite, skipped, expected in (
            ("example", "failure", "completed", "failure", "", "Test Suite"),
            ("example", "", "in_progress", "", "", "CI"),
            ("cargo-liner", "success", "completed", "skipped", "Format Check", "Format Check"),
            ("cargo-liner", "success", "completed", "skipped", "", ""),
        ):
            with self.subTest(production=production, conclusion=conclusion, status=status, skipped=skipped):
                state = self.state if production == "example" else cargo_state
                if production == "example":
                    self.ci_result(tip, conclusion=conclusion, status=status, test_suite=test_suite)
                else:
                    required = ("Detect Changes", "Format Check", "Taplo Check", "Clippy", "Mend Check")
                    conditional = ("Build Check", "Test Suite", "cargo-mend Build Check", "cargo-mend Test Suite",
                                   "Stable Without Bootstrap", "macOS cargo-tile", "Windows Build Check")
                    jobs = [{"name": name, "conclusion": "skipped" if name == skipped or name in conditional else "success",
                             "status": status} for name in (*required, *conditional)]
                    self.write(self.stub_state / "ci-result.json", json.dumps({
                        "databaseId": 123, "headSha": tip, "status": status, "conclusion": conclusion, "jobs": jobs,
                    }))
                collected = self.run_ci("ci", "collect", "--state-dir", str(state), production=production)
                self.assert_step(collected, "ci collect", not expected)
                if expected:
                    self.assertIn(expected, collected.stdout)
                    self.assertIn(tip, collected.stdout)
                    self.assertNotIn("--ci-green", collected.stdout)
                    self.assertFalse((state / "ci_points.json").exists())
                else:
                    self.assertEqual(collected.stdout.splitlines()[-1], f"--ci-green {tip}")
                    self.assertNotEqual(self.git("rev-parse", "HEAD"), tip)
                    self.assertEqual(ci_points.ci_record(state), ci_points.CiRecord(0, tip, "cargo-liner"))

    def collect_beside(self, recorded: tuple[CiJobResult, ...], other: tuple[CiJobResult, ...] = GREEN_JOBS, *,
                       status: str = "completed", conclusion: str = "failure", cargo_liner: bool = False,
                       other_status: str = "completed", other_conclusion: str = "success", workflow: int = 7,
                       later: tuple[tuple[CiJobResult, ...], ...] = (),
                       **other_fields: object) -> subprocess.CompletedProcess[str]:
        """Collect recorded run 123, in attempt 2, while run 456 and the later runs of the same commit exist."""
        tip = self.git("rev-parse", "production")
        if cargo_liner:
            state = self.cargo_liner_state()
        else:
            state = self.state
            self.write(state / "ci_run.json", json.dumps({"repo": PUSH_REPO, "run_id": "123", "tip": tip}))
        run: dict[str, object] = {"headSha": tip, "event": "push", "workflowDatabaseId": 7}
        green: dict[str, object] = {**run, "status": "completed", "conclusion": "success"}
        self.write(self.stub_state / "ci-result.json", json.dumps({
            **run, "databaseId": 123, "attempt": 2, "workflowDatabaseId": workflow, "status": status,
            "conclusion": conclusion if status == "completed" else "", "jobs": recorded}))
        self.write(self.stub_state / "other-runs.json", json.dumps([{
            **run, "databaseId": 456, "status": other_status, "conclusion": other_conclusion, "jobs": other,
            **other_fields}, *({**green, "databaseId": 457 + index, "jobs": jobs} for index, jobs in enumerate(later))]))
        return self.run_ci("ci", "collect", "--state-dir", str(state),
                           production="cargo-liner" if cargo_liner else "example")

    def gh_steps(self) -> list[str]:
        return [call[1] for call in self.calls("gh") if call[0] == "run"]

    def earlier_attempt(self, *jobs: CiJobResult) -> None:
        self.write(self.stub_state / "earlier-attempts.json",
                   json.dumps({"jobs": [{**job, "run_attempt": 1} for job in jobs]}))

    def end_during_watch(self, *jobs: CiJobResult) -> None:
        """End the recorded run without success and with these jobs during gh run watch."""
        self.write(self.stub_state / "after-watch.json",
                   json.dumps({"status": "completed", "conclusion": "failure", "jobs": jobs}))
        hook = self.stub_state / "end-during-watch.py"
        self.write(hook, textwrap.dedent('''\
            import json, os
            from pathlib import Path

            state = Path(os.environ["CI_POINTS_TEST_STATE"])
            result = json.loads((state / "ci-result.json").read_text())
            result.update(json.loads((state / "after-watch.json").read_text()))
            (state / "ci-result.json").write_text(json.dumps(result))
            '''))
        self.env["CI_POINTS_TEST_WATCH_HOOK"] = str(hook)

    def assert_accepted(self, result: subprocess.CompletedProcess[str], *texts: str, run_id: int = 456) -> None:
        self.assert_step(result, "ci collect", True)
        for text in (f"run {run_id} green on", "accepted for run 123", *texts):
            self.assertIn(text, result.stdout)
        self.assertEqual(result.stdout.splitlines()[-1], f"--ci-green {self.git('rev-parse', 'production')}")

    def assert_refused(self, result: subprocess.CompletedProcess[str], *texts: str) -> None:
        self.assert_step(result, "ci collect", False)
        for text in texts:
            self.assertIn(text, result.stdout)
        self.assertNotIn("--ci-green", result.stdout)
        self.assertEqual(list(self.state.rglob("ci_points.json")), [])

    def assert_refused_without_a_search(self, result: subprocess.CompletedProcess[str], *texts: str) -> None:
        self.assert_refused(result, *texts)
        self.assertNotIn("list", self.gh_steps())

    def test_collect_accepts_another_run_after_a_cancelled_job(self) -> None:
        self.assert_accepted(self.collect_beside(CANCELLED_JOBS), "(macOS cancelled)")
        self.assertEqual(json.loads((self.state / "ci_points.json").read_text()),
                         {"count": 0, "tip": self.git("rev-parse", "production")})
        self.assertEqual(self.gh_steps(), ["view", "list", "view"])

    def test_collect_accepts_another_run_while_the_recorded_run_is_open(self) -> None:
        recorded = replace_job(GREEN_JOBS, ci_job("macOS", ""))
        self.assert_accepted(self.collect_beside(recorded, status="queued"), "(macOS unfinished)")
        self.assertNotIn("watch", self.gh_steps())

    def test_collect_accepts_another_run_for_cargo_liner(self) -> None:
        result = self.collect_beside(CARGO_CANCELLED_JOBS, CARGO_GREEN_JOBS, cargo_liner=True)
        self.assert_accepted(result, "(macOS cargo-tile cancelled)")
        self.assertEqual(json.loads((self.state / "cargo-liner/ci_points.json").read_text()),
                         {"count": 0, "tip": self.git("rev-parse", "production"), "policy": "cargo-liner"})

    def test_collect_without_detect_changes_waits_for_the_recorded_run(self) -> None:
        self.end_during_watch(*without_job(CANCELLED_JOBS, "Detect Changes"))
        jobs = without_job(GREEN_JOBS, "Detect Changes")
        result = self.collect_beside(replace_job(jobs, ci_job("macOS", "")), jobs, status="in_progress")
        self.assert_accepted(result, "(macOS cancelled)")
        self.assertEqual(self.gh_steps(), ["view", "watch", "view", "list", "view"])

    def test_collect_waits_when_detect_changes_is_open(self) -> None:
        self.end_during_watch(*CANCELLED_JOBS)
        recorded = replace_job(GREEN_JOBS, ci_job("Detect Changes", ""), ci_job("macOS", ""))
        self.assert_accepted(self.collect_beside(recorded, status="in_progress"), "(macOS cancelled)")
        self.assertEqual(self.gh_steps(), ["view", "watch", "view", "list", "view"])

    def test_collect_accepts_another_run_when_an_earlier_failure_is_green_now(self) -> None:
        self.earlier_attempt(ci_job("Test Suite", "failure", test_step="failure"))
        self.assert_accepted(self.collect_beside(CANCELLED_JOBS), "(macOS cancelled)")

    def test_collect_accepts_the_second_run_when_the_first_is_refused(self) -> None:
        result = self.collect_beside(CANCELLED_JOBS, CANCELLED_JOBS, later=(GREEN_JOBS,))
        self.assert_accepted(result, run_id=457)

    def test_collect_makes_no_search_when_the_recorded_run_is_green(self) -> None:
        result = self.collect_beside(GREEN_JOBS, conclusion="success")
        self.assert_step(result, "ci collect", True)
        tip = self.git("rev-parse", "production")
        self.assertEqual(result.stdout.splitlines(), [
            f"ci collect: ok — run 123 green on {tip}; 0 code merges recorded", f"--ci-green {tip}"])
        self.assertEqual(self.gh_steps(), ["view", "watch", "view"])

    def test_collect_refuses_a_failed_job_of_the_recorded_run_without_a_search(self) -> None:
        recorded = replace_job(CANCELLED_JOBS, ci_job("Test Suite", "failure"))
        self.assert_refused_without_a_search(self.collect_beside(recorded), "Test Suite (attempt 2: failure)")

    def test_collect_refuses_a_timed_out_job_of_the_recorded_run_without_a_search(self) -> None:
        recorded = replace_job(GREEN_JOBS, ci_job("macOS", "timed_out"))
        self.assert_refused_without_a_search(self.collect_beside(recorded), "macOS (attempt 2: timed_out)")

    def test_collect_refuses_a_failure_in_an_earlier_attempt_of_an_open_job(self) -> None:
        self.earlier_attempt(ci_job("macOS", "failure"))
        recorded = replace_job(GREEN_JOBS, ci_job("macOS", ""))
        self.assert_refused_without_a_search(self.collect_beside(recorded, status="queued"),
                                             "macOS (attempt 1: failure)")

    def test_collect_refuses_a_failed_step_in_an_open_job(self) -> None:
        recorded = replace_job(GREEN_JOBS, ci_job("macOS", "", test_step="failure"))
        self.assert_refused_without_a_search(self.collect_beside(recorded, status="in_progress"),
                                             "macOS (attempt 2: step Run tests failure)")

    def test_collect_refuses_a_failed_step_in_a_cancelled_job(self) -> None:
        recorded = replace_job(GREEN_JOBS, ci_job("macOS", "cancelled", CANCELLED_AT, test_step="timed_out"))
        self.assert_refused_without_a_search(self.collect_beside(recorded),
                                             "macOS (attempt 2: step Run tests timed_out)")

    def test_collect_keeps_the_recorded_reason_when_the_attempts_call_fails(self) -> None:
        _ = (self.stub_state / "fail-attempts").touch()
        self.assert_refused_without_a_search(self.collect_beside(CANCELLED_JOBS), "rerun macOS on", "(cancelled)",
                                             "cannot read the attempts of run 123: ", "Could not list jobs")

    def test_collect_refuses_when_the_attempts_do_not_list_the_jobs(self) -> None:
        _ = (self.stub_state / "no-attempts").touch()
        self.assert_refused_without_a_search(self.collect_beside(CANCELLED_JOBS), "the attempts of run 123 do not list")

    def test_collect_refuses_a_recorded_run_with_no_jobs(self) -> None:
        self.assert_refused_without_a_search(self.collect_beside(()), "run 123 has no job results")

    def test_collect_refuses_a_recorded_run_with_no_workflow_id(self) -> None:
        self.assert_refused_without_a_search(self.collect_beside(CANCELLED_JOBS, workflow=0),
                                             "run 123 names no workflow")

    def test_collect_refuses_a_cargo_liner_run_with_no_detect_changes(self) -> None:
        result = self.collect_beside(without_job(CARGO_CANCELLED_JOBS, "Detect Changes"), CARGO_GREEN_JOBS,
                                     cargo_liner=True)
        self.assert_refused_without_a_search(result, "Detect Changes of run 123 is not green")

    def test_collect_refuses_when_detect_changes_is_not_green(self) -> None:
        recorded = replace_job(CANCELLED_JOBS, ci_job("Detect Changes", "cancelled"))
        self.assert_refused(self.collect_beside(recorded), "Detect Changes of run 123 is not green")

    def test_collect_refuses_when_only_the_other_run_has_detect_changes(self) -> None:
        recorded = without_job(CANCELLED_JOBS, "Detect Changes")
        self.assert_refused(self.collect_beside(recorded), "run 456: run 123 has no Detect Changes job")

    def test_collect_refuses_a_double_job_name_in_the_recorded_run(self) -> None:
        self.assert_refused(self.collect_beside((*CANCELLED_JOBS, ci_job("Docs"))),
                            "run 123 has a double job name: Docs")

    def test_collect_refuses_a_job_that_only_the_other_run_skipped(self) -> None:
        other = replace_job(GREEN_JOBS, ci_job("macOS", "skipped"))
        self.assert_refused(self.collect_beside(CANCELLED_JOBS, other), "run 456: no success for macOS (skipped)")

    def test_collect_refuses_a_skipped_job_that_the_recorded_run_does_not_list(self) -> None:
        self.assert_refused(self.collect_beside(without_job(CANCELLED_JOBS, "Docs")),
                            "run 456: no success for Docs (skipped)")

    def test_collect_refuses_a_job_that_the_other_run_does_not_list(self) -> None:
        self.assert_refused(self.collect_beside(CANCELLED_JOBS, without_job(GREEN_JOBS, "macOS")),
                            "run 456: no success for macOS (missing)")

    def test_collect_refuses_a_skip_after_a_cancelled_needed_job(self) -> None:
        recorded = replace_job(CANCELLED_JOBS, ci_job("Docs", "skipped", "2026-12-24T16:43:30Z"))
        self.assert_refused(self.collect_beside(recorded), "run 456: no success for Docs (skipped)")

    def test_collect_refuses_a_skip_in_the_second_of_a_cancelled_job(self) -> None:
        recorded = replace_job(CANCELLED_JOBS, ci_job("Docs", "skipped", CANCELLED_AT))
        self.assert_refused(self.collect_beside(recorded), "run 456: no success for Docs (skipped)")

    def test_collect_refuses_a_skip_without_an_end_time(self) -> None:
        recorded = replace_job(CANCELLED_JOBS, ci_job("Docs", "skipped", "0001-01-01T00:00:00Z"))
        self.assert_refused(self.collect_beside(recorded), "run 456: no success for Docs (skipped)")

    def test_collect_refuses_a_skip_when_a_cancelled_job_has_no_end_time(self) -> None:
        recorded = replace_job(CANCELLED_JOBS, ci_job("macOS", "cancelled", ""))
        self.assert_refused(self.collect_beside(recorded), "run 456: no success for Docs (skipped)")

    def test_collect_refuses_a_skip_after_the_earliest_of_two_cancelled_jobs(self) -> None:
        recorded = (*CANCELLED_JOBS, ci_job("Windows", "cancelled", "2026-12-24T16:20:00Z"))
        self.assert_refused(self.collect_beside(recorded, (*GREEN_JOBS, ci_job("Windows"))),
                            "run 456: no success for Docs (skipped)")

    def test_collect_refuses_a_skip_in_a_cancelled_run(self) -> None:
        self.assert_refused(self.collect_beside(CANCELLED_JOBS, conclusion="cancelled"),
                            "run 456: no success for Docs (skipped)")

    def test_collect_refuses_another_run_that_it_cannot_read(self) -> None:
        _ = (self.stub_state / "fail-view-456").touch()
        self.assert_refused(self.collect_beside(CANCELLED_JOBS), "rerun macOS on",
                            "run 456: cannot read the run: ", "Could not read the run")

    def test_collect_refuses_another_run_on_a_different_commit(self) -> None:
        self.assert_refused(self.collect_beside(CANCELLED_JOBS, headSha="f" * 40), f"run 456: ran on {'f' * 40}")

    def test_collect_refuses_another_run_that_is_not_a_push_run(self) -> None:
        self.assert_refused(self.collect_beside(CANCELLED_JOBS, event="workflow_dispatch"),
                            "run 456: event is workflow_dispatch, not push")

    def test_collect_refuses_a_run_of_another_workflow(self) -> None:
        self.assert_refused(self.collect_beside(CANCELLED_JOBS, workflowDatabaseId=8),
                            "run 456: is a run of another workflow")

    def test_collect_refuses_an_unfinished_other_run(self) -> None:
        result = self.collect_beside(CANCELLED_JOBS, other_status="in_progress")
        self.assert_refused(result, "run 456: CI: CI on", "is unfinished")

    def test_collect_refuses_another_run_that_did_not_succeed(self) -> None:
        self.assert_refused(self.collect_beside(CANCELLED_JOBS, other_conclusion="failure"), "run 456: CI: CI ran on")

    def test_collect_refuses_an_open_job_in_the_other_run(self) -> None:
        other = replace_job(GREEN_JOBS, ci_job("macOS", ""))
        self.assert_refused(self.collect_beside(CANCELLED_JOBS, other), "run 456: macOS: CI ran on", "(unfinished)")

    def test_collect_refuses_a_failed_job_in_the_other_run(self) -> None:
        other = replace_job(GREEN_JOBS, ci_job("Docs", "failure"))
        self.assert_refused(self.collect_beside(CANCELLED_JOBS, other), "run 456: Docs: CI ran on", "(failure)")

    def test_collect_refuses_a_cancelled_job_in_the_other_run(self) -> None:
        self.assert_refused(self.collect_beside(CANCELLED_JOBS, CANCELLED_JOBS), "run 456: macOS: CI ran on")

    def test_collect_refuses_a_double_job_name_in_the_other_run(self) -> None:
        self.assert_refused(self.collect_beside(CANCELLED_JOBS, (*GREEN_JOBS, ci_job("macOS"))),
                            "run 456: double job name macOS")

    def test_collect_refuses_when_both_runs_have_no_test_suite(self) -> None:
        result = self.collect_beside(without_job(CANCELLED_JOBS, "Test Suite"), without_job(GREEN_JOBS, "Test Suite"))
        self.assert_refused(result, "run 456: Test Suite: CI ran on")

    def test_collect_refuses_a_missing_cargo_liner_job_in_both_runs(self) -> None:
        result = self.collect_beside(without_job(CARGO_CANCELLED_JOBS, "Clippy"),
                                     without_job(CARGO_GREEN_JOBS, "Clippy"), cargo_liner=True)
        self.assert_refused(result, "run 456: CI: missing jobs Clippy")

    def test_collect_refuses_a_required_cargo_liner_job_that_both_runs_skipped(self) -> None:
        skipped = ci_job("Clippy", "skipped")
        result = self.collect_beside(replace_job(CARGO_CANCELLED_JOBS, skipped),
                                     replace_job(CARGO_GREEN_JOBS, skipped), cargo_liner=True)
        self.assert_refused(result, "run 456: Clippy: CI ran on")

    def test_collect_refuses_when_no_other_green_run_exists(self) -> None:
        self.write(self.stub_state / "on-search", 'echo "[]" > "$CI_POINTS_TEST_STATE/other-runs.json"\n')
        self.assert_refused(self.collect_beside(CANCELLED_JOBS), "rerun macOS on",
                            "no other complete green push run exists")

    def test_collect_keeps_the_recorded_reason_when_the_search_fails(self) -> None:
        _ = (self.stub_state / "fail-search").touch()
        self.assert_refused(self.collect_beside(CANCELLED_JOBS), "rerun macOS on", "(cancelled)",
                            "cannot list other runs: ", "Could not list runs")

    def test_collect_refuses_another_run_when_the_integration_moves(self) -> None:
        self.write(self.stub_state / "on-search", 'git update-ref refs/heads/production '
                   + '"$(git commit-tree -p production -m moved "production^{tree}")"\n')
        result = self.collect_beside(CARGO_CANCELLED_JOBS, CARGO_GREEN_JOBS, cargo_liner=True)
        self.assert_refused(result, "integration moved during collection")

    def test_collected_verdict_promotes_main_only_while_tip_matches(self) -> None:
        tip = self.merge(1)
        self.ci_result(tip)
        _ = self.start_point()
        collected = self.collect_point()
        self.assert_step(collected, "ci collect", True)
        flag, value = collected.stdout.splitlines()[-1].split()
        self.assertEqual((flag, value), ("--ci-green", tip))
        promoted = self.promote_main(flag, value, "--smoke-passed", tip)
        self.assertEqual(promoted.returncode, 0, promoted.stdout + promoted.stderr)
        self.assertIn("ci: ok", promoted.stdout)
        _ = self.merge(2)
        held = self.promote_main(flag, value, "--smoke-passed", tip)
        self.assertEqual(held.returncode, 2, held.stdout + held.stderr)
        self.assertIn("ci: held", held.stdout)

    def test_mixed_handoff_history_does_not_advance_the_ci_interval(self) -> None:
        for number in range(1, 5):
            _ = self.merge(number)
        for subject in (
            "Merge alpha hand-off (aaaaaaa) into production",
            "Merge style-child hand-off (bbbbbbb) into production",
            "Merge alpha phase 4 shrink (ccccccc) into production",
            "chore(example): rename unit alpha to renamed",
        ):
            _ = self.git("commit", "--allow-empty", "-m", subject)
        due = self.run_ci("due", "--state-dir", str(self.state))
        self.assert_step(due, "due", True)
        self.assertIn("4 of 5 code merges", due.stdout)
        self.ci_result(self.git("rev-parse", "HEAD"))
        _ = self.start_point()
        self.assert_step(self.collect_point(), "ci collect", True)
        record = cast(dict[str, object], json.loads((self.state / "ci_points.json").read_text()))
        self.assertEqual(record["count"], 4)

    def test_ci_fix_label_uses_git_order_across_unit_records(self) -> None:
        from scripts.production import staff
        from scripts.production.staff_test_support import fixture_member, isolated_staff_file

        _ = self.merge(1, unit="beta")
        _ = self.merge(2)
        other = self.root / "beta"
        with isolated_staff_file(Path(self.env["STAFF_FILE"]), self.env):
            owner = next(row for row in staff.snapshot().find(kind="showrunner") if row.name == "example")
            _ = fixture_member("unit", name="beta", parent=owner.id,
                               worktree=staff.PresentWorktree("natedev", other))
        path = self.root / "history/runs/unit.jsonl"
        events = [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()]
        events[0]["working_dir"] = str(other)
        self.write(path, "".join(json.dumps(event) + "\n" for event in events))
        _ = self.start_point()
        self.assertIn("ci(example): validation fixes after alpha phase 2",
                      (self.stub_state / "validate-calls").read_text())

    def test_ci_fix_commit_label_uses_last_unit_phase_when_a_handoff_is_newest(self) -> None:
        _ = self.merge(2)
        _ = self.git("commit", "--allow-empty", "-m", "Merge alpha hand-off (aaaaaaa) into production")
        _ = self.start_point()
        command = (self.stub_state / "validate-calls").read_text()
        self.assertIn("ci(example): validation fixes after alpha phase 2", command)
        self.assertNotIn("hand-off", command)


if __name__ == "__main__":
    _ = unittest.main()
