"""Run the scans of the repository's own scripts in one pass, with one read and one parse of each file."""
from __future__ import annotations

import ast
import os
import re
from collections.abc import Callable, Generator, Set
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import ClassVar, override
import unicodedata
import unittest
from unittest.mock import patch

from scripts.agents.test_member_launch import codex_launch_bypasses, codex_launch_files
from scripts.copies import copy_guard, remote_copy_records, test_copy_guard_sources as copy_policy
from scripts.lib import live_state_tests, test_live_state_tests as live_policy, test_process_launch_policy as launch_policy
from scripts.lib import test_config_form as config_policy
from scripts.lib.ast_walk import walk_nodes
from scripts.lib.py_floor_test_support import floor
from scripts.lib.source_scan_test_support import module_nodes, parse_module, repository_scan
from scripts.lib.test_claude_launch_scan import UnguardedLaunch, file_launches, scans_launches
from scripts.lib.test_one_hang_guard import file_violations, names_a_hang_guard
from scripts.lib.test_process_failure import scans_stream_fallbacks, tree_stream_fallbacks
from scripts.lib.test_process_group import group_signal_findings, scans_group_signals
from scripts.lib.test_transcript_reader_guard import (ALLOW_LIST, DirectTranscriptEnumeration, direct_enumerations,
                                                      guard_failures)
from scripts.lint.test_origin_deletion_guard import origin_faults, python_tree_mutations, scans_origin_mutations
from scripts.mac_test import test_mac_ssh_status_guard as mac_policy
from scripts.message import test_session_send_sources as sender_policy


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
                 for node in walk_nodes(function) if isinstance(node, ast.Call)}
        if ("local_path" in calls and "mac_mirror_hold" not in calls
                and (name, function.name) not in MIRROR_ROOT_READERS):
            outside.append(f"{name}:{function.lineno}: {function.name}")
    return outside


def scan_tree(parsed: ast.Module | str, scan: Callable[[ast.Module], list[str]]) -> list[str]:
    """Give each policy the same tree or its own copy of the syntax finding."""
    return [parsed] if isinstance(parsed, str) else scan(parsed)


