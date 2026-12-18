"""Delete an origin branch only at its expected commit."""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from uuid import uuid4

from scripts.lib import cancellation, git_merge_tree, merged_branch, process_group
from scripts.lib.process_failure import failure_detail
from scripts.production import production_doc, staff


@dataclass(frozen=True)
class Deleted:
    """The push deleted the expected ref."""


@dataclass(frozen=True)
class Absent:
    """The destination has no such ref."""


class RetentionCause(Enum):
    PROTECTION = "protection"
    GIT_FAILURE = "git failure"


@dataclass(frozen=True)
class Kept:
    reason: str
    cause: RetentionCause = RetentionCause.PROTECTION


@dataclass(frozen=True)
class StaleLease:
    reason: str


@dataclass(frozen=True)
class ProtectedRef:
    reason: str


def protected_ref(ref: str) -> ProtectedRef | None:
    try:
        reason = production_doc.origin_ref_protection(ref)
    except production_doc.ProductionPathsError as error:
        return ProtectedRef(str(error))
    return ProtectedRef(reason) if reason else None


def advertised_commits(output: str, ref: str) -> list[str]:
    """Read commits advertised for the exact ref name."""
    commits: list[str] = []
    for line in output.split("\n"):
        commit, _, name = line.partition("\t")
        if name == ref:
            commits.append(commit)
    return commits


def exact_tip(run: git_merge_tree.GitRunner, ref: str, origin: str = "origin") -> str:
    """Treat an advertisement of only suffix matches as an absent ref."""
    def read(*args: str) -> subprocess.CompletedProcess[str]:
        result = run(*args)
        if result.returncode == 0 and not advertised_commits(result.stdout, ref):
            return subprocess.CompletedProcess(args, 2, result.stdout, result.stderr)
        return result

    return merged_branch.origin_tip(read, ref, origin)


def fetch_without_refs(run: git_merge_tree.GitRunner, origin: str, revision: str) -> subprocess.CompletedProcess[str]:
    """Fetch objects without updating refs or FETCH_HEAD."""
    return run("-c", "fetch.bundleURI=", "fetch", "--no-tags", "--no-prune", "--no-prune-tags",
               "--no-write-fetch-head", "--refmap=", "--no-recurse-submodules", "--no-auto-gc",
               "-q", "--", origin, revision)


def _git(repository: Path, timeout: float, *args: str, stable_locale: bool = False) -> subprocess.CompletedProcess[str]:
    command = ["git", "-C", str(repository), *args]
    environment = {**os.environ, "LC_ALL": "C"} if stable_locale else None
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, env=environment, start_new_session=True, pass_fds=staff.operation_fds()) as child:
        try:
            stdout, stderr = child.communicate(timeout=timeout)
        except BaseException:
            if child.returncode is None:
                with cancellation.defer_cleanup_signals():
                    with suppress(ProcessLookupError):
                        process_group.send_process_group(child.pid, signal.SIGKILL)
                    _ = child.wait()
            raise
        return subprocess.CompletedProcess(command, child.returncode, stdout, stderr)


def _ref_is_absent(repository: Path, timeout: float, destination: str, ref: str) -> bool:
    result = _git(repository, timeout, "ls-remote", "--exit-code", "--heads", "--", destination, ref)
    return result.returncode in (0, 2) and not advertised_commits(result.stdout, ref)


def create_branch(run: git_merge_tree.GitRunner, push_url: str, ref: str,
                  commit: str) -> subprocess.CompletedProcess[str]:
    """Push a commit to a branch with a lease that requires the branch to be absent."""
    destination = f"branch-tips-origin-{uuid4().hex}"
    return run(
        "-c", f"remote.{destination}.url={push_url}", "-c", f"remote.{destination}.pushurl={push_url}",
        "-c", f"remote.{destination}.mirror=false",
        "push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no", f"--force-with-lease={ref}:",
        destination, f"{commit}:{ref}",
    )


def delete(repository: Path, destination: str, ref: str, expected: str, *,
           timeout: float = 30, expected_push_url: str = "") -> Deleted | Absent | Kept:
    """Read current staff authority just before the push. Use a lease on the expected commit."""
    result = _delete(repository, destination, ref, expected, timeout, expected_push_url, distinguish_lease=False)
    assert not isinstance(result, StaleLease)
    return result


