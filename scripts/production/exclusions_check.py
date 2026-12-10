#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Check that the one-graph exclusions of the publisher equal the old rev-list walk for each merge.

Run exclusions_check.py [--repo PATH] [--branch main]. It reads each first-parent merge since READY_FROM
and each outside branch of the staff record, and prints each merge whose two results differ.
Exit 0 when all merges give the same result, else 1. The old walk takes some minutes.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Iterable, Sequence
from pathlib import Path

from scripts.production import change_review, staff


def ancestry_exclusions(repo: Path, merge: str, refs: Iterable[str]) -> list[str]:
    """The old walk: one rev-list for each merge and each outside branch. It is the reference for the check."""
    merge = change_review._git(repo, "rev-parse", merge).strip()  # pyright: ignore[reportPrivateUsage]
    excluded: set[str] = set()
    for ref in refs:
        path = [line.split() for line in change_review._git(  # pyright: ignore[reportPrivateUsage]
            repo, "rev-list", "--ancestry-path", "--parents", f"{merge}..{ref}").splitlines()]
        if not path:
            if change_review._git(repo, "rev-parse", ref).strip() != merge:  # pyright: ignore[reportPrivateUsage]
                excluded.add(ref)
            continue
        ancestry = {commit[0]: commit[1:] for commit in path}
        current = path[0][0]
        while current in ancestry:
            parent = ancestry[current][0]
            if parent != merge and parent not in ancestry:
                excluded.add(parent)
            current = parent
    return sorted(excluded)


def differences(repo: Path, merges: Sequence[str], refs: Iterable[str]) -> list[tuple[str, list[str], list[str]]]:
    """Each merge whose old walk and one-graph result differ, with both results."""
    refs = sorted(set(refs))
    exclusions = change_review._Exclusions(repo, merges, refs)  # pyright: ignore[reportPrivateUsage]
    found: list[tuple[str, list[str], list[str]]] = []
    for merge in merges:
        old, new = ancestry_exclusions(repo, merge, refs), exclusions(merge)
        if old != new:
            found.append((merge, old, new))
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description="Check the publisher exclusions against the old walk.")
    _ = parser.add_argument("--repo", type=Path, default=Path.home() / ".claude")
    _ = parser.add_argument("--branch", default="main")
    arguments = parser.parse_args()
    repo: Path = arguments.repo  # pyright: ignore[reportAny]
    branch: str = arguments.branch  # pyright: ignore[reportAny]
    merges = change_review._git(repo, "log", "--reverse", "--first-parent", "--merges",  # pyright: ignore[reportPrivateUsage]
                                f"--since={change_review.READY_FROM}T00:00:00Z", "--format=%H",
                                f"origin/{branch}", "--").split()
    record = staff.snapshot()
    docs = [row.doc.path for row in record.find(kind="showrunner") if isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc))]
    refs = set(change_review._reviewed_merge_refs_by_doc(repo, lambda: docs, record=record).values())  # pyright: ignore[reportPrivateUsage]
    found = differences(repo, merges, refs)
    for merge, old, new in found:
        print(f"{merge[:change_review.SHORT]}: old walk {old}, one graph {new}")
    print(f"exclusions check: {len(merges)} merges, {len(refs)} outside branches, {len(found)} differ")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