@contextmanager
def scan_errors(relative: str, errors: list[str]) -> Generator[None]:
    """Keep each source error with the scan that selected the file."""
    try:
        yield
    except (SyntaxError, UnicodeDecodeError) as error:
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
        with TemporaryDirectory() as folder:
            scripts = Path(folder) / "scripts"
            scripts.mkdir()
            for name in ("test_sample.py", "script.py", "other.txt"):
                (scripts / name).symlink_to("missing")
            found = SourceScanTests.scan(scripts)
            self.assertEqual(len(found.live_errors), 1)
            self.assertIn("scripts/test_sample.py", found.live_errors[0])
            self.assertEqual(found.test_launch_errors, found.live_errors)
            self.assertEqual(len(found.copy_errors), 1)
            self.assertIn("scripts/script.py", found.copy_errors[0])
            self.assertEqual(found.floor_failures, [])

    def test_syntax_error_keeps_the_other_scans_running(self) -> None:
        with TemporaryDirectory() as folder:
            scripts = Path(folder) / "scripts"
            scripts.mkdir()
            _ = (scripts / "test_sample.py").write_text("if HOME", encoding="utf-8")
            _ = (scripts / "work.sh").write_text("git clone repo", encoding="utf-8")
            found = SourceScanTests.scan(scripts)
            for errors in (found.floor_failures, found.live_errors, found.test_launch_errors):
                self.assertEqual(len(errors), 1)
                self.assertIn("scripts/test_sample.py", errors[0])
            self.assertEqual(found.copy_errors, [])
            self.assertEqual(found.copy_findings, [copy_guard.TreeCreation(scripts / "work.sh", 1, "git clone")])

            bad_sources = {
                scripts / "broken.py": b"# ssh session_send os.getenv('X_CONFIG')\n\x00",
                scripts / "launch.zsh": b"\xff",
                scripts / "shared.py": b"\xff",
                Path(folder) / "outside.py": b"\xff",
            }
            for path, data in bad_sources.items():
                _ = path.write_bytes(data)
            invalid = {scripts / "broken.py", scripts / "shared.py"}
            missing = scripts / "missing.py"
            found = SourceScanTests.scan(scripts, codex_files=set(bad_sources), config_files=invalid | {missing})
            for errors, paths in ((found.mac_errors, invalid), (found.config_errors, invalid | {missing})):
                self.assertCountEqual([error.partition(":")[0] for error in errors],
                                      [path.relative_to(folder).as_posix() for path in paths])
            self.assertCountEqual([error.partition(":")[0] for error in found.sender_errors],
                                  ["scripts/broken.py", "scripts/shared.py", "scripts/launch.zsh"])
            self.assertCountEqual([error.partition(":")[0] for error in found.codex_errors],
                                  [path.relative_to(folder).as_posix() for path in bad_sources])
            for errors in (found.floor_failures, found.copy_errors, found.group_signals, found.launch_errors):
                self.assertTrue(any("scripts/shared.py" in error for error in errors), errors)
            self.assertIn(copy_guard.TreeCreation(scripts / "work.sh", 1, "git clone"), found.copy_findings)

    def test_split_pass_matches_one_process_in_file_order(self) -> None:
        with TemporaryDirectory() as folder:
            scripts = Path(folder) / "scripts"
            for directory in ("alpha", "beta"):
                root = scripts / directory
                root.mkdir(parents=True)
                _ = (root / "test_start.py").write_text("os.fork()", encoding="utf-8")
                _ = (root / "read.py").write_text('name = "sample.jsonl"', encoding="utf-8")
                _ = (root / "test_bad.py").write_text("if HOME", encoding="utf-8")
            with patch.object(os, "process_cpu_count", return_value=1):
                serial = SourceScanTests.scan(scripts)
            for name in ("tool", "run.sh", "run.bash"):
                _ = (scripts / name).write_bytes(b"#!/bin/sh\nexit 0\n")
            expected = sorted(path for path in scripts.rglob("*") if path.is_file())
            opened: list[Path] = []
            read_bytes = Path.read_bytes

            def read_once(path: Path) -> bytes:
                data = read_bytes(path)
                if path in expected:
                    opened.append(path)
                    # A worker that tries to read this fixture again must fail.
                    path.unlink()
                return data

            with patch.object(os, "process_cpu_count", return_value=2), patch.object(Path, "read_bytes", read_once):
                split = SourceScanTests.scan(scripts)
            self.assertEqual(opened, expected)
            self.assertEqual(split, serial)
            self.assertEqual(split.transcript_files, 2)
            self.assertEqual([site.path for site, _ in split.test_launches], ["alpha/test_start.py", "beta/test_start.py"])


