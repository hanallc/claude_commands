"""Refuse a new branch whose name origin holds at a commit the new branch does not contain.

Units name their side branches by hand, and merged branches stay on origin, so a
new name can be taken (rca 261129-3). The first push of such a branch fails as
non-fast-forward. A check when the branch is made refuses it before the first commit.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from scripts.lib import conf


def deadline() -> float:
    """The monotonic time by which the origin reads of one check end."""
    return time.monotonic() + conf.read_or_repository("origin_branches").number("origin_read_seconds")


def _git(repository: Path, until: float, *arguments: str) -> subprocess.CompletedProcess[str] | None:
    """Run git in the repository, or None when it does not end by the deadline."""
    remaining = until - time.monotonic()
    if remaining <= 0:
        return None
    try:
        return subprocess.run(["git", "-C", str(repository), *arguments], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, check=False, timeout=remaining,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.TimeoutExpired):
        return None


def origin_tip(repository: Path, branch: str, until: float) -> str:
    """The commit of the branch on origin, or "" when origin has no such branch or does not answer."""
    ref = f"refs/heads/{branch}"
    listed = _git(repository, until, "ls-remote", "--heads", "--", "origin", ref)
    if listed is None or listed.returncode != 0:
        return ""
    for line in listed.stdout.splitlines():
        commit, _, name = line.partition("\t")
        if name == ref:
            return commit
    return ""


def taken_refusal(repository: Path, branch: str, start: str, until: float) -> str:
    """The refusal when origin holds the branch at a commit that start does not contain, else "".

    An empty start is an orphan branch, which contains no commit. A read that
    does not end by the deadline allows the branch.
    """
    tip = origin_tip(repository, branch, until)
    if not tip:
        return ""
    if start:
        contained = _git(repository, until, "merge-base", "--is-ancestor", tip, start)
        if contained is None or contained.returncode == 0:
            return ""
    return (f"branch {branch} already exists on origin at {tip[:10]}, and {start or 'the orphan branch'} "
            + "does not contain that commit, so the first push of the new branch fails. "
            + f"Choose a name that is free on origin: git ls-remote --heads origin {branch} prints nothing for it. "
            + f"To continue the origin branch, fetch it and start from origin/{branch}.")
