"""Run the scans of the repository's own scripts in one pass, with one read and one parse of each file."""
from __future__ import annotations

import ast
import re
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
from typing import ClassVar, override
import unicodedata
import unittest

from scripts.lib.py_floor_test_support import floor
from scripts.lib.test_machine_names import (OPEN_FILES, file_places, machine_name_failures, may_name_a_machine,
                                             refused_names, scans_machine_names)
from scripts.lib.test_claude_launch_scan import UnguardedLaunch, file_launches, scans_launches
from scripts.lib.test_one_hang_guard import file_violations, names_a_hang_guard
from scripts.lib.test_process_failure import scans_stream_fallbacks, tree_stream_fallbacks
from scripts.lib.test_process_group import group_signal_findings, scans_group_signals
from scripts.lib.test_transcript_reader_guard import (ALLOW_LIST, DirectTranscriptEnumeration, direct_enumerations,
                                                      guard_failures)
from scripts.lint.test_origin_deletion_guard import origin_faults, python_tree_mutations, scans_origin_mutations


def reads_transcripts(path: Path, relative: str) -> bool:
    """Select the Python files that are not test code or the shared transcript module."""
    return (path.suffix == ".py" and not path.name.startswith("test_") and not path.stem.endswith("_test_support")
            and relative != "scripts/lib/transcripts.py")


MAC_LEASE_NAMES = frozenset({
    "mac_floor_shared_lease", "mac_floor_removal_lease", "upgrade_mac_floor_lease",
    "inherited_mac_floor_lease", "mac_floor_lease_file", "mac_floor_lease_path", "MacFloorLeaseFile",
    "_mac_floor_shared_lease", "_mac_floor_removal_lease", "_upgrade_mac_floor_lease",
    "_inherited_mac_floor_lease", "_mac_floor_lease_file", "_mac_floor_lease_path",
})
FLOOR_MARKERS = (".floor-group", ".floor-waiters")
# Each lease name and floor marker contains "loor". Source without that text can name one only
# through an identifier that NFKC folds, an escape of l, o or r, or string pieces split inside it.
LEASE_TEXT_ESCAPE = re.compile(r"\\(?:x(?:6[cCfF]|72)|1(?:54|57|62)|u00(?:6[cCfF]|72)|U000000(?:6[cCfF]|72)|N\{)")
LEASE_TEXT_GAP = r"(?:\s|\\\n|#[^\n]*)*"
LEASE_TEXT_SPLIT = re.compile(r"(?:l|lo|loo)(?:\\\n|['\"]{1,3}" + LEASE_TEXT_GAP + r"(?:[rRbBuUfF]{0,2}['\"]{2,6}"
                              + LEASE_TEXT_GAP + r")*[rRbBuUfF]{0,2}['\"]{1,3})[or]")
# These functions read the mirror root but use no mirror folder themselves.
MIRROR_ROOT_READERS = {
    ("scripts/lib/build_folders.py", "mac_mirror_folder"): "the lease key itself",
    ("scripts/lint/sweep.py", "form_folder_use"): "passes the root to the claim check",
    ("scripts/lint/sweep.py", "mac_floor_settings"): "lists the approved removal roots",
    ("scripts/lint/sweep.py", "assess"): "passes the root to the floor policy; each group holds it exclusive",
}


def may_name_a_lease(source: str) -> bool:
    """Keep each source that can name a Mac mirror lease or floor marker."""
    return ("loor" in source
            or (not source.isascii() and "loor" in unicodedata.normalize("NFKC", source))
            or LEASE_TEXT_ESCAPE.search(source) is not None
            or LEASE_TEXT_SPLIT.search(source) is not None)


def module_lease_uses(name: str, module: ast.Module) -> list[str]:
    """Name each Mac mirror lease or floor marker outside build_folders.mac_mirror_hold."""
    outside: list[str] = []
    for node in ast.walk(module):
        if isinstance(node, ast.Attribute):
            used, line = node.attr, node.lineno
        elif isinstance(node, ast.Name):
            used, line = node.id, node.lineno
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            used, line = node.value, node.lineno
        else:
            continue
        if used in MAC_LEASE_NAMES or used in FLOOR_MARKERS:
            outside.append(f"{name}:{line}: {used}")
    return outside