@dataclass
class ScanResults:
    """Keep findings and counts. Elapsed time varies between passes."""

    mac_errors: list[str] = field(default_factory=list)
    mac_reads: list[tuple[str, str, int, str]] = field(default_factory=list)
    sender_errors: list[str] = field(default_factory=list)
    sender_bypasses: list[str] = field(default_factory=list)
    config_errors: list[str] = field(default_factory=list)
    config_scans: dict[Path, config_policy.CodeScan] = field(default_factory=dict)
    codex_errors: list[str] = field(default_factory=list)
    codex_bypasses: dict[str, list[str]] = field(default_factory=dict)
    copy_errors: list[str] = field(default_factory=list)
    live_errors: list[str] = field(default_factory=list)
    test_launch_errors: list[str] = field(default_factory=list)
    launch_errors: list[str] = field(default_factory=list)
    transcript_errors: list[str] = field(default_factory=list)
    copy_findings: list[copy_guard.TreeCreation] = field(default_factory=list)
    live_findings: list[live_state_tests.Finding] = field(default_factory=list)
    test_launches: list[tuple[launch_policy.LaunchSite, int]] = field(default_factory=list)
    floor_failures: list[str] = field(default_factory=list)
    group_signals: list[str] = field(default_factory=list)
    launches: list[UnguardedLaunch] = field(default_factory=list)
    hang_guard_copies: list[str] = field(default_factory=list)
    mirror_lease_uses: list[str] = field(default_factory=list)
    mirror_unheld_readers: list[str] = field(default_factory=list)
    origin_mutations: list[str] = field(default_factory=list)
    stream_fallbacks: list[str] = field(default_factory=list)
    transcript_readers: list[DirectTranscriptEnumeration] = field(default_factory=list)
    transcript_files: int = 0
    transcript_seconds: float = field(default=0.0, compare=False)

    def extend(self, other: ScanResults) -> None:
        self.mac_errors.extend(other.mac_errors)
        self.mac_reads.extend(other.mac_reads)
        self.sender_errors.extend(other.sender_errors)
        self.sender_bypasses.extend(other.sender_bypasses)
        self.config_errors.extend(other.config_errors)
        self.config_scans.update(other.config_scans)
        self.codex_errors.extend(other.codex_errors)
        self.codex_bypasses.update(other.codex_bypasses)
        self.copy_errors.extend(other.copy_errors)
        self.live_errors.extend(other.live_errors)
        self.test_launch_errors.extend(other.test_launch_errors)
        self.launch_errors.extend(other.launch_errors)
        self.transcript_errors.extend(other.transcript_errors)
        self.copy_findings.extend(other.copy_findings)
        self.live_findings.extend(other.live_findings)
        self.test_launches.extend(other.test_launches)
        self.floor_failures.extend(other.floor_failures)
        self.group_signals.extend(other.group_signals)
        self.launches.extend(other.launches)
        self.hang_guard_copies.extend(other.hang_guard_copies)
        self.mirror_lease_uses.extend(other.mirror_lease_uses)
        self.mirror_unheld_readers.extend(other.mirror_unheld_readers)
        self.origin_mutations.extend(other.origin_mutations)
        self.stream_fallbacks.extend(other.stream_fallbacks)
        self.transcript_readers.extend(other.transcript_readers)
        self.transcript_files += other.transcript_files
        self.transcript_seconds += other.transcript_seconds


@dataclass(frozen=True)
class ScanInput:
    scripts: Path
    script: Path
    version: tuple[int, int]
    copies: bool
    live: bool
    test_launch: bool
    group: bool
    launch: bool
    codex: bool
    mac: bool
    sender: bool
    config: config_policy.ConfigHints | None
    data: bytes | str  # File bytes or the read error.


def scan_inputs(scripts: Path, files: list[Path], codex_files: Set[Path],
                config_files: Set[Path]) -> Generator[ScanInput]:
    # The gate records only the reads of the test process.
    version = floor()
    hints = config_policy.config_hints(scripts.parent) if config_files else None
    copy_allow_list = remote_copy_records.load_config().allow_list
    for path in files:
        script = path.relative_to(scripts)
        copies = copy_policy.scans_copies(path, script.as_posix(), copy_allow_list)
        live = live_policy.scans_live_state(path)
        test_launch = launch_policy.scans_test_launches(path)
        regular = path.is_file()
        if not regular and path.exists():
            copies = live = test_launch = False
        group = regular and scans_group_signals(path)
        launch = regular and scans_launches(path)
        codex = path in codex_files
        mac = mac_policy.scans_mac_status(path)
        sender = sender_policy.scans_sender(path, script.as_posix())
        config = hints if path in config_files else None
        if group or launch or copies or live or test_launch or codex or mac or sender or config:
            try:
                data = path.read_bytes()
            except OSError as error:
                data = str(error)
            yield ScanInput(scripts, script, version, copies=copies, live=live, test_launch=test_launch,
                            group=group, launch=launch, codex=codex, mac=mac, sender=sender, config=config, data=data)


