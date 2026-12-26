"""The proof record that lets a new sweep rule remove (List 2828).

A new rule lists its rows in report mode first. After its bubblewrap tests are on main and three report runs in a row
passed, run `sweep.py prove <rule> <list> <list> <list>`. The record of the rule names those
three removal lists. Without the record, the rule removes nothing in remove mode, as the Mac rows wait for the
macOS sandbox proof.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from typing import cast

from scripts.lib import cargo_output, removal_guard
from scripts.lib.atomic_file import write_bytes_atomic

PROOF_RUNS = 3
LIST_NAME = re.compile(r"(?:[a-z]+|tmp_sweep)-[0-9a-f]+\.jsonl")


def list_path_fault(path: Path) -> str:
    """Why the path does not name a removal list in the removal list folder."""
    folder = Path.home() / removal_guard.LIST_DIRECTORY
    if path.parent.resolve() != folder.resolve() or not LIST_NAME.fullmatch(path.name):
        return f"{path}: not a removal list in {folder}"
    return ""


@dataclass(frozen=True)
class RemovalProof:
    """The proof record of one sweep rule. A row with one of its reasons removes only when the record exists."""

    rule: str
    record: str
    reasons: frozenset[str]

    def path(self) -> Path:
        return cargo_output.sweep_state_dir() / self.record

    def proved(self) -> bool:
        """Whether the record names PROOF_RUNS removal lists."""
        try:
            with self.path().open("rb") as record:
                data = cast(object, json.loads(record.read(4096)))
        except (OSError, ValueError):
            return False
        lists = cast(dict[str, object], data).get("removal_lists") if isinstance(data, dict) else None
        if not isinstance(lists, list):
            return False
        names = cast(list[object], lists)
        return (len(names) == PROOF_RUNS == len(set(map(str, names)))
                and all(isinstance(name, str) and LIST_NAME.fullmatch(name) for name in names))

    def list_fault(self, path: Path) -> str:
        """Why a removal list cannot stand for a clean report run with rows of this rule."""
        if fault := list_path_fault(path):
            return fault
        try:
            rows = [removal_guard.ListedEntry.parse(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
        except (OSError, ValueError, KeyError, TypeError) as error:
            return f"{path}: {removal_guard.single_line(error)}"
        if not any(row.reason in self.reasons for row in rows):
            return f"{path}: it holds no {self.rule} row"
        return ""

    def record_lists(self, lists: Sequence[Path]) -> int:
        """Write the record that names the removal lists of three clean report runs."""
        names = sorted({path.name for path in lists})
        if len(names) != PROOF_RUNS or len(lists) != PROOF_RUNS:
            print(f"{self.rule} proof: name {PROOF_RUNS} different removal lists", file=sys.stderr)
            return 2
        if faults := [fault for path in lists if (fault := self.list_fault(path))]:
            print("\n".join(f"{self.rule} proof: {fault}" for fault in faults), file=sys.stderr)
            return 1
        path = self.path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_bytes_atomic(path, (json.dumps({"removal_lists": names}) + "\n").encode(), mode=0o600)
        print(f"{self.rule} proof recorded: {path}")
        return 0