def module_unheld_readers(name: str, module: ast.Module) -> list[str]:
    """Name each function that reads the mirror root without the mirror hold."""
    outside: list[str] = []
    for function in ast.walk(module):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef) or function.name == "local_path":
            continue
        calls = {node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                 for node in ast.walk(function) if isinstance(node, ast.Call)}
        if ("local_path" in calls and "mac_mirror_hold" not in calls
                and (name, function.name) not in MIRROR_ROOT_READERS):
            outside.append(f"{name}:{function.lineno}: {function.name}")
    return outside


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
    machine_names: ClassVar[dict[str, list[str]]] = {}
    hang_guard_copies: ClassVar[list[str]] = []
    mirror_lease_uses: ClassVar[list[str]] = []
    mirror_unheld_readers: ClassVar[list[str]] = []
    origin_mutations: ClassVar[list[str]] = []
    stream_fallbacks: ClassVar[list[str]] = []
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
        cls.mirror_lease_uses, cls.mirror_unheld_readers, cls.stream_fallbacks = [], [], []
        cls.transcript_files, cls.transcript_seconds = 0, 0.0
        cls.machine_names = {}
        names = refused_names()
        for path in sorted(scripts.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(scripts.parent).as_posix()
            group, launch, transcript = scans_group_signals(path), scans_launches(path), reads_transcripts(path, relative)
            machine = scans_machine_names(relative)
            if path.suffix != ".py" and not group and not launch and not machine:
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
                if scans_stream_fallbacks(path):
                    cls.stream_fallbacks.extend(scan_tree(relative, source, tree, lambda parsed: [
                        f"{relative}:{line}" for line in tree_stream_fallbacks(parsed)]))
                if not path.name.startswith("test_") and not path.stem.endswith("_test_support"):
                    if relative != "scripts/lib/build_folders.py" and may_name_a_lease(source):
                        cls.mirror_lease_uses.extend(scan_tree(relative, source, tree,
                                                               lambda parsed: module_lease_uses(relative, parsed)))
                    # A call of local_path names the identifier in the source text.
                    if "local_path" in source:
                        cls.mirror_unheld_readers.extend(scan_tree(relative, source, tree,
                                                                   lambda parsed: module_unheld_readers(relative, parsed)))
            if machine and may_name_a_machine(source, names):
                cls.machine_names[relative] = file_places(relative, source, tree, names)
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

    def test_no_mirror_lease_is_taken_outside_the_one_function(self) -> None:
        self.assertEqual(self.mirror_lease_uses, [])

    def test_the_lease_text_filter_keeps_each_spelling_of_a_lease_name(self) -> None:
        self.assertTrue(all("loor" in used for used in MAC_LEASE_NAMES | set(FLOOR_MARKERS)))
        spellings = ['x = mac_floor_lease_path', 'x = "fl" "oor"', 'x = ("fl"  # note\n    "oor")', "x = 'lo' r'or'",
                     'x = "fl\\\noor"', 'x = """loo""" """r"""', 'x = "fl" "" "oor"', 'x = f"fl" "oor"',
                     'x = "fl" \\\n "oor"', 'x = ".f\\x6coor-group"', 'x = ".f\\154oor-group"',
                     'x = "\\N{LATIN SMALL LETTER L}"', 'x = mac_fl\uff4f\uff4fr_lease_path', 'x = mac_f\uff4coor_lease_path']
        for spelling in spellings:
            with self.subTest(spelling=spelling):
                self.assertTrue(may_name_a_lease(spelling))
        self.assertFalse(may_name_a_lease('x = "label"\ny = "other"'))

    def test_each_mirror_root_reader_holds_the_mirror(self) -> None:
        self.assertEqual(self.mirror_unheld_readers, [])

    def test_callers_never_discard_a_failure_stream(self) -> None:
        self.assertEqual(self.stream_fallbacks, [])

    def test_scripts_read_machine_names_from_configuration(self) -> None:
        print(f"Machine name scan: {len(OPEN_FILES)} open files.")
        failures = machine_name_failures(self.machine_names)
        self.assertEqual(failures, [], "\n" + "\n".join(failures))

    def test_repository_launches_use_shell_guards_and_shared_lookup(self) -> None:
        self.assertEqual(self.launches, [])

    def test_repository_readers_use_shared_transcript_discovery(self) -> None:
        flagged = len(self.transcript_readers)
        print(f"Transcript reader scan: {self.transcript_files} files parsed; {flagged} scopes flagged; "
              + f"{self.transcript_seconds:.3f} seconds.")
        failures = guard_failures(self.transcript_readers, ALLOW_LIST)
        self.assertEqual(failures, [], "\n" + "\n".join(failures))


if __name__ == "__main__":
    _ = unittest.main()