@repository_scan()
def scan_file(item: ScanInput) -> ScanResults:
    """Run all applicable scans before the worker releases this file's tree."""
    found = ScanResults()
    script = item.script
    path = item.scripts / script
    relative = path.relative_to(item.scripts.parent).as_posix()
    raw = item.data
    original = ""
    if isinstance(raw, bytes):
        try:
            original = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raw = str(error)
    if isinstance(raw, str):
        # A broken link gives no floor error.
        floor_scan = isinstance(item.data, bytes) and path.suffix == ".py"
        for selected, errors in ((item.copies, found.copy_errors), (item.live, found.live_errors),
                                 (item.test_launch, found.test_launch_errors), (item.group, found.group_signals),
                                 (item.launch, found.launch_errors), (item.codex, found.codex_errors),
                                 (item.mac, found.mac_errors), (item.sender, found.sender_errors),
                                 (item.config is not None, found.config_errors), (floor_scan, found.floor_failures)):
            if selected:
                errors.append(f"{relative}: {raw}")
        return found
    source = original.replace("\r\n", "\n").replace("\r", "\n")
    tree: ast.Module | None = None
    if path.suffix == ".py":
        parsed: ast.Module | str
        try:
            parsed = parse_module(source, str(path), item.version)
        except SyntaxError as error:
            found.floor_failures.append(f"{relative}: {error}")
            # Use the current grammar for the other checks if only the floor rejects the file.
            try:
                parsed = parse_module(source, relative)
            except SyntaxError as native_error:
                parsed = f"{relative}: {native_error}"
        # The remaining readers handle their own syntax errors when they receive None.
        tree = parsed if isinstance(parsed, ast.Module) else None
        if names_a_hang_guard(source):
            found.hang_guard_copies.extend(scan_tree(parsed,
                                                   lambda module: file_violations(Path(relative), module)))
        if scans_origin_mutations(path, Path(relative)):
            found.origin_mutations.extend(scan_tree(parsed, lambda module: origin_faults(
                Path(relative), python_tree_mutations(module))))
        if scans_stream_fallbacks(path):
            found.stream_fallbacks.extend(scan_tree(parsed, lambda module: [
                f"{relative}:{line}" for line in tree_stream_fallbacks(module)]))
        if not path.name.startswith("test_") and not path.stem.endswith("_test_support"):
            if relative != "scripts/lib/build_folders.py" and may_name_a_lease(source):
                found.mirror_lease_uses.extend(scan_tree(parsed,
                                                       lambda module: module_lease_uses(relative, module)))
            # A call of local_path names the identifier in the source text.
            if "local_path" in source:
                found.mirror_unheld_readers.extend(scan_tree(parsed,
                                                           lambda module: module_unheld_readers(relative, module)))
    if item.mac:
        with scan_errors(relative, found.mac_errors):
            found.mac_reads.extend(mac_policy.mac_status_reads(relative, source, tree))
    if item.sender:
        with scan_errors(relative, found.sender_errors):
            found.sender_bypasses.extend(sender_policy.sender_bypasses(path, script.as_posix(), source, tree))
    if item.config is not None:
        with scan_errors(relative, found.config_errors):
            found.config_scans[path] = config_policy.config_findings(Path(relative), source, item.config, tree)
    if item.codex and original:
        with scan_errors(relative, found.codex_errors):
            found.codex_bypasses[relative] = codex_launch_bypasses(relative, original, tree)
    if item.copies:
        found.copy_findings.extend(copy_policy.copy_findings(path, source, tree))
    if item.live:
        with scan_errors(relative, found.live_errors):
            found.live_findings.extend(live_policy.live_state_findings(relative, source, tree))
    # The launch policy needs the original bytes for Python encoding declarations.
    if item.test_launch:
        with scan_errors(relative, found.test_launch_errors):
            found.test_launches.extend(launch_policy.file_launches(path, script.as_posix(), raw, tree))
    if item.group:
        with scan_errors(relative, found.group_signals):
            found.group_signals.extend(group_signal_findings(path, script, source, tree))
    if item.launch:
        with scan_errors(relative, found.launch_errors):
            found.launches.extend(file_launches(path, script.as_posix(), source, tree))
    if reads_transcripts(path, relative) and ".jsonl" in source:
        start = perf_counter()
        found.transcript_files += 1
        with scan_errors(relative, found.transcript_errors):
            found.transcript_readers.extend(direct_enumerations(relative, source, tree))
        found.transcript_seconds += perf_counter() - start
    return found


