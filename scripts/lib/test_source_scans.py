"""Run the scans of the repository's own scripts in one pass, with one read and one parse of each file."""
from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
from typing import ClassVar, override
import unittest

from scripts.lib.py_floor_test_support import floor
from scripts.lib.test_claude_launch_scan import UnguardedLaunch, file_launches, scans_launches
from scripts.lib.test_one_hang_guard import file_violations, names_a_hang_guard
from scripts.lib.test_process_group import group_signal_findings, scans_group_signals
from scripts.lib.test_transcript_reader_guard import (ALLOW_LIST, DirectTranscriptEnumeration, direct_enumerations,
                                                      guard_failures)
from scripts.lint.test_origin_deletion_guard import origin_faults, python_tree_mutations, scans_origin_mutations


def reads_transcripts(path: Path, relative: str) -> bool:
    """Select the Python files that are not test code or the shared transcript module."""
    return (path.suffix == ".py" and not path.name.startswith("test_") and not path.stem.endswith("_test_support")
            and relative != "scripts/lib/transcripts.py")


def scan_tree(relative: str, source: str, tree: ast.Module | None, scan: Callable[[ast.Module], list[str]]) -> list[str]:
    """Scan the floor tree; a file above the floor is parsed again at the interpreter's own version."""
    if tree is None:
        try:
            tree = ast.parse(source, filename=relative)
        except SyntaxError as error:
            return [f"{relative}: {error}"]
    return scan(tree)


class SourceScanTests(unittest.TestCase):
    """Each scan keeps its own test; the pass in setUpClass gives each one its results."""

    floor_failures: ClassVar[list[str]] = []
    group_signals: ClassVar[list[str]] = []
    launches: ClassVar[list[UnguardedLaunch]] = []
    hang_guard_copies: ClassVar[list[str]] = []
    origin_mutations: ClassVar[list[str]] = []
    transcript_readers: ClassVar[list[DirectTranscriptEnumeration]] = []
    transcript_files: ClassVar[int] = 0
    transcript_seconds: ClassVar[float] = 0.0

    @classmethod
    @override
    def setUpClass(cls) -> None:
        scripts = Path(__file__).resolve().parents[1]
        version = floor()
        cls.floor_failures, cls.group_signals, cls.launches, cls.transcript_readers = [], [], [], []
        cls.hang_guard_copies, cls.origin_mutations = [], []
        cls.transcript_files, cls.transcript_seconds = 0, 0.0
        for path in sorted(scripts.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(scripts.parent).as_posix()
            group, launch, transcript = scans_group_signals(path), scans_launches(path), reads_transcripts(path, relative)
            if path.suffix != ".py" and not group and not launch:
                continue
            source = path.read_text(encoding="utf-8")
            tree: ast.Module | None = None
            if path.suffix == ".py":
                try:
                    tree = ast.parse(source, filename=str(path), feature_version=version)
                except SyntaxError as error:
                    cls.floor_failures.append(f"{relative}: {error}")
                if names_a_hang_guard(source):
                    cls.hang_guard_copies.extend(scan_tree(relative, source, tree,
                                                           lambda parsed: file_violations(Path(relative), parsed)))
                if scans_origin_mutations(path, Path(relative)):
                    cls.origin_mutations.extend(scan_tree(relative, source, tree, lambda parsed: origin_faults(
                        Path(relative), python_tree_mutations(parsed))))
            if group:
                cls.group_signals.extend(group_signal_findings(path, path.relative_to(scripts), source, tree))
            if launch:
                cls.launches.extend(file_launches(path, path.relative_to(scripts).as_posix(), source, tree))
            if transcript and ".jsonl" in source:
                start = perf_counter()
                cls.transcript_files += 1
                cls.transcript_readers.extend(direct_enumerations(relative, source, tree))
                cls.transcript_seconds += perf_counter() - start

    def test_every_script_parses_at_the_interpreter_floor(self) -> None:
        self.assertEqual(self.floor_failures, [],
                         "Scripts exceed the interpreter floor:\n" + "\n".join(self.floor_failures))

    def test_scripts_route_every_group_signal_through_the_shared_check(self) -> None:
        self.assertEqual(self.group_signals, [])

    def test_repository_uses_one_hang_guard(self) -> None:
        self.assertEqual(self.hang_guard_copies, [])

    def test_scripts_change_origin_branches_only_through_the_operation(self) -> None:
        self.assertEqual(self.origin_mutations, [])

    def test_repository_launches_go_through_nix_env(self) -> None:
        self.assertEqual(self.launches, [])

    def test_repository_readers_use_shared_transcript_discovery(self) -> None:
        flagged = len(self.transcript_readers)
        print(f"Transcript reader scan: {self.transcript_files} files parsed; {flagged} scopes flagged; "
              + f"{self.transcript_seconds:.3f} seconds.")
        failures = guard_failures(self.transcript_readers, ALLOW_LIST)
        self.assertEqual(failures, [], "\n" + "\n".join(failures))


if __name__ == "__main__":
    _ = unittest.main()
