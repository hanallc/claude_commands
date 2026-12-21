"""Run the scans of the repository's own scripts in one pass, with one read and one parse of each file."""
from __future__ import annotations

import ast
import re
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import ClassVar, override
import unicodedata
import unittest

from scripts.copies import copy_guard, remote_copy_records, test_copy_guard_sources as copy_policy
from scripts.lib import live_state_tests, test_live_state_tests as live_policy, test_process_launch_policy as launch_policy
from scripts.lib.py_floor_test_support import floor
from scripts.lib.source_scan_test_support import module_nodes, parse_module, repository_scan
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
    ("scripts/copies/copies.py", "mirror_removal_location"): "selects the removal boundary before the hold",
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
    for node in module_nodes(module):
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
    for function in module_nodes(module):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef) or function.name == "local_path":
            continue
        calls = {node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                 for node in ast.walk(function) if isinstance(node, ast.Call)}
        if ("local_path" in calls and "mac_mirror_hold" not in calls
                and (name, function.name) not in MIRROR_ROOT_READERS):
            outside.append(f"{name}:{function.lineno}: {function.name}")
    return outside


def scan_tree(parsed: ast.Module | str, scan: Callable[[ast.Module], list[str]]) -> list[str]:
    """Give each policy the same tree or its own copy of the syntax finding."""
    return [parsed] if isinstance(parsed, str) else scan(parsed)


@contextmanager
def scan_errors(relative: str, errors: list[str]) -> Generator[None]:
    """Keep a parse failure with the reader that requested the tree."""
    try:
        yield
    except SyntaxError as error:
        errors.append(f"{relative}: {error}")


class SourceCacheTests(unittest.TestCase):
    def test_scans_share_one_parse_and_walk_until_the_source_changes(self) -> None:
        with repository_scan():
            first = parse_module("x = 1", "sample.py")
            second = parse_module("x = 1", "sample.py")
            self.assertIs(first, second)
            self.assertIs(module_nodes(first), module_nodes(second))
            changed = parse_module("x = 2", "sample.py")
            self.assertIsNot(changed, first)
            self.assertIsNot(parse_module("x = 2", "sample.py", floor()), changed)
        self.assertEqual(parse_module.cache_info().currsize, 0)
        self.assertEqual(module_nodes.cache_info().currsize, 0)

    def test_broken_links_report_read_errors_only_for_the_selected_scans(self) -> None:
        class Fixture(SourceScanTests):
            pass

        with TemporaryDirectory() as folder:
            scripts = Path(folder) / "scripts"
            scripts.mkdir()
            for name in ("test_sample.py", "script.py", "other.txt"):
                (scripts / name).symlink_to("missing")
            Fixture.scan(scripts)
            self.assertEqual(len(Fixture.live_errors), 1)
            self.assertIn("scripts/test_sample.py", Fixture.live_errors[0])
            self.assertEqual(Fixture.test_launch_errors, Fixture.live_errors)
            self.assertEqual(len(Fixture.copy_errors), 1)
            self.assertIn("scripts/script.py", Fixture.copy_errors[0])
            self.assertEqual(Fixture.floor_failures, [])

    def test_syntax_error_keeps_the_other_scans_running(self) -> None:
        class Fixture(SourceScanTests):
            pass

        with TemporaryDirectory() as folder:
            scripts = Path(folder) / "scripts"
            scripts.mkdir()
            _ = (scripts / "test_sample.py").write_text("if HOME", encoding="utf-8")
            _ = (scripts / "work.sh").write_text("git clone repo", encoding="utf-8")
            Fixture.scan(scripts)
            for errors in (Fixture.floor_failures, Fixture.live_errors, Fixture.test_launch_errors):
                self.assertEqual(len(errors), 1)
                self.assertIn("scripts/test_sample.py", errors[0])
            self.assertEqual(Fixture.copy_errors, [])
            self.assertEqual(Fixture.copy_findings, [copy_guard.TreeCreation(scripts / "work.sh", 1, "git clone")])