NO_TRACKED_FILES: frozenset[Path] = frozenset()


class SourceScanTests(unittest.TestCase):
    """Each test checks its own findings from the shared pass."""

    results: ClassVar[ScanResults]
    config_files: ClassVar[list[Path]]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        scripts = Path(__file__).resolve().parents[1]
        root = scripts.parent
        cls.config_files = [root / path for path in config_policy.tracked_form_files(root).code
                            if config_policy.scans_config_code(root, path)]
        cls.results = cls.scan(scripts, codex_launch_files(root), set(cls.config_files))

    @staticmethod
    @repository_scan()
    def scan(scripts: Path, codex_files: Set[Path] = NO_TRACKED_FILES,
             config_files: Set[Path] = NO_TRACKED_FILES) -> ScanResults:
        files = [path for path in sorted(scripts.rglob("*")) if path.is_file() or path.is_symlink()]
        directories = {path.parent for path in files}
        workers = min(os.process_cpu_count() or 1, len(directories))
        inputs = scan_inputs(scripts, files, codex_files, config_files)
        results = ScanResults()
        if workers <= 1:
            for item in inputs:
                results.extend(scan_file(item))
        else:
            # Give large files separate tasks. map preserves the sorted file order.
            with ProcessPoolExecutor(max_workers=workers) as pool:
                for found in pool.map(scan_file, inputs, chunksize=1):
                    results.extend(found)
        for path in sorted(config_files - set(files)):
            results.config_errors.append(f"{path.relative_to(scripts.parent).as_posix()}: the tracked file is missing")
        # Only the Codex policy also reads tracked scripts outside the shared walk.
        for path in codex_files - set(files):
            relative = path.relative_to(scripts.parent).as_posix()
            with scan_errors(relative, results.codex_errors):
                original = path.read_bytes().decode("utf-8")
                if original:
                    results.codex_bypasses[relative] = codex_launch_bypasses(relative, original)
        results.copy_findings = sorted(set(results.copy_findings),
                                       key=lambda item: (str(item.path), item.line, item.operation))
        return results

    def test_mac_command_callers_do_not_use_the_ssh_exit_as_the_command_result(self) -> None:
        self.assertEqual(self.results.mac_errors, [])
        violations: list[str] = []
        exceptions: set[tuple[str, str, str]] = set()
        for path, scope, line, statement in self.results.mac_reads:
            key = (path, scope, statement)
            if key in mac_policy.ALLOW and key not in exceptions:
                exceptions.add(key)
            else:
                violations.append(f"{path}:{line} ({scope}): {statement}")
        self.assertEqual(violations, [])
        self.assertEqual(exceptions, mac_policy.ALLOW)

    def test_scripts_use_the_shared_sender(self) -> None:
        self.assertEqual(self.results.sender_errors, [])
        self.assertEqual(self.results.sender_bypasses, [], "Use the shared sender in scripts")

    def test_config_readers_variables_and_tunable_literals(self) -> None:
        self.assertEqual(self.results.config_errors, [])
        # Git and Path sort directory names differently.
        scan = config_policy.combine_scans(self.results.config_scans[path] for path in self.config_files)
        self.assertEqual(list(config_policy.code_problems(scan)), [])

    def test_one_module_builds_codex_start_arguments(self) -> None:
        """Check tracked production Python and sh, Bash, and Zsh scripts.

        Check command vectors, direct process calls, shell commands, and Python here documents.
        Check visible aliases and CodexCommand construction.
        Report shell commands that exceed the nesting limit.
        Generated commands and indirect uses can escape this scan. They must use the builder.
        """
        self.assertEqual(self.results.codex_errors, [])
        bypasses = [line for path in sorted(self.results.codex_bypasses, key=os.fsencode)
                    for line in self.results.codex_bypasses[path]]
        self.assertEqual(bypasses, [], "\n".join(bypasses))

    def test_repository_uses_private_state_or_named_kept_places(self) -> None:
        self.assertEqual(self.results.live_errors, [])
        repository = Path(__file__).resolve().parents[2]
        violations = live_policy.live_state_violations(repository, self.results.live_findings)
        self.assertEqual([finding.message() for finding in violations], [])

    def test_repository_scripts_use_the_single_checkout_service(self) -> None:
        self.assertEqual(self.results.copy_errors, [])
        scripts = Path(__file__).resolve().parents[1]
        settings = remote_copy_records.load_config()
        findings = [finding for finding in self.results.copy_findings
                    if finding.path.relative_to(scripts).as_posix() not in settings.allow_list]
        self.assertEqual(findings, [], "\n".join(str(finding) for finding in findings))

    def test_repository_build_copy_makers_have_no_transitional_exemptions(self) -> None:
        self.assertEqual(self.results.copy_errors, [])
        settings = remote_copy_records.load_config()
        transitional = copy_policy.TRANSITIONAL
        findings = self.results.copy_findings
        self.assertEqual(findings, [], "\n".join(str(finding) for finding in findings))
        self.assertEqual(set(settings.allow_list) & transitional, set())

    def test_isolated_test_launches_have_a_guardian(self) -> None:
        self.assertEqual(self.results.test_launch_errors, [])
        failures = launch_policy.launch_failures(self.results.test_launches)
        self.assertFalse(failures, "\n".join(sorted(failures)))

    def test_every_script_parses_at_the_interpreter_floor(self) -> None:
        self.assertEqual(self.results.floor_failures, [],
                         "Scripts exceed the interpreter floor:\n" + "\n".join(self.results.floor_failures))

    def test_scripts_route_every_group_signal_through_the_shared_check(self) -> None:
        self.assertEqual(self.results.group_signals, [])

    def test_repository_uses_one_hang_guard(self) -> None:
        self.assertEqual(self.results.hang_guard_copies, [])

    def test_scripts_change_origin_branches_only_through_the_operation(self) -> None:
        self.assertEqual(self.results.origin_mutations, [])

    def test_no_mirror_lease_is_taken_outside_the_one_function(self) -> None:
        self.assertEqual(self.results.mirror_lease_uses, [])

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
        self.assertEqual(self.results.mirror_unheld_readers, [])

    def test_callers_never_discard_a_failure_stream(self) -> None:
        self.assertEqual(self.results.stream_fallbacks, [])

    def test_repository_launches_use_shell_guards_and_shared_lookup(self) -> None:
        self.assertEqual(self.results.launch_errors, [])
        self.assertEqual(self.results.launches, [])

    def test_repository_readers_use_shared_transcript_discovery(self) -> None:
        self.assertEqual(self.results.transcript_errors, [])
        flagged = len(self.results.transcript_readers)
        print(f"Transcript reader scan: {self.results.transcript_files} files parsed; {flagged} scopes flagged; "
              + f"{self.results.transcript_seconds:.3f} seconds.")
        failures = guard_failures(self.results.transcript_readers, ALLOW_LIST)
        self.assertEqual(failures, [], "\n" + "\n".join(failures))


if __name__ == "__main__":
    _ = unittest.main()
