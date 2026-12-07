"""Push an exact commit to a named integration branch.

push_direct.sh starts this file for each integration push, so it imports only the standard library.
promotion.py turns each PushStop into its checkpoint_gate.Stop.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path


type PushCommand = Callable[[Path, str, str, str], str]


class PushStop(Exception):
    def __init__(self, state: str, detail: str, message: str) -> None:
        super().__init__(detail)
        self.state: str = state
        self.detail: str = detail
        self.message: str = message


def git(checkout: Path, *arguments: str) -> str:
    result = subprocess.run(["git", "-C", str(checkout), *arguments],
                            capture_output=True, text=True, check=False)
    if result.returncode:
        raise PushStop("failed", result.stderr.strip() or f"git {arguments[0]} failed", "inspect Git and retry promotion")
    return result.stdout.strip()


def require_exact_commit(source: Path, tip: str) -> None:
    if (not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", tip)
            or git(source, "rev-parse", "--verify", f"{tip}^{{commit}}") != tip):
        raise PushStop("held", f"expected a full commit SHA, got {tip}", "specify the exact commit and retry promotion")


def integration_destination(branch: str) -> str:
    """Return the ref of an integration branch; main takes no integration push."""
    destination = f"refs/heads/{branch.removeprefix('refs/heads/')}"
    if destination == "refs/heads/main":
        raise PushStop("held", f"{destination} is not an integration branch", "publish through production promotion")
    return destination


def push_exact(source: Path, tip: str, destination: str, run_push: PushCommand) -> None:
    require_exact_commit(source, tip)
    _ = git(source, "check-ref-format", destination)
    _ = run_push(source, "push", "origin", f"{tip}:{destination}")


class IntegrationPushArguments(argparse.Namespace):
    checkout: Path = Path()
    commit: str = ""
    branch: str = ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Push the exact commit to a named integration branch.")
    _ = parser.add_argument("--checkout", type=Path, required=True)
    _ = parser.add_argument("--commit", required=True)
    _ = parser.add_argument("--branch", required=True)
    args = parser.parse_args(namespace=IntegrationPushArguments())
    try:
        push_exact(args.checkout, args.commit, integration_destination(args.branch), git)
    except PushStop as error:
        print(error.detail, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