def delete_checked(repository: Path, destination: str, ref: str, expected: str, *,
                   timeout: float = 30, expected_push_url: str = "") -> Deleted | Absent | Kept | StaleLease:
    """Report a stale lease from the push result."""
    return _delete(repository, destination, ref, expected, timeout, expected_push_url, distinguish_lease=True)


def _delete(repository: Path, destination: str, ref: str, expected: str, timeout: float,
            expected_push_url: str, *, distinguish_lease: bool) -> Deleted | Absent | Kept | StaleLease:
    try:
        if (timeout <= 0 or not ref.startswith("refs/heads/") or not destination or destination.startswith("-")
                or not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", expected)
                or not expected.strip("0")
                or _git(repository, timeout, "check-ref-format", ref).returncode):
            return Kept("invalid time limit, destination, branch ref, or expected commit", RetentionCause.GIT_FAILURE)
        if protection := protected_ref(ref):
            return Kept(protection.reason)
        push_destination = destination
        push_config: tuple[str, ...] = ()
        if expected_push_url:
            urls = _git(repository, timeout, "remote", "get-url", "--push", "--all", destination)
            if urls.returncode or urls.stdout.splitlines() != [expected_push_url]:
                return Kept("the configured push destination changed", RetentionCause.GIT_FAILURE)
            resolved = _git(repository, timeout, "ls-remote", "--get-url", "--", expected_push_url)
            if resolved.returncode or resolved.stdout.rstrip("\n") != expected_push_url:
                return Kept("Git rewrites the approved push destination", RetentionCause.GIT_FAILURE)
            # Pin the push destination for this process. An explicit push URL bypasses pushInsteadOf.
            push_destination = f"origin-deletion-{uuid4().hex}"
            push_config = ("-c", f"remote.{push_destination}.url={expected_push_url}",
                           "-c", f"remote.{push_destination}.pushurl={expected_push_url}")
        pushed = _git(repository, timeout, *push_config, "push", "--porcelain", f"--force-with-lease={ref}:{expected}",
                      push_destination, "--delete", ref, stable_locale=distinguish_lease)
        if pushed.returncode == 0:
            if any(line.startswith("-\t") for line in pushed.stdout.splitlines()):
                return Deleted()
            return Absent()
        rejections: set[str] = set()
        for line in pushed.stdout.split("\n"):
            flag, _, fields = line.partition("\t")
            target, _, status = fields.partition("\t")
            if flag == "!" and target in (f"(delete):{ref}", f":{ref}"):
                rejections.add(status)
        if distinguish_lease and "[remote rejected] (incorrect old value provided)" in rejections:
            return StaleLease(f"delete failed or branch moved; {failure_detail(pushed)}")
        stale = "[rejected] (stale info)" in rejections
        missing = "remote ref does not exist" in pushed.stderr
        missing_during_push = distinguish_lease and "[remote rejected] (reference does not exist)" in rejections
        if stale or missing or missing_during_push or (not distinguish_lease and "stale info" in pushed.stdout):
            if expected_push_url:
                targets = [expected_push_url]
            else:
                urls = _git(repository, timeout, "remote", "get-url", "--push", "--all", destination)
                targets = urls.stdout.splitlines() if urls.returncode == 0 else [destination]
            if targets and all(_ref_is_absent(repository, timeout, target, ref) for target in targets):
                return Absent()
        detail = f"delete failed or branch moved; {failure_detail(pushed)}"
        if missing_during_push or (distinguish_lease and stale):
            return StaleLease(detail)
        return Kept(detail, RetentionCause.GIT_FAILURE)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return Kept(str(error), RetentionCause.GIT_FAILURE)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("repository", type=Path)
    _ = parser.add_argument("destination")
    _ = parser.add_argument("ref")
    _ = parser.add_argument("expected")
    _ = parser.add_argument("--expected-push-url", default="")
    class Arguments(argparse.Namespace):
        repository: Path = Path()
        destination: str = ""
        ref: str = ""
        expected: str = ""
        expected_push_url: str = ""

    args = parser.parse_args(namespace=Arguments())
    result = delete(args.repository, args.destination, args.ref, args.expected,
                    expected_push_url=args.expected_push_url)
    if isinstance(result, Kept):
        failed = result.cause is RetentionCause.GIT_FAILURE
        print(f"Kept origin ref {args.ref}: {result.reason}", file=sys.stderr if failed else sys.stdout)
        return int(failed)
    if isinstance(result, Deleted):
        print(f"Deleted origin ref {args.ref}.")
    else:
        print(f"Origin ref {args.ref} is absent.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