class SourceScanTests(unittest.TestCase):
    """Each scan keeps its own test; the pass in setUpClass gives each one its results."""

    copy_errors: ClassVar[list[str]] = []
    live_errors: ClassVar[list[str]] = []
    test_launch_errors: ClassVar[list[str]] = []
    launch_errors: ClassVar[list[str]] = []
    transcript_errors: ClassVar[list[str]] = []
    copy_findings: ClassVar[list[copy_guard.TreeCreation]] = []
    live_findings: ClassVar[list[live_state_tests.Finding]] = []
    test_launches: ClassVar[list[tuple[launch_policy.LaunchSite, int]]] = []
    floor_failures: ClassVar[list[str]] = []
    group_signals: ClassVar[list[str]] = []
    launches: ClassVar[list[UnguardedLaunch]] = []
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
        cls.scan(Path(__file__).resolve().parents[1])

    @classmethod
    @repository_scan()
    def scan(cls, scripts: Path) -> None:
        cls.copy_errors, cls.live_errors, cls.test_launch_errors = [], [], []
        cls.launch_errors, cls.transcript_errors = [], []
        version = floor()
        copy_allow_list = remote_copy_records.load_config().allow_list
        cls.copy_findings, cls.live_findings, cls.test_launches = [], [], []
        cls.floor_failures, cls.group_signals, cls.launches, cls.transcript_readers = [], [], [], []
        cls.hang_guard_copies, cls.origin_mutations = [], []
        cls.mirror_lease_uses, cls.mirror_unheld_readers, cls.stream_fallbacks = [], [], []
        cls.transcript_files, cls.transcript_seconds = 0, 0.0
        for path in sorted(scripts.rglob("*")):
            regular = path.is_file()
            if not regular and not path.is_symlink():
                continue
            relative = path.relative_to(scripts.parent).as_posix()
            script = path.relative_to(scripts)
            copies = copy_policy.scans_copies(path, script.as_posix(), copy_allow_list)
            live = live_policy.scans_live_state(path)
            test_launch = launch_policy.scans_test_launches(path)
            if not regular:
                # Only these three policies selected broken links before the shared pass.
                if (copies or live or test_launch) and not path.exists():
                    try:
                        _ = path.read_bytes()
                    except OSError as error:
                        for selected, errors in ((copies, cls.copy_errors), (live, cls.live_errors),
                                                 (test_launch, cls.test_launch_errors)):
                            if selected:
                                errors.append(f"{relative}: {error}")
                continue
            group, launch, transcript = scans_group_signals(path), scans_launches(path), reads_transcripts(path, relative)
            if path.suffix != ".py" and not group and not launch and not copies and not live:
                continue
            # The launch policy needs the original bytes for Python encoding declarations.
            raw = path.read_bytes() if test_launch else None
            source = (path.read_text(encoding="utf-8") if raw is None else
                      raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n"))
            tree: ast.Module | None = None
            if path.suffix == ".py":
                parsed: ast.Module | str
                try:
                    parsed = parse_module(source, str(path), version)
                except SyntaxError as error:
                    cls.floor_failures.append(f"{relative}: {error}")
                    # Use the current grammar for the other checks if only the floor rejects the file.
                    try:
                        parsed = parse_module(source, relative)
                    except SyntaxError as native_error:
                        parsed = f"{relative}: {native_error}"
                # The remaining readers handle their own syntax errors when they receive None.
                tree = parsed if isinstance(parsed, ast.Module) else None
                if names_a_hang_guard(source):
                    cls.hang_guard_copies.extend(scan_tree(parsed,
                                                           lambda module: file_violations(Path(relative), module)))
                if scans_origin_mutations(path, Path(relative)):
                    cls.origin_mutations.extend(scan_tree(parsed, lambda module: origin_faults(
                        Path(relative), python_tree_mutations(module))))
                if scans_stream_fallbacks(path):
                    cls.stream_fallbacks.extend(scan_tree(parsed, lambda module: [
                        f"{relative}:{line}" for line in tree_stream_fallbacks(module)]))
                if not path.name.startswith("test_") and not path.stem.endswith("_test_support"):
                    if relative != "scripts/lib/build_folders.py" and may_name_a_lease(source):
                        cls.mirror_lease_uses.extend(scan_tree(parsed,
                                                               lambda module: module_lease_uses(relative, module)))
                    # A call of local_path names the identifier in the source text.
                    if "local_path" in source:
                        cls.mirror_unheld_readers.extend(scan_tree(parsed,
                                                                   lambda module: module_unheld_readers(relative, module)))
            if copies:
                cls.copy_findings.extend(copy_policy.copy_findings(path, source, tree))
            if live:
                with scan_errors(relative, cls.live_errors):
                    cls.live_findings.extend(live_policy.live_state_findings(relative, source, tree))
            if raw is not None:
                with scan_errors(relative, cls.test_launch_errors):
                    cls.test_launches.extend(launch_policy.file_launches(path, script.as_posix(), raw, tree))
            if group:
                with scan_errors(relative, cls.group_signals):
                    cls.group_signals.extend(group_signal_findings(path, script, source, tree))
            if launch:
                with scan_errors(relative, cls.launch_errors):
                    cls.launches.extend(file_launches(path, script.as_posix(), source, tree))
            if transcript and ".jsonl" in source:
                start = perf_counter()
                cls.transcript_files += 1
                with scan_errors(relative, cls.transcript_errors):
                    cls.transcript_readers.extend(direct_enumerations(relative, source, tree))
                cls.transcript_seconds += perf_counter() - start

        cls.copy_findings = sorted(set(cls.copy_findings), key=lambda item: (str(item.path), item.line, item.operation))

    def test_repository_uses_private_state_or_named_kept_places(self) -> None:
        self.assertEqual(self.live_errors, [])
        repository = Path(__file__).resolve().parents[2]
        violations = live_policy.live_state_violations(repository, self.live_findings)
        self.assertEqual([finding.message() for finding in violations], [])

    def test_repository_scripts_use_the_single_checkout_service(self) -> None:
        self.assertEqual(self.copy_errors, [])
        scripts = Path(__file__).resolve().parents[1]
        settings = remote_copy_records.load_config()
        findings = [finding for finding in self.copy_findings
                    if finding.path.relative_to(scripts).as_posix() not in settings.allow_list]
        self.assertEqual(findings, [], "\n".join(str(finding) for finding in findings))

    def test_repository_build_copy_makers_have_no_transitional_exemptions(self) -> None:
        self.assertEqual(self.copy_errors, [])
        settings = remote_copy_records.load_config()
        transitional = copy_policy.TRANSITIONAL
        findings = self.copy_findings
        self.assertEqual(findings, [], "\n".join(str(finding) for finding in findings))
        self.assertEqual(set(settings.allow_list) & transitional, set())

    def test_isolated_test_launches_have_a_guardian(self) -> None:
        self.assertEqual(self.test_launch_errors, [])
        failures = launch_policy.launch_failures(self.test_launches)
        self.assertFalse(failures, "\n".join(sorted(failures)))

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

    def test_repository_launches_use_shell_guards_and_shared_lookup(self) -> None:
        self.assertEqual(self.launch_errors, [])
        self.assertEqual(self.launches, [])

    def test_repository_readers_use_shared_transcript_discovery(self) -> None:
        self.assertEqual(self.transcript_errors, [])
        flagged = len(self.transcript_readers)
        print(f"Transcript reader scan: {self.transcript_files} files parsed; {flagged} scopes flagged; "
              + f"{self.transcript_seconds:.3f} seconds.")
        failures = guard_failures(self.transcript_readers, ALLOW_LIST)
        self.assertEqual(failures, [], "\n" + "\n".join(failures))


if __name__ == "__main__":
    _ = unittest.main()
