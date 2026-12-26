"""Select tests from imports, recorded reads, folder scans, and script calls.

No source is imported or evaluated. Callers own certification and execution.
"""
from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
import fcntl
from functools import cache, cached_property, partial
from hashlib import sha256
from heapq import heapreplace
from importlib.metadata import packages_distributions
from io import BytesIO
from itertools import chain
from multiprocessing import get_context
from multiprocessing.connection import Connection, wait
from multiprocessing.process import BaseProcess
from pathlib import Path, PurePosixPath
import json
import os
import posixpath
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from time import monotonic
from typing import TYPE_CHECKING, Final, cast

from scripts.lib import cancellation, conf, conf_reads
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.python_startup.sitecustomize import TEST_RUNNER_FILES, TEST_STARTUP_FILES
from scripts.mac_test.eligibility import MAC_LINUX_TARGET
from scripts.test_times.gate_record import (
    ListedDirectory, ModuleReadRecord, NoConfigReadRecord, NoContentReadRecord,
    NoFolderScanRecord, RecordedConfigReads, RecordedContentReads, RecordedFolderScans,
    RecursiveDirectory, WholeRepository, module_read_record,
)
from scripts.production.gate_modules import is_test_module
from scripts.production.source_facts import (
    AbsolutePathRoot, ExtractionResult, ImportedRoot, IndexedSource, InvalidPython,
    OutsideRepository, ParameterRoot, RepositoryScan, ScanCall, ScanPath, ScanPattern,
    ScanScope, SourceBindings, SourceFacts, SourceFileRoot, SourceGraph, UnrootedPath,
    ValidPython, extract_facts, extract_slice, path_tokens,
)
from scripts.style.git_process import GitBlob, TreeEntry, parse_status_z, read_batch_blob

if TYPE_CHECKING:
    from scripts.test_times.module_run import ModuleToolProfile, NoLiveConfig, UnknownModuleInput


@dataclass(frozen=True)
class CertifiedBase:
    commit: str
    at: str


@dataclass(frozen=True)
class NoCertifiedBase:
    pass


class FactCacheLock(Enum):
    NOT_USED = "not used"
    UNAVAILABLE = "unavailable"
    BUSY = "busy, no snapshot"
    BUSY_SNAPSHOT = "busy, read old snapshot"
    TAKEN = "taken"
    PUBLISHED = "taken, published"
    PUBLISH_FAILED = "taken, publish failed"


@dataclass
class SelectionRun:
    cache_hits: int = 0
    cache_misses: int = 0
    extracted_files: int = 0
    cache_read_s: float = 0.0
    extraction_s: float = 0.0
    graph_s: float = 0.0
    total_s: float = 0.0
    lock: FactCacheLock = FactCacheLock.NOT_USED

    @property
    def other_s(self) -> float:
        return self.total_s - self.cache_read_s - self.extraction_s - self.graph_s

    @contextmanager
    def graph_build(self) -> Generator[None]:
        started = monotonic()
        extraction_before = self.extraction_s
        try:
            yield
        finally:
            self.graph_s += (monotonic() - started) - (self.extraction_s - extraction_before)


@dataclass(frozen=True)
class SelectionNotRun:
    pass


class EvidenceKind(str, Enum):
    CHANGED_MODULE = "changed module"
    TEST_RUNNER_FILE = "test runner file"
    IMPORT = "import"
    FIXTURE_IMPORT = "fixture import"
    NAMED_PATH = "named path"
    CONFIG_READ = "config read"
    RECORDED_FILE = "recorded file read"
    RECORDED_FOLDER = "recorded folder read"
    SCAN_ROOT = "scan root"
    UNRESOLVED_SCAN = "unresolved **/* fallback"
    MISSING_RECORD = "missing read record"


@dataclass(frozen=True, order=True)
class SelectionMatch:
    kind: EvidenceKind
    changed_path: str
    source: str
    detail: str


class SelectionEvidenceNotRequested(Enum):
    SKIP = "skip"


SKIP_EVIDENCE: Final = SelectionEvidenceNotRequested.SKIP
type SelectionEvidence = list[SelectionMatch] | SelectionEvidenceNotRequested


@dataclass(frozen=True)
class ModuleSelectionEvidence:
    module: Path
    matches: tuple[SelectionMatch, ...]


@dataclass(frozen=True)
class LiveSelection:
    """Use landing branches and the current full-run reads."""


LIVE_SELECTION = LiveSelection()


@dataclass(frozen=True)
class SelectionReplay:
    """Use the supplied base and full-run reads."""

    reads: Mapping[str, ModuleReadRecord]
    original_repo: Path
    git_env: Mapping[str, str]


class UnresolvedRepositoryScan(RepositoryScan):
    """A scan that uses the repository root because its path is unknown."""


def record_hours(newest: datetime) -> int:
    """Give the whole hours since the newest full run with read records."""
    return int((datetime.now(UTC) - newest) / timedelta(hours=1))


@dataclass(frozen=True)
class RecordsFresh:
    """The newest full run is within the age limit; its reads replace unresolved folder scans."""

    newest: datetime
    limit_hours: int

    def age_hours(self) -> int:
        return record_hours(self.newest)


@dataclass(frozen=True)
class RecordsTooOld:
    """The newest full run is past the age limit; the gate runs the full suite."""

    newest: datetime
    limit_hours: int

    def age_hours(self) -> int:
        return record_hours(self.newest)

    def reason(self) -> str:
        return f"read records are {self.age_hours()} h old; limit {self.limit_hours} h"


@dataclass(frozen=True)
class NoFullRunRecord:
    """No full run has read records; the gate runs the full suite."""

    limit_hours: int

    def reason(self) -> str:
        return "no full run has read records for an ancestor of HEAD"


@dataclass(frozen=True)
class RecordAgeNotRead:
    """The selection read no record age: no change, or a replay that supplies its own reads."""


RECORD_AGE_NOT_READ: Final = RecordAgeNotRead()
type RecordAge = RecordsFresh | RecordsTooOld | NoFullRunRecord | RecordAgeNotRead


@dataclass(frozen=True)
class AffectedSelection:
    base: CertifiedBase
    changed_files: tuple[str, ...]
    modules: tuple[Path, ...]
    run: SelectionRun | SelectionNotRun = field(default_factory=SelectionNotRun, compare=False)
    evidence: tuple[ModuleSelectionEvidence, ...] = field(default=(), compare=False)
    records: RecordAge = field(default=RECORD_AGE_NOT_READ, compare=False)
    inputs: str = field(default="", compare=False)


@dataclass(frozen=True)
class EarlySelection:
    """The test modules that a gate selected before it asked for a place."""

    inputs: str
    modules: tuple[str, ...]


class NoEarlySelection(Enum):
    ABSENT = auto()


NO_EARLY_SELECTION: Final = NoEarlySelection.ABSENT


def write_early_selection(path: Path, repo: Path, selection: AffectedSelection) -> None:
    names = [module.relative_to(repo).as_posix() for module in selection.modules]
    write_text_atomic(path, json.dumps([selection.inputs, names]))


def read_early_selection(path: Path) -> EarlySelection | NoEarlySelection:
    """Read the saved modules. A missing or unusable file makes the gate select after the grant."""
    try:
        inputs, names = cast(tuple[object, object], json.loads(path.read_text(encoding="utf-8")))
        if not isinstance(inputs, str):
            return NO_EARLY_SELECTION
        return EarlySelection(inputs, scan_strings(names))
    except (OSError, ValueError, TypeError):
        return NO_EARLY_SELECTION


@dataclass(frozen=True)
class FullSuite:
    reason: str
    run: SelectionRun | SelectionNotRun = field(default_factory=SelectionNotRun, compare=False)


class GraphError(Exception):
    """Git or source cannot establish a safe dependency graph."""


def git_output(repo: Path, *arguments: str, env: Mapping[str, str] | None = None) -> str:
    result = subprocess.run(["git", "-C", str(repo), *arguments],
                            capture_output=True, text=True, errors="replace", check=False, env=env)
    if result.returncode:
        raise GraphError(result.stderr.strip() or f"git {' '.join(arguments)} failed")
    return result.stdout


# Bump the extractor version whenever source-fact semantics change.
CACHE_FORMAT_VERSION = 4
EXTRACTOR_VERSION = 11
FACT_CACHE_NAME = f"affected-module-facts-{CACHE_FORMAT_VERSION}-{EXTRACTOR_VERSION}.sqlite"


def indexed_files(repo: Path, *, env: Mapping[str, str] | None = None) -> tuple[set[str], dict[str, str]]:
    tracked: set[str] = set()
    blobs: dict[str, str] = {}
    for entry in git_output(repo, "ls-files", "--stage", "-z", env=env).split("\0"):
        if not entry:
            continue
        metadata, path = entry.split("\t", 1)
        mode, blob, stage = metadata.split()
        if stage != "0":
            raise GraphError(f"unmerged index entry: {path}")
        tracked.add(path)
        # A symlink's blob hashes its target name, not the text we read through it.
        if mode in {"100644", "100755"}:
            blobs[path] = blob
    return tracked, blobs


def encoded_scan_path(value: ScanPath | UnrootedPath) -> object:
    if isinstance(value, UnrootedPath):
        return None
    match value.root:
        case SourceFileRoot():
            root = ["file"]
        case AbsolutePathRoot(path):
            root = ["absolute", path]
        case ParameterRoot(name):
            root = ["parameter", name]
        case ImportedRoot(target):
            root = ["import", target]
    return [root, value.parts]


def scan_strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(part, str) for part in cast(list[object], value)):
        raise ValueError("invalid scan strings")
    return tuple(cast(list[str], value))


def scan_rows(value: object, length: int) -> Iterator[list[object]]:
    if not isinstance(value, list):
        raise ValueError("invalid scan rows")
    for row in cast(list[object], value):
        if not isinstance(row, list) or len(cast(list[object], row)) != length:
            raise ValueError("invalid scan row")
        yield cast(list[object], row)


def decoded_scan_path(value: object) -> ScanPath | UnrootedPath:
    if value is None:
        return UnrootedPath()
    if not isinstance(value, list) or len(cast(list[object], value)) != 2:
        raise ValueError("invalid scan path")
    root, parts = cast(list[object], value)
    names = scan_strings(root)
    origin: SourceFileRoot | AbsolutePathRoot | ParameterRoot | ImportedRoot
    if names == ("file",):
        origin = SourceFileRoot()
    elif len(names) == 2 and names[0] == "absolute":
        origin = AbsolutePathRoot(names[1])
    elif len(names) == 2 and names[0] == "parameter":
        origin = ParameterRoot(names[1])
    elif len(names) == 2 and names[0] == "import":
        origin = ImportedRoot(names[1])
    else:
        raise ValueError("invalid scan root")
    return ScanPath(origin, scan_strings(parts))


def decoded_scan_scopes(value: object, encoded_paths: object, encoded_bindings: object) -> tuple[ScanScope, ...]:
    if not isinstance(encoded_paths, list):
        raise ValueError("invalid scan paths")
    directories = tuple(decoded_scan_path(path) for path in cast(list[object], encoded_paths))

    def directory_at(index: object) -> ScanPath | UnrootedPath:
        if not isinstance(index, int) or not 0 <= index < len(directories):
            raise ValueError("invalid scan path index")
        return directories[index]

    if not isinstance(encoded_bindings, list):
        raise ValueError("invalid scan bindings")
    bindings: list[SourceBindings] = []
    for encoded in cast(list[object], encoded_bindings):
        paths: list[tuple[str, ScanPath | UnrootedPath]] = []
        for key, path in scan_rows(encoded, 2):
            if not isinstance(key, str):
                raise ValueError("invalid scan binding")
            paths.append((key, directory_at(path)))
        bindings.append(tuple(paths))

    result: list[ScanScope] = []
    for name, parameters, binding, scans, calls in scan_rows(value, 5):
        if not isinstance(name, str):
            raise ValueError("invalid scan scope name")
        if type(binding) is not int or not 0 <= binding < len(bindings):
            raise ValueError("invalid scan binding index")
        patterns: list[ScanPattern] = []
        for path, pattern, recursive in scan_rows(scans, 3):
            directory = directory_at(path)
            if not isinstance(pattern, str) or not isinstance(recursive, bool):
                raise ValueError("invalid scan pattern")
            patterns.append(ScanPattern(directory, pattern, recursive))
        invocations: list[ScanCall] = []
        for target, arguments, keywords in scan_rows(calls, 3):
            if not isinstance(target, str) or not isinstance(arguments, list):
                raise ValueError("invalid scan call")
            named: list[tuple[str, ScanPath | UnrootedPath]] = []
            for key, path in scan_rows(keywords, 2):
                if not isinstance(key, str):
                    raise ValueError("invalid scan keyword")
                named.append((key, directory_at(path)))
            invocations.append(ScanCall(target, tuple(directory_at(path) for path in cast(list[object], arguments)), tuple(named)))
        result.append(ScanScope(name, scan_strings(parameters), bindings[binding], tuple(patterns), tuple(invocations)))
    return tuple(result)


def encoded_scans(scopes: tuple[ScanScope, ...]) -> tuple[list[object], list[object], list[object]]:
    # Store each scan path once per blob, including repeated call arguments.
    paths: dict[ScanPath | UnrootedPath, int] = {}
    bindings: dict[SourceBindings, int] = {}

    def path_index(path: ScanPath | UnrootedPath) -> int:
        return paths.setdefault(path, len(paths))

    rows: list[object] = [
        [scope.name, scope.parameters,
         bindings.setdefault(scope.bindings, len(bindings)),
         [[path_index(scan.directory), scan.pattern, scan.recursive] for scan in scope.scans],
         [[call.target, [path_index(path) for path in call.arguments],
           [[name, path_index(path)] for name, path in call.keywords]] for call in scope.calls]]
        for scope in scopes
    ]
    binding_rows: list[object] = []
    for binding in bindings:
        binding_rows.append([[name, path_index(path)] for name, path in binding])
    return rows, [encoded_scan_path(path) for path in paths], binding_rows


def decoded_facts(value: object) -> SourceFacts:
    if not isinstance(value, dict):
        raise ValueError("invalid source facts")
    row = cast(dict[str, object], value)
    imports, tokens, config_reads = row.get("imports"), row.get("tokens"), row.get("config_reads")
    syntax_error = row.get("syntax_error")
    if (not isinstance(imports, list) or not isinstance(tokens, list)
            or not all(isinstance(token, str) for token in cast(list[object], tokens))
            or not isinstance(config_reads, list)
            or not all(isinstance(name, str) for name in cast(list[object], config_reads))
            or syntax_error is not None and not isinstance(syntax_error, str)):
        raise ValueError("invalid source facts fields")
    decoded: list[tuple[int, str, tuple[str, ...]]] = []
    for item in cast(list[object], imports):
        if not isinstance(item, list) or len(cast(list[object], item)) != 3:
            raise ValueError("invalid source import")
        level, module, names = cast(list[object], item)
        if (not isinstance(level, int) or level < 0 or not isinstance(module, str)
                or not isinstance(names, list)
                or not all(isinstance(name, str) for name in cast(list[object], names))):
            raise ValueError("invalid source import fields")
        decoded.append((level, module, tuple(cast(list[str], names))))
    syntax = InvalidPython(syntax_error) if isinstance(syntax_error, str) else ValidPython()
    return SourceFacts(tuple(decoded), frozenset(cast(list[str], tokens)), frozenset(cast(list[str], config_reads)),
                       syntax, decoded_scan_scopes(row.get("scan_scopes"), row.get("scan_paths"), row.get("scan_bindings")))


def read_fact_cache(path: Path) -> dict[str, SourceFacts] | None:
    try:
        uri = path.absolute().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as database:
            versions = cast(list[tuple[int, int]], database.execute("SELECT format, extractor FROM cache_version").fetchall())
            if versions != [(CACHE_FORMAT_VERSION, EXTRACTOR_VERSION)]:
                return None
            status = cast(tuple[str] | None, database.execute("PRAGMA quick_check(1)").fetchone())
            if status != ("ok",):
                return None
            rows = cast(Iterator[tuple[object, object, object]],
                        database.execute("SELECT blob, payload, digest FROM facts"))
            result: dict[str, SourceFacts] = {}
            for blob, payload, digest in rows:
                if not isinstance(blob, str) or not isinstance(payload, bytes) or not isinstance(digest, bytes):
                    return None
                if fact_digest(blob, payload) != digest:
                    return None
                result[blob] = decoded_facts(cast(object, json.loads(payload)))
            return result
    except (OSError, ValueError, RecursionError, sqlite3.Error):
        return None


def fact_digest(blob: str, payload: bytes) -> bytes:
    digest = sha256(blob.encode("utf-8") + b"\0")
    digest.update(payload)
    return digest.digest()


def fact_row(blob: str, facts: SourceFacts) -> tuple[str, bytes, bytes]:
    scopes, paths, bindings = encoded_scans(facts.scan_scopes)
    payload = json.dumps({"imports": facts.imports, "tokens": sorted(facts.tokens),
                          "config_reads": sorted(facts.config_reads),
                          "scan_scopes": scopes, "scan_paths": paths, "scan_bindings": bindings,
                          "syntax_error": facts.syntax.message if isinstance(facts.syntax, InvalidPython) else None},
                         separators=(",", ":")).encode("utf-8")
    return blob, payload, fact_digest(blob, payload)


def write_fact_cache(path: Path, facts: dict[str, SourceFacts], published: set[str] | None,
                     retained: set[str]) -> bool:
    original = published if published is not None else set[str]()
    current = facts.keys() & retained
    added = current - original
    removed = original - current
    saved = False
    try:
        with tempfile.TemporaryDirectory(prefix=".affected-facts-", dir=path.parent) as directory:
            temporary = Path(directory) / path.name
            if published is not None:
                _ = shutil.copyfile(path, temporary)
            with closing(sqlite3.connect(temporary, timeout=0)) as database, database:
                if published is None:
                    _ = database.execute("CREATE TABLE cache_version (format INTEGER NOT NULL, extractor INTEGER NOT NULL)")
                    _ = database.execute("INSERT INTO cache_version VALUES (?, ?)", (CACHE_FORMAT_VERSION, EXTRACTOR_VERSION))
                    _ = database.execute("CREATE TABLE facts (blob TEXT PRIMARY KEY, payload BLOB NOT NULL, "
                                         + "digest BLOB NOT NULL) WITHOUT ROWID")
                _ = database.executemany("DELETE FROM facts WHERE blob = ?", ((blob,) for blob in removed))
                _ = database.executemany("INSERT INTO facts VALUES (?, ?, ?)", (fact_row(blob, facts[blob]) for blob in added))
            os.replace(temporary, path)
            saved = True
    except (OSError, sqlite3.Error):
        # A cleanup error after replacement leaves the new snapshot published.
        pass
    return saved


@dataclass
class FactCache:
    facts: dict[str, SourceFacts]
    writable_path: Path | None = None
    published: set[str] | None = None
    run: SelectionRun | None = None

    def retain(self, blobs: set[str]) -> None:
        if self.writable_path is not None and (self.facts.keys() & blobs) != self.published:
            saved = write_fact_cache(self.writable_path, self.facts, self.published, blobs)
            if self.run is not None:
                self.run.lock = FactCacheLock.PUBLISHED if saved else FactCacheLock.PUBLISH_FAILED


@contextmanager
def fact_cache(state_dir: Path | None, run: SelectionRun | None = None) -> Generator[FactCache]:
    if state_dir is None:
        yield FactCache({})
        return

    path = state_dir / FACT_CACHE_NAME
    with ExitStack() as stack:
        writable_path: Path | None = None
        lock_result = FactCacheLock.UNAVAILABLE
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            lock = stack.enter_context(path.with_suffix(".lock").open("ab"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            writable_path = path
            lock_result = FactCacheLock.TAKEN
        except BlockingIOError:
            lock_result = FactCacheLock.BUSY
        except OSError:
            # Readers can use either published snapshot during an atomic replace.
            pass
        started = monotonic()
        snapshot = read_fact_cache(path)
        if run is not None:
            run.cache_read_s = monotonic() - started
            if lock_result is FactCacheLock.BUSY and snapshot is not None:
                lock_result = FactCacheLock.BUSY_SNAPSHOT
            run.lock = lock_result
        published = set(snapshot) if writable_path is not None and snapshot is not None else None
        yield FactCache(snapshot if snapshot is not None else {}, writable_path, published, run)


def module_dependencies(module: str, tracked: set[str]) -> set[str]:
    parts = module.split(".")
    prefix = "/".join(parts)
    candidates = {f"{prefix}.py", f"{prefix}/__init__.py"}
    candidates.update("/".join(parts[:index]) + "/__init__.py" for index in range(1, len(parts)))
    return candidates & tracked


def revision_entries(repo: Path, revision: str, *, directories: bool = False,
                     env: Mapping[str, str] | None = None) -> dict[str, TreeEntry]:
    options = ("-rzt", "--full-tree") if directories else ("-rz",)
    result = subprocess.run(["git", "-C", str(repo), "ls-tree", *options, revision],
                            capture_output=True, check=False, env=env)
    if result.returncode:
        raise GraphError(os.fsdecode(result.stderr).strip() or "git ls-tree failed")
    entries: dict[str, TreeEntry] = {}
    for row in result.stdout.split(b"\0"):
        if row:
            metadata, path = row.split(b"\t", 1)
            mode, kind, object_id = metadata.decode("ascii").split()
            entries[os.fsdecode(path)] = TreeEntry(mode, kind, object_id)
    return entries


def revision_files(repo: Path, revision: str, *, env: Mapping[str, str] | None = None) -> dict[str, str]:
    return {path: entry.object for path, entry in revision_entries(repo, revision, env=env).items()
            if entry.kind == "blob"}


def blob_texts(repo: Path, blobs: set[str], *, env: Mapping[str, str] | None = None) -> dict[str, str]:
    try:
        result = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"],
                                input=("\n".join(sorted(blobs)) + "\n").encode(), capture_output=True, check=False, env=env)
    except OSError as error:
        raise GraphError(str(error)) from error
    if result.returncode:
        raise GraphError(result.stderr.decode("utf-8", errors="replace").strip() or "git cat-file failed")
    replies = BytesIO(result.stdout)
    texts: dict[str, str] = {}
    for blob in sorted(blobs):
        reply = read_batch_blob(replies)
        if not isinstance(reply, GitBlob):
            raise GraphError(f"{blob}: invalid Git blob response")
        texts[blob] = reply.content.decode("utf-8")
    return texts


def dirty_paths(repo: Path) -> set[str]:
    return parse_status_z(git_output(repo, "--no-optional-locks", "status", "--porcelain", "-z", "--untracked-files=all"))


def worktree_files(repo: Path, dirty: set[str], *, env: Mapping[str, str] | None = None
                   ) -> tuple[set[str], dict[str, str]]:
    indexed, blobs = indexed_files(repo, env=env)
    paths = {path for path in indexed | dirty if path.endswith(".py")}
    return {path for path in paths if (repo / path).is_file()}, blobs


@dataclass(frozen=True)
class RepositoryDirectory:
    path: str


type ScanScopeKey = tuple[str, str]
type ResolvedDirectory = RepositoryDirectory | UnrootedPath | OutsideRepository
type ImportedBinding = tuple[ScanScopeKey, ScanPath | UnrootedPath]
type ScanBindings = frozenset[tuple[str, ResolvedDirectory]]
type ScanRequest = tuple[ScanScopeKey, ScanBindings, bool, frozenset[ScanScopeKey]]
type ScanTarget = tuple[str, ScanScope, dict[str, ResolvedDirectory], bool]


def resolve_absolute_scan_path(path: str, parts: tuple[str, ...]) -> Path | OutsideRepository:
    """Resolve the path. No file has a null character in its name, so such a path is outside the repository."""
    absolute = Path(path).joinpath(*parts)
    if "\0" in str(absolute):
        # A later parent step can remove the part with the null character.
        absolute = Path(posixpath.normpath(absolute))
        if "\0" in str(absolute):
            return OutsideRepository()
    return absolute.resolve()


def unresolved_scan_paths(facts: dict[str, SourceFacts]) -> bool:
    """Check whether pruning could suppress an error from path resolution."""
    checked: set[ScanPath] = set()
    for source in facts.values():
        for scope in source.scan_scopes:
            paths = chain((path for _, path in scope.bindings), (scan.directory for scan in scope.scans),
                          (path for call in scope.calls for path in call.arguments),
                          (path for call in scope.calls for _, path in call.keywords))
            for value in paths:
                if isinstance(value, ScanPath) and isinstance(value.root, AbsolutePathRoot) and value not in checked:
                    try:
                        _ = resolve_absolute_scan_path(value.root.path, value.parts)
                    except (OSError, ValueError):
                        return True
                    checked.add(value)
    return False


def scan_components(predecessors: dict[ScanScopeKey, set[ScanScopeKey]],
                    successors: dict[ScanScopeKey, set[ScanScopeKey]],
                    roots: set[ScanScopeKey]) -> dict[ScanScopeKey, frozenset[ScanScopeKey]]:
    """Find components of scopes that can reach a scan."""
    finished: list[ScanScopeKey] = []
    visited: set[ScanScopeKey] = set()
    for root in roots:
        if root in visited:
            continue
        visited.add(root)
        stack = [(root, iter(predecessors[root]))]
        while stack:
            key, edges = stack[-1]
            parent = next(edges, None)
            if parent is None:
                finished.append(key)
                _ = stack.pop()
            elif parent not in visited:
                visited.add(parent)
                stack.append((parent, iter(predecessors[parent])))

    components: dict[ScanScopeKey, frozenset[ScanScopeKey]] = {}
    for root in reversed(finished):
        if root not in visited:
            continue
        pending = [root]
        members = {root}
        visited.remove(root)
        while pending:
            key = pending.pop()
            new = successors[key] & visited
            visited.difference_update(new)
            members.update(new)
            pending.extend(new)
        component = frozenset(members)
        components.update((key, component) for key in component)
    return components


def repository_scan_graph(repo: Path, facts: dict[str, SourceFacts], bare_modules: dict[str, set[str]]
                          ) -> dict[str, frozenset[RepositoryScan]]:
    """Resolve scoped scans without following imports beyond a called helper."""
    repository_root = repo.resolve()
    scopes = {path: {scope.name: scope for scope in source.scan_scopes} for path, source in facts.items()}

    def find_symbols(source: str, target: str) -> Iterator[ScanScopeKey]:
        level = len(target) - len(target.lstrip("."))
        parts = target.lstrip(".").split(".")
        if level:
            parents = Path(source).parent.parts
            parts = [*parents[:len(parents) - level + 1], *parts]
        if parts[0] != "scripts":
            for path in sorted(bare_modules.get(parts[0], set())):
                yield path, ".".join(parts[1:])
        for size in range(len(parts), 0, -1):
            prefix = "/".join(parts[:size])
            found = [path for path in (prefix + ".py", prefix + "/__init__.py") if path in scopes]
            if found:
                for path in found:
                    yield path, ".".join(parts[size:])
                return

    @cache
    def symbols(source: str, target: str) -> tuple[ScanScopeKey, ...]:
        return tuple(find_symbols(source, target))

    def imported_bindings(source: str, target: str, seen: set[ScanScopeKey]) -> Iterator[ImportedBinding]:
        for key in symbols(source, target):
            if key in seen:
                continue
            path, name = key
            parent, _, member = name.rpartition(".")
            scope = scopes[path].get(parent)
            if scope is not None and (binding := dict(scope.bindings).get(member)) is not None:
                yield key, binding

    def directory(source: str, value: ScanPath | UnrootedPath,
                  parameters: dict[str, ResolvedDirectory]) -> ResolvedDirectory:
        if isinstance(value, UnrootedPath):
            return value
        seen: set[ScanScopeKey] = set()
        stack: list[tuple[ScanScopeKey, tuple[str, ...], Iterator[ImportedBinding]]] = []
        while True:
            parts: tuple[str, ...] | None = None
            candidates: Iterator[ImportedBinding] | None = None
            origin: ResolvedDirectory = UnrootedPath()
            if isinstance(value, ScanPath):
                parts = value.parts
                match value.root:
                    case SourceFileRoot():
                        origin = RepositoryDirectory(source)
                    case AbsolutePathRoot(path):
                        absolute = resolve_absolute_scan_path(path, parts)
                        if isinstance(absolute, OutsideRepository):
                            origin = absolute
                        else:
                            try:
                                origin = RepositoryDirectory(absolute.relative_to(repository_root).as_posix())
                            except ValueError:
                                origin = OutsideRepository()
                        parts = None
                    case ParameterRoot(name):
                        origin = parameters.get(name, OutsideRepository())
                    case ImportedRoot(target):
                        candidates = imported_bindings(source, target, seen)

            while True:
                if candidates is not None and not isinstance(origin, RepositoryDirectory):
                    candidate = next(candidates, None)
                    if candidate is not None:
                        key, value = candidate
                        assert parts is not None
                        stack.append((key, parts, candidates))
                        seen.add(key)
                        source = key[0]
                        parameters = {}
                        break
                if isinstance(origin, RepositoryDirectory) and parts is not None:
                    # Check each suffix before the parent uses this directory.
                    path = posixpath.normpath(posixpath.join(origin.path, *parts))
                    if path == ".." or path.startswith(("../", "/")):
                        origin = OutsideRepository()
                    else:
                        origin = RepositoryDirectory(path)
                if not stack:
                    return origin
                key, parts, candidates = stack.pop()
                seen.remove(key)

    def direct_scans(source: str, scope: ScanScope, parameters: dict[str, ResolvedDirectory]) -> Iterator[RepositoryScan]:
        for scan in scope.scans:
            root = directory(source, scan.directory, parameters)
            if isinstance(root, UnrootedPath):
                yield UnresolvedRepositoryScan(".", scan.pattern, True)
            elif isinstance(root, RepositoryDirectory):
                yield RepositoryScan(root.path, scan.pattern, scan.recursive)

    def scan_arguments(source: str, call: ScanCall, parameters: dict[str, ResolvedDirectory]
                       ) -> tuple[list[ResolvedDirectory], dict[str, ResolvedDirectory]]:
        arguments = [directory(source, value, parameters) for value in call.arguments]
        keywords = {name: directory(source, value, parameters) for name, value in call.keywords}
        return arguments, keywords

    if (unresolved_scan_paths(facts)
            or any(len(source.scan_scopes) != len(scopes[path]) for path, source in facts.items())):
        def all_scan_targets(source: str, scope: ScanScope, parameters: dict[str, ResolvedDirectory],
                             follow_imports: bool) -> Iterator[ScanTarget]:
            for call in scope.calls:
                arguments, keywords = scan_arguments(source, call, parameters)
                local = call.target in scopes[source]
                targets: tuple[ScanScopeKey, ...] = ((source, call.target),) if local else ()
                if not local and follow_imports and any(isinstance(value, RepositoryDirectory)
                                                        for value in (*arguments, *keywords.values())):
                    targets = symbols(source, call.target)
                for path, name in targets:
                    callee = scopes[path].get(name)
                    if callee is not None:
                        bound = {**dict(zip(callee.parameters, arguments)), **keywords}
                        yield path, callee, bound, follow_imports and local

        def all_called_scans(source: str, scope: ScanScope) -> set[RepositoryScan]:
            result: set[RepositoryScan] = set()
            visited: set[ScanScopeKey] = set()
            stack: list[tuple[ScanScopeKey, Iterator[ScanTarget]]] = []

            def visit(path: str, scope: ScanScope, parameters: dict[str, ResolvedDirectory], follow_imports: bool) -> None:
                key = path, scope.name
                if key not in visited:
                    visited.add(key)
                    result.update(direct_scans(path, scope, parameters))
                    stack.append((key, all_scan_targets(path, scope, parameters, follow_imports)))

            visit(source, scope, {}, True)
            while stack:
                key, targets = stack[-1]
                target = next(targets, None)
                if target is None:
                    _ = stack.pop()
                    visited.remove(key)
                else:
                    visit(*target)
            return result

        return {path: frozenset(scan for scope in source.scan_scopes for scan in all_called_scans(path, scope))
                for path, source in facts.items()}

    all_scopes = {(path, scope.name): scope for path, names in scopes.items() for scope in names.values()}
    predecessors: dict[ScanScopeKey, set[ScanScopeKey]] = {key: set() for key in all_scopes}
    successors: dict[ScanScopeKey, set[ScanScopeKey]] = {key: set() for key in all_scopes}
    calls: dict[ScanScopeKey, list[tuple[ScanCall, bool, tuple[ScanScopeKey, ...]]]] = {}
    for key, scope in all_scopes.items():
        source = key[0]
        resolved: list[tuple[ScanCall, bool, tuple[ScanScopeKey, ...]]] = []
        for call in scope.calls:
            local = call.target in scopes[source]
            targets = (((source, call.target),) if local else
                       tuple(target for target in symbols(source, call.target) if target in all_scopes))
            if targets:
                resolved.append((call, local, targets))
                successors[key].update(targets)
                for target in targets:
                    predecessors[target].add(key)
        if resolved:
            calls[key] = resolved
    components = scan_components(predecessors, successors, {key for key, scope in all_scopes.items() if scope.scans})
    calls = {key: [(call, local, reachable) for call, local, targets in invocations
                   if (reachable := tuple(target for target in targets if target in components))]
             for key, invocations in calls.items() if key in components}

    def scan_requests(key: ScanScopeKey, parameters: dict[str, ResolvedDirectory],
                      follow_imports: bool, seen: frozenset[ScanScopeKey]) -> Iterator[ScanRequest]:
        source = key[0]
        seen = seen | {key}
        for call, local, targets in calls.get(key, ()):
            if not local and not follow_imports:
                continue
            arguments, keywords = scan_arguments(source, call, parameters)
            if not local and not any(isinstance(value, RepositoryDirectory) for value in (*arguments, *keywords.values())):
                continue
            for target in targets:
                if target not in seen:
                    bound = {**dict(zip(all_scopes[target].parameters, arguments)), **keywords}
                    # A path can return to a visited scope only within the same component.
                    yield target, frozenset(bound.items()), follow_imports and local, seen & components[target]

    results: dict[ScanRequest, frozenset[RepositoryScan]] = {}

    def scan_frame(request: ScanRequest) -> tuple[ScanRequest, set[RepositoryScan], Iterator[ScanRequest]]:
        key, bindings, follow_imports, seen = request
        parameters = dict(bindings)
        return (request, set(direct_scans(key[0], all_scopes[key], parameters)),
                scan_requests(key, parameters, follow_imports, seen))

    def called_scans(request: ScanRequest) -> frozenset[RepositoryScan]:
        if request in results:
            return results[request]
        stack = [scan_frame(request)]
        while stack:
            current, scans, children = stack[-1]
            child = next(children, None)
            if child is None:
                results[current] = frozenset(scans)
                _ = stack.pop()
                if stack:
                    stack[-1][1].update(scans)
            elif child in results:
                scans.update(results[child])
            else:
                stack.append(scan_frame(child))
        return results[request]

    no_bindings: ScanBindings = frozenset()
    no_visited: frozenset[ScanScopeKey] = frozenset()
    graph = {path: frozenset(scan for scope in source.scan_scopes
                             if (key := (path, scope.name)) in components
                             for scan in called_scans((key, no_bindings, True, no_visited)))
             for path, source in facts.items()}
    return graph


def pool_fact_paths(sources: list[str], blobs: dict[str, str], dirty: set[str],
                    cached: dict[str, SourceFacts]) -> list[str]:
    """Keep the first path for each uncached blob and every dirty path."""
    seen: set[str] = set()
    missing: list[str] = []
    for path in sources:
        blob = blobs.get(path) if path not in dirty else None
        if blob is not None:
            if blob in cached or blob in seen:
                continue
            seen.add(blob)
        missing.append(path)
    return missing


@contextmanager
def extraction_time(run: SelectionRun | None) -> Generator[None]:
    started = monotonic()
    try:
        yield
    finally:
        if run is not None:
            run.extraction_s += monotonic() - started


def extraction_slices(sources: list[tuple[str, str]], processes: int) -> list[list[IndexedSource]]:
    slices: list[list[IndexedSource]] = [[] for _ in range(processes)]
    loads = [(0, 0, index) for index in range(processes)]
    indexed = [(index, path, text) for index, (path, text) in enumerate(sources)]
    for item in sorted(indexed, key=lambda source: len(source[2]), reverse=True):
        length, count, index = loads[0]
        slices[index].append(item)
        _ = heapreplace(loads, (length + len(item[2]), count + 1, index))
    return slices


def extract_slices(sources: list[tuple[str, str]], processes: int) -> dict[str, ExtractionResult]:
    context = get_context("spawn")
    workers: list[BaseProcess] = []
    pending: dict[Connection, list[IndexedSource]] = {}
    results: dict[int, ExtractionResult] = {}
    joined = False
    with ExitStack() as pipes:
        try:
            try:
                for batch in extraction_slices(sources, processes):
                    with cancellation.defer_cleanup_signals():
                        parent, child = cast(tuple[Connection, Connection], context.Pipe())
                        with child:
                            _ = pipes.enter_context(parent)
                            worker = context.Process(target=extract_slice, args=(child,))
                            worker.start()
                            workers.append(worker)
                        pending[parent] = batch
            except OSError:
                return {}

            for connection, batch in list(pending.items()):
                try:
                    connection.send(batch)
                except OSError:
                    connection.close()
                    del pending[connection]

            while pending:
                for connection in cast(list[Connection], wait(pending)):
                    batch = pending.pop(connection)
                    with connection:
                        try:
                            extracted = cast(list[tuple[int, ExtractionResult]], connection.recv())
                        except (EOFError, OSError):
                            # Each pipe has one writer. A short result affects only this slice.
                            continue
                    if len(extracted) == len(batch):
                        results.update(extracted)
            for worker in workers:
                worker.join()
            joined = True
        finally:
            with cancellation.defer_cleanup_signals():
                if not joined:
                    for worker in workers:
                        worker.kill()
                    for worker in workers:
                        worker.join()
                for worker in workers:
                    worker.close()
    return {path: results[index] for index, (path, _) in enumerate(sources) if index in results}


def pooled_fact_reader(paths: list[str], read_source: Callable[[str], str], processes: int,
                       run: SelectionRun | None) -> Callable[[str], SourceFacts]:
    prepared: dict[str, str | OSError | UnicodeError] = {}
    sources: list[tuple[str, str]] = []
    with extraction_time(run):
        for path in paths:
            try:
                source = read_source(path)
            except (OSError, UnicodeError) as error:
                prepared[path] = error
                break
            prepared[path] = source
            sources.append((path, source))
        results = extract_slices(sources, processes) if len(sources) >= processes * 2 else {}

    def read_facts(path: str) -> SourceFacts:
        source = prepared[path]
        if not isinstance(source, str):
            raise source
        if run is not None:
            run.extracted_files += 1
        result = results.pop(path, None)
        if isinstance(result, Exception):
            raise result
        if result is not None:
            return result
        with extraction_time(run):
            return extract_facts(source, path)

    return read_facts


CHECKOUT_HELPER = "scripts/lib/checkout_test_support.py"
GATE_SOURCE = "scripts/production/gate.py"


def local_gate_import(text: str) -> bool:
    """Require one local gate import and no reference to the function elsewhere in the helper."""
    if text.count("run_gate_test_fixture") != 1:
        return False
    tree = ast.parse(text)
    imports = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
               and any(alias.name.split(".")[-1] == "gate" for alias in node.names)]
    return (len(imports) == 1 and isinstance(imports[0], ast.ImportFrom)
            and imports[0].module == "scripts.production"
            and any(isinstance(node, ast.FunctionDef) and node.name == "run_gate_test_fixture"
                    and imports[0] in node.body and not node.decorator_list for node in tree.body))


def imports_other_helpers(facts: SourceFacts) -> bool:
    """Keep module imports, wildcard imports and aliases of the gate function."""
    if any("run_gate_test_fixture" in token for token in facts.tokens):
        return False
    direct = False
    for level, module, names in facts.imports:
        if not level and module == "scripts.lib.checkout_test_support" and names:
            if "*" in names or "run_gate_test_fixture" in names:
                return False
            direct = True
        elif "checkout_test_support" in module.split(".") or "checkout_test_support" in names:
            return False
    return direct


def fixture_text(text: str, source: str) -> str:
    """Exclude sample imports and sender doubles. Keep other occurrences in the same file."""
    data = bytearray(text, "utf-8")
    offsets = [0]
    for line in data.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))

    def omit(node: ast.expr) -> None:
        if node.end_lineno is not None and node.end_col_offset is not None:
            start = offsets[node.lineno - 1] + node.col_offset
            end = offsets[node.end_lineno - 1] + node.end_col_offset
            data[start:end] = b" " * (end - start)

    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Call) and node.args:
            function = ast.unparse(node.func)
            first = node.args[0]
            if function == "self.write" and source.endswith("/test_affected_modules.py") and len(node.args) == 2:
                content = node.args[1]
                values = (content.body, content.orelse) if isinstance(content, ast.IfExp) else (content,)
                for value in values:
                    if (isinstance(value, ast.Constant) and isinstance(value.value, str)
                            and value.value.startswith(("from scripts.", "import scripts."))):
                        omit(value)
            elif function == "subprocess.CompletedProcess" and ast.unparse(first) == "['send.py']":
                omit(first)
            elif function == "subprocess.TimeoutExpired" and ast.unparse(first) == "'send.py'":
                omit(first)
            elif function in ("patch", "mock.patch") and ast.unparse(first).endswith(".session_send_argv'"):
                for keyword in node.keywords:
                    if keyword.arg == "return_value" and ast.unparse(keyword.value) == "['send.py']":
                        omit(keyword.value)
            elif function == "self.executable" and ast.unparse(first) == "self.bin / 'send.py'":
                omit(first)
            elif function == "mock.patch.object" and len(node.args) == 3 and ast.unparse(node.args[1]) == "'SEND_SCRIPT'":
                if ast.unparse(node.args[2]) == "self.bin / 'send.py'":
                    omit(node.args[2])
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            if (ast.unparse(node.targets[0]) == "self.env['MERGE_CHECKPOINT_SEND']"
                    and ast.unparse(node.value) == "str(self.bin / 'send.py')"):
                omit(node.value)
        elif (isinstance(node, ast.For) and isinstance(node.iter, ast.Tuple)
              and any("self.write(self.bin / name, PY_TOOL_STUB" in ast.unparse(stmt) for stmt in node.body)):
            for item in node.iter.elts:
                if isinstance(item, ast.Constant) and item.value == "send.py":
                    omit(item)
    if source.endswith("/gate_test_support.py"):
        data = data.replace(b'if name == "send.py":', b'if name == "":')
    return data.decode()


def graph_for_files(repo: Path, paths: set[str], blobs: dict[str, str], dirty: set[str],
                    cached: dict[str, SourceFacts], *, worktree: bool, run: SelectionRun | None = None,
                    processes: int = 1, input_mode: LiveSelection | SelectionReplay = LIVE_SELECTION,
                    ) -> SourceGraph:
    bare_modules: dict[str, set[str]] = defaultdict(set)
    for path in paths:
        name = Path(path).parent.name if Path(path).name == "__init__.py" else Path(path).stem
        bare_modules[name].add(path)
    sources = sorted(paths)
    texts: dict[str, str] = {}
    if not worktree:
        missing = {blobs[path] for path in sources if path in blobs and blobs[path] not in cached}
        if missing:
            with extraction_time(run):
                try:
                    if isinstance(input_mode, SelectionReplay):
                        texts = blob_texts(repo, missing, env=input_mode.git_env)
                    else:
                        texts = blob_texts(repo, missing)
                except (GraphError, OSError, ValueError):
                    if run is not None:
                        run.cache_misses += len(missing)
                    raise

    def read_source(path: str) -> str:
        return (repo / path).read_text(encoding="utf-8") if worktree else texts[blobs[path]]

    def read_facts(path: str) -> SourceFacts:
        with extraction_time(run):
            text = read_source(path)
            if run is not None:
                run.extracted_files += 1
            return extract_facts(text, path)

    external = set(sys.stdlib_module_names) | set(packages_distributions())
    graph: dict[str, set[str]] = {}
    tokens: dict[str, frozenset[str]] = {}
    config_reads: dict[str, frozenset[str]] = {}
    scan_facts: dict[str, SourceFacts] = {}
    facts_for_path = read_facts
    minimum_pool_misses = processes * 2
    if processes > 1 and len(sources) >= minimum_pool_misses:
        missing_paths = pool_fact_paths(sources, blobs, dirty, cached)
        if len(missing_paths) >= minimum_pool_misses:
            facts_for_path = pooled_fact_reader(missing_paths, read_source, processes, run)
    for path in sources:
        blob = blobs.get(path) if path not in dirty else None
        facts = cached.get(blob) if blob is not None else None
        if facts is None:
            if run is not None:
                run.cache_misses += 1
            facts = facts_for_path(path)
            if blob is not None:
                cached[blob] = facts
        elif run is not None:
            run.cache_hits += 1
        if isinstance(facts.syntax, InvalidPython) and is_test_module(path):
            raise SyntaxError(f"{facts.syntax.message} ({path})")
        if worktree:
            tokens[path] = facts.tokens
            if ("send.py" in facts.tokens and isinstance(facts.syntax, ValidPython)
                    and (is_test_module(path) or path.endswith("_test_support.py"))):
                tokens[path] = path_tokens(fixture_text(read_source(path), path))
            config_reads[path] = facts.config_reads
        scan_facts[path] = facts
        dependencies: set[str] = set()
        for level, module, names in facts.imports:
            if level:
                parents = Path(path).parent.parts
                module = ".".join((*parents[:len(parents) - level + 1], *module.split("."))).rstrip(".")
            for imported in (module, *(f"{module}.{name}" for name in names)):
                root = imported.split(".")[0]
                if root == "scripts" or root and root not in external:
                    imported_paths = module_dependencies(imported, paths)
                    if root != "scripts":
                        imported_paths.update(bare_modules.get(root, set()))
                    dependencies.update(imported_paths)

        dependencies.discard(path)
        graph[path] = dependencies
    if (worktree and GATE_SOURCE in graph.get(CHECKOUT_HELPER, set())
            and isinstance(scan_facts[CHECKOUT_HELPER].syntax, ValidPython)
            and local_gate_import(read_source(CHECKOUT_HELPER))):
        # Put the local dependency on each possible caller, including intermediate fixtures.
        graph[CHECKOUT_HELPER].remove(GATE_SOURCE)
        for source, dependencies in graph.items():
            if CHECKOUT_HELPER in dependencies and not imports_other_helpers(scan_facts[source]):
                dependencies.add(GATE_SOURCE)
    scan_repo = input_mode.original_repo if isinstance(input_mode, SelectionReplay) else repo
    scans = repository_scan_graph(scan_repo, scan_facts, bare_modules) if worktree or unresolved_scan_paths(scan_facts) else {}
    return SourceGraph(graph, tokens, config_reads, scans)


# Replay indexes can predate the commit and read fields. Keep their historical query.
MODULE_HISTORY_SQL = (
    "WITH eligible AS NOT MATERIALIZED (SELECT id, started_at FROM gate_runs "
    + "WHERE selection = 'full' AND aborted = 0 AND host IS NOT ?), latest AS (SELECT "
    + "(SELECT id FROM eligible WHERE "
    + "EXISTS (SELECT 1 FROM gate_modules AS recorded WHERE recorded.run_id = eligible.id "
    + "AND recorded.config_reads IS NOT NULL) ORDER BY started_at DESC, id DESC LIMIT 1) AS config_gate, "
    + "(SELECT id FROM eligible WHERE "
    + "EXISTS (SELECT 1 FROM gate_modules AS recorded WHERE recorded.run_id = eligible.id "
    + "AND recorded.folder_scans_set IS NOT NULL) ORDER BY started_at DESC, id DESC LIMIT 1) AS folder_gate, "
    + "(SELECT id FROM eligible WHERE "
    + "EXISTS (SELECT 1 FROM gate_modules AS recorded WHERE recorded.run_id = eligible.id "
    + "AND recorded.content_reads_set IS NOT NULL) ORDER BY started_at DESC, id DESC LIMIT 1) AS content_gate) "
    + "SELECT suite, module, CASE WHEN run_id = config_gate THEN config_reads END, "
    + "CASE WHEN run_id = folder_gate THEN folders.value END, "
    + "CASE WHEN run_id = content_gate THEN contents.value END FROM latest CROSS JOIN gate_modules "
    + "LEFT JOIN gate_read_sets AS folders ON folders.id = folder_scans_set "
    + "LEFT JOIN gate_read_sets AS contents ON contents.id = content_reads_set "
    + "WHERE run_id IN (config_gate, folder_gate, content_gate) ORDER BY suite, module, attempt"
)


NEWEST_FULL_RUN_SQL = """
    SELECT id, epoch_microseconds(started_at) AS started FROM gate_runs AS eligible
    WHERE selection = 'full' AND aborted = 0 AND host IS NOT ? AND is_ancestor(sha)
      AND EXISTS (SELECT 1 FROM gate_modules WHERE run_id = eligible.id AND content_reads_set IS NOT NULL)
    ORDER BY started DESC, id DESC LIMIT 1
"""


@dataclass(frozen=True)
class LatestReads:
    """The newest full-run read records and the age of the newest file-read record."""

    reads: dict[str, ModuleReadRecord]
    records: RecordsFresh | RecordsTooOld | NoFullRunRecord


def latest_module_reads(repo: Path, limit_hours: int, now: datetime) -> LatestReads:
    """Use one ancestor gate for all read fields, the age check and the start of later observations."""
    from scripts.buildlog import index

    ancestors = set(git_output(repo, "rev-list", "HEAD").splitlines())
    with index.gate_history_reader() as connection:
        connection.create_function("is_ancestor", 1, ancestors.__contains__, deterministic=True)
        connection.create_function("epoch_microseconds", 1, index.epoch_microseconds, deterministic=True)
        _ = connection.execute("BEGIN")
        row = cast(tuple[str, int | None] | None,
                   connection.execute(NEWEST_FULL_RUN_SQL, (MAC_LINUX_TARGET,)).fetchone())
        if row is None or row[1] is None:
            return LatestReads({}, NoFullRunRecord(limit_hours))
        newest = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=row[1])
        if now - newest > timedelta(hours=limit_hours):
            return LatestReads({}, RecordsTooOld(newest, limit_hours))
        return LatestReads(full_run_reads(connection, baseline=row[0]), RecordsFresh(newest, limit_hours))


@dataclass(frozen=True)
class NoCompletionCutoff:
    pass


@dataclass(frozen=True)
class CompletedBefore:
    instant: datetime


NO_COMPLETION_CUTOFF: Final = NoCompletionCutoff()


def affected_read_rows(connection: sqlite3.Connection, cutoff: NoCompletionCutoff | CompletedBefore,
                       baseline: str | None
                       ) -> list[tuple[str, str, str, str, str]]:
    """Use complete, successful module runs after the last full gate with file reads."""
    # Older replay indexes cannot distinguish successful runs from incomplete ones.
    if connection.execute("SELECT 1 FROM pragma_table_info('gate_runs') WHERE name = 'dirty'").fetchone() is None:
        return []
    before = ""
    parameters: tuple[str, ...] = (MAC_LINUX_TARGET,)
    if baseline is not None:
        before = "AND (r.id = ? OR (r.selection = 'affected' AND is_ancestor(r.sha)))"
        parameters += (baseline,)
    elif isinstance(cutoff, CompletedBefore):
        before = "AND epoch_microseconds(r.ended_at) < epoch_microseconds(?)"
        parameters += (cutoff.instant.isoformat(),)
    query = f"""
        WITH eligible AS NOT MATERIALIZED (
            SELECT r.id, r.started_at, r.ended_at, r.selection, r.status, r.dirty FROM gate_runs r
            WHERE r.aborted = 0 AND r.host IS NOT ? {before}
        ), baseline AS (
            SELECT ended_at FROM eligible AS f WHERE selection = 'full'
            AND EXISTS (SELECT 1 FROM gate_modules WHERE run_id = f.id AND content_reads_set IS NOT NULL)
            ORDER BY started_at DESC, id DESC LIMIT 1
        )
        SELECT m.suite, m.module, m.config_reads, folders.value, contents.value
        FROM baseline CROSS JOIN eligible AS a CROSS JOIN gate_modules AS m
        JOIN gate_read_sets AS folders ON folders.id = m.folder_scans_set
        JOIN gate_read_sets AS contents ON contents.id = m.content_reads_set
        WHERE a.selection = 'affected' AND a.status = 0 AND a.dirty = 0
          AND a.started_at >= baseline.ended_at AND m.run_id = a.id
          AND m.status = 0 AND m.config_reads IS NOT NULL
    """
    return cast(list[tuple[str, str, str, str, str]], connection.execute(query, parameters).fetchall())


def full_run_reads(connection: sqlite3.Connection, *, baseline: str | None = None,
                   completed_before: NoCompletionCutoff | CompletedBefore = NO_COMPLETION_CUTOFF
                   ) -> dict[str, ModuleReadRecord]:
    query = MODULE_HISTORY_SQL
    parameters = (MAC_LINUX_TARGET,)
    if baseline is not None:
        query = """
            SELECT suite, module, config_reads, folders.value, contents.value FROM gate_modules
            LEFT JOIN gate_read_sets AS folders ON folders.id = folder_scans_set
            LEFT JOIN gate_read_sets AS contents ON contents.id = content_reads_set
            WHERE run_id = ? ORDER BY suite, module, attempt
        """
        parameters = (baseline,)
    elif isinstance(completed_before, CompletedBefore):
        from scripts.buildlog.index import epoch_microseconds

        connection.create_function("epoch_microseconds", 1, epoch_microseconds, deterministic=True)
        query = query.replace("AND host IS NOT ?", "AND host IS NOT ? "
                              + "AND epoch_microseconds(ended_at) < epoch_microseconds(?)", 1)
        parameters = (MAC_LINUX_TARGET, completed_before.instant.isoformat())
    rows = cast(list[tuple[str, str, str | None, str | None, str | None]],
                connection.execute(query, parameters).fetchall())
    recorded: dict[str, ModuleReadRecord] = {}
    empty = ModuleReadRecord(NoConfigReadRecord(), NoFolderScanRecord(), NoContentReadRecord())

    def merge(path: str, config_json: str | None, folder_json: str | None, content_json: str | None) -> None:
        reads = module_read_record(json.loads(config_json) if config_json is not None else None,
                                   json.loads(folder_json) if folder_json is not None else None,
                                   json.loads(content_json) if content_json is not None else None)
        previous = recorded.get(path, empty)
        configs = previous.config_reads
        if isinstance(reads.config_reads, RecordedConfigReads):
            stems = reads.config_reads.stems
            if isinstance(configs, RecordedConfigReads):
                stems |= configs.stems
            configs = RecordedConfigReads(stems)
        folders = previous.folder_scans
        if isinstance(reads.folder_scans, RecordedFolderScans):
            scans = reads.folder_scans.folders
            if isinstance(folders, RecordedFolderScans):
                scans |= folders.folders
            folders = RecordedFolderScans(scans)
        contents = previous.content_reads
        if isinstance(reads.content_reads, RecordedContentReads):
            paths = reads.content_reads.paths
            if isinstance(contents, RecordedContentReads):
                paths |= contents.paths
            contents = RecordedContentReads(paths)
        recorded[path] = ModuleReadRecord(configs, folders, contents)

    for suite, module, config_json, folder_json, content_json in rows:
        merge(f"scripts/{suite}/{module}", config_json, folder_json, content_json)

    # Preserve known full-gate fields. Combine later observations only for gaps.
    full = recorded.copy()
    for suite, module, config_text, folder_text, content_text in affected_read_rows(connection, completed_before, baseline):
        path = f"scripts/{suite}/{module}"
        known = full.get(path, empty)
        if (isinstance(known.config_reads, NoConfigReadRecord) or isinstance(known.folder_scans, NoFolderScanRecord)
                or isinstance(known.content_reads, NoContentReadRecord)):
            merge(path, config_text if isinstance(known.config_reads, NoConfigReadRecord) else None,
                  folder_text if isinstance(known.folder_scans, NoFolderScanRecord) else None,
                  content_text if isinstance(known.content_reads, NoContentReadRecord) else None)
    return recorded


def changed_path_parents(repo: Path, changed: set[str], base_paths: set[str]) -> dict[str, set[str]]:
    """Map each listed folder to the added or removed paths that affect it."""
    directories = {"."}
    for path in base_paths:
        directories.update(parent.as_posix() for parent in Path(path).parents)
    parents: dict[str, set[str]] = defaultdict(set)
    for path in changed:
        if path in base_paths and os.path.lexists(repo / path):
            continue
        parent = Path(path).parent
        while parent.as_posix() not in directories:
            parent = parent.parent
        parents[parent.as_posix()].add(path)
        parent = Path(path).parent
        while parent != Path(".") and not (repo / parent).is_dir():
            parent = parent.parent
        parents[parent.as_posix()].add(path)
    return parents


def folder_paths(folder: ListedDirectory | RecursiveDirectory | WholeRepository, changed: Iterable[str],
                 parents: Mapping[str, set[str]]) -> Iterable[str]:
    match folder:
        case WholeRepository():
            return changed
        case ListedDirectory(directory):
            return parents.get(directory, ())
        case RecursiveDirectory(prefix):
            return (path for path in changed if path == prefix or path.startswith(prefix + "/"))


MODULE_INPUT_VERSION: Final = 4
MODULE_RUNNER_FILES: Final = (
    "scripts/aws_target/gate_box.py",
    *TEST_STARTUP_FILES,
    "scripts/production/gate.py",
    "scripts/test_times/module_run.py",
)


@dataclass(frozen=True)
class ModuleInputKey:
    version: int
    digest: str


def _used_read_path(path: str) -> bool:
    return not any(part in {"", ".", ".."} for part in path.split("/")) and not any(
        char in path for char in ("\0", "\r", "\n"))


@dataclass(frozen=True)
class ModuleInputTree:
    """Share the tree, folder digests and live config digests across modules."""

    entries: Mapping[str, TreeEntry]
    parents: Mapping[str, set[str]]
    repository: Path
    config_directory: Path
    repository_config: Path
    _folder_hashes: dict[str, str] = field(default_factory=dict, init=False, repr=False, compare=False)
    _config_hashes: dict[Path, tuple[conf.ConfigurationStamp, str | UnknownModuleInput]] = field(
        default_factory=dict, init=False, repr=False, compare=False)
    _config_blob_hashes: dict[str, str | UnknownModuleInput] = field(
        default_factory=dict, init=False, repr=False, compare=False)

    @classmethod
    def read(cls, repo: Path, revision: str, config_directory: Path) -> ModuleInputTree | UnknownModuleInput:
        from scripts.test_times.module_run import UnknownModuleInput

        if not revision or revision.startswith("-"):
            return UnknownModuleInput.UNKNOWN
        try:
            entries = revision_entries(repo, revision, directories=True)
            repository = repo.resolve()
            live = config_directory.resolve()
            fallback = (repo / "config").resolve()
        except (GraphError, OSError, RuntimeError, ValueError):
            return UnknownModuleInput.UNKNOWN
        parents: dict[str, set[str]] = defaultdict(set)
        for path in entries:
            parents[path.rpartition("/")[0] or "."].add(path)
        return cls(entries, parents, repository, live, fallback)

    def folder_hash(self, marker: str) -> str | UnknownModuleInput:
        from scripts.test_times.module_run import UnknownModuleInput

        if marker in self._folder_hashes:
            return self._folder_hashes[marker]
        if marker == "/**":
            folder = WholeRepository()
        elif marker == "/":
            folder = ListedDirectory(".")
        else:
            path = marker.removesuffix("/**") if marker.endswith("/**") else marker[:-1]
            entry = self.entries.get(path)
            if not _used_read_path(path) or entry is None or entry.kind != "tree":
                return UnknownModuleInput.UNKNOWN
            folder = RecursiveDirectory(path) if marker.endswith("/**") else ListedDirectory(path)
        members = folder_paths(folder, self.entries.keys(), self.parents)
        # A listing uses entry names and modes. File bodies have their own read entries.
        listing = [(name, self.entries[name].mode) for name in sorted(members)]
        digest = sha256(json.dumps(listing).encode()).hexdigest()
        self._folder_hashes[marker] = digest
        return digest

    def config_hash(self, filename: str) -> str | NoLiveConfig | UnknownModuleInput:
        from scripts.test_times.module_run import NoLiveConfig, live_config_hash

        if self.config_directory == self.repository_config:
            return NoLiveConfig.MISSING
        return live_config_hash(self.config_directory / filename, self._config_hashes)

    def config_source_hash(self, source: conf_reads.ConfigInput) -> str | NoLiveConfig | UnknownModuleInput:
        from scripts.test_times.module_run import UnknownModuleInput

        path = source.path
        if not _used_read_path(path):
            return UnknownModuleInput.UNKNOWN
        if source.location == "live":
            if path != f"{source.stem}.conf":
                return UnknownModuleInput.UNKNOWN
            path = f"config/{path}"
        entry = self.entries.get(path)
        if entry is None or entry.mode not in {"100644", "100755"}:
            return UnknownModuleInput.UNKNOWN
        if source.location == "live" and self.config_directory != self.repository_config:
            return self.config_hash(source.path)
        if (digest := self._config_blob_hashes.get(entry.object)) is not None:
            return digest
        try:
            blob = subprocess.run(["git", "-C", str(self.repository), "cat-file", "blob", entry.object],
                                  capture_output=True, check=True)
            has_override = conf.may_have_host_override(blob.stdout.decode("utf-8"))
        except (OSError, UnicodeError, subprocess.SubprocessError):
            return UnknownModuleInput.UNKNOWN
        digest = UnknownModuleInput.UNKNOWN if has_override else sha256(blob.stdout).hexdigest()
        self._config_blob_hashes[entry.object] = digest
        return digest


def module_input_key(candidate: ModuleInputTree | UnknownModuleInput, module: str,
                     used_reads: object, config_reads: object, profile: ModuleToolProfile | UnknownModuleInput
                     ) -> ModuleInputKey | UnknownModuleInput:
    """Hash a module's recorded inputs on the candidate tree."""
    from scripts.test_times.module_run import UnknownModuleInput

    unknown = UnknownModuleInput.UNKNOWN
    if (isinstance(candidate, UnknownModuleInput) or isinstance(profile, UnknownModuleInput)
            or not profile.complete() or not _used_read_path(module) or not is_test_module(module)):
        return unknown
    try:
        reads = module_read_record(config_reads, None, used_reads)
    except ValueError:
        return unknown
    if not isinstance(reads.content_reads, RecordedContentReads) or not isinstance(reads.config_reads, RecordedConfigReads):
        return unknown

    policy = conf_reads.lookup_policy()
    sources: list[conf_reads.ConfigInput] = []
    stems: set[str] = set()
    for row in sorted(reads.config_reads.stems):
        if row.startswith(conf_reads.INPUT_PREFIX):
            try:
                source = conf_reads.parse_input(row)
            except (ValueError, RecursionError):
                return unknown
            if source.policy != policy or candidate.config_source_hash(source) != source.digest:
                return unknown
            sources.append(source)
        elif row.startswith("@"):
            return unknown
        else:
            stems.add(row)
    if {source.stem for source in sources} != stems:
        return unknown

    files: list[tuple[str, str, str]] = []
    folders: list[tuple[str, str]] = []
    for path in sorted(reads.content_reads.paths | {module, *MODULE_RUNNER_FILES}):
        if path.endswith(("/", "/**")):
            digest = candidate.folder_hash(path)
            if isinstance(digest, UnknownModuleInput):
                return unknown
            folders.append((path, digest))
        else:
            entry = candidate.entries.get(path)
            if not _used_read_path(path) or entry is None or entry.mode not in {"100644", "100755"}:
                return unknown
            files.append((path, entry.mode, entry.object))

    configs: list[tuple[str, str, str]] = []
    for stem in sorted(stems):
        if (not _used_read_path(stem) or "/" in stem or stem.endswith(".conf")
                or f"{stem.upper().replace('-', '_')}_CONFIG_FILE" in os.environ):
            return unknown
        filename = f"{stem}.conf"
        fallback = candidate.entries.get(f"config/{filename}")
        if fallback is not None and fallback.mode not in {"100644", "100755"}:
            return unknown
        live = candidate.config_hash(filename)
        if isinstance(live, UnknownModuleInput):
            return unknown
        configs.append((stem, live if isinstance(live, str) else "", fallback.object if fallback is not None else ""))

    inputs = (MODULE_INPUT_VERSION, module, files, folders, configs, sources, policy, profile.host, profile.versions,
              profile.python_launcher, profile.python_interpreter, profile.nix_profile,
              profile.controller)
    return ModuleInputKey(MODULE_INPUT_VERSION, sha256(json.dumps(inputs).encode()).hexdigest())


def source_blobs(paths: set[str], blobs: dict[str, str]) -> set[str]:
    return {blob for path, blob in blobs.items() if path in paths}


def dependency_graph(repo: Path, *, state_dir: Path | None = None
                     ) -> tuple[dict[str, set[str]], dict[str, frozenset[str]]]:
    dirty = dirty_paths(repo)
    paths, blobs = worktree_files(repo, dirty)
    with fact_cache(state_dir) as cached:
        result = graph_for_files(repo, paths, blobs, dirty, cached.facts, worktree=True)
        cached.retain(source_blobs(paths | dirty, blobs))
    return result.imports, result.tokens


def folder_names_of(paths: set[str]) -> dict[str, set[str]]:
    folder_names: dict[str, set[str]] = defaultdict(set)
    for path in paths:
        parent = str(Path(path).parent)
        if parent != ".":
            folder_names[parent].add(Path(path).name)
    return folder_names


def names_path(tokens: frozenset[str], source: str, paths: set[str],
               folder_names: dict[str, set[str]], matches: set[str] | None = None) -> bool:
    """Match a complete path, or a file name with its folder."""
    if not tokens.isdisjoint(paths):
        if matches is None:
            return True
        matches.update(tokens & paths)
    parent = source.rpartition("/")[0]
    for folder, names in folder_names.items():
        if not tokens.isdisjoint(names) and (parent == folder or folder.rsplit("/", 1)[-1] in tokens):
            if matches is None:
                return True
            matches.update(f"{folder}/{name}" for name in tokens & names)
    return bool(matches)


def fixture_sources(imports: dict[str, set[str]], path: str) -> set[str]:
    """Include imported test fixtures and their imported test fixtures."""
    pending = [path]
    seen: set[str] = set()
    while pending:
        source = pending.pop()
        if source in seen:
            continue
        seen.add(source)
        pending.extend(dependency for dependency in imports.get(source, set())
                       if dependency.endswith("_test_support.py") or is_test_module(dependency))
    return seen


def declared_scan_roots(repo: Path, modules: Sequence[Path], words: Sequence[str]) -> dict[str, frozenset[str]]:
    """Validate declared repository paths for live gate modules."""
    live_modules = {module.relative_to(repo).as_posix() for module in modules
                    if is_test_module(module.name) and module.is_file()}
    roots: dict[str, set[str]] = defaultdict(set)
    for word in words:
        if word.count(":") != 1:
            raise ValueError(f"invalid scan_roots entry {word!r}: expected exactly one ':'")
        module, folder = word.split(":")
        module_path, folder_path = PurePosixPath(module), PurePosixPath(folder)
        if not module.endswith(".py") or module_path.is_absolute() or ".." in module_path.parts:
            raise ValueError(f"invalid scan_roots entry {word!r}: expected a relative test module path")
        module_name = f"scripts/{module_path.as_posix()}"
        if module_name not in live_modules:
            raise ValueError(f"invalid scan_roots entry {word!r}: test module is not a live gate module")
        if not folder or folder_path.is_absolute() or ".." in folder_path.parts:
            raise ValueError(f"invalid scan_roots entry {word!r}: expected a relative repository path")
        if not (repo / folder_path).exists():
            raise ValueError(f"invalid scan_roots entry {word!r}: repository path does not exist")
        roots[module_name].add(folder_path.as_posix())
    return {module: frozenset(folders) for module, folders in roots.items()}


def repository_scan_matches(scan: RepositoryScan, changed: set[str]) -> Iterator[str]:
    pattern = "**/" + scan.pattern if scan.recursive else scan.pattern
    for path in changed:
        try:
            relative = PurePosixPath(path).relative_to(scan.directory)
        except ValueError:
            continue
        if relative.full_match(pattern):
            yield path


def is_script(repo: Path, path: str) -> bool:
    """A non-Python file under scripts/ that ends in .sh or has an execute bit."""
    return (path.startswith("scripts/") and not path.endswith(".py")
            and (path.endswith(".sh") or os.access(repo / path, os.X_OK)))


def calls_script(tokens: frozenset[str], caller: str, targets: set[str],
                 folder_names: dict[str, set[str]]) -> bool:
    """Shell calls also prefix a full path or a sibling name with a variable."""
    if names_path(tokens, caller, targets, folder_names):
        return True
    siblings = folder_names.get(str(Path(caller).parent), set())
    names = {Path(target).name for target in targets}
    for token in tokens:
        _, slash, name = token.rpartition("/")
        if slash and name in names and (name in siblings
                                        or any(token.endswith(f"/{target}") for target in targets)):
            return True
    return False


def script_callers(repo: Path, candidates: set[str], changed: set[str], *,
                   origins: dict[str, set[str]] | None = None) -> set[str]:
    """Return the changed scripts and every script that calls one, directly or through others."""
    found = {path for path in changed if is_script(repo, path)}
    if not found:
        return found
    scripts = {path: path_tokens((repo / path).read_text(encoding="utf-8", errors="replace"))
               for path in candidates if is_script(repo, path) and (repo / path).is_file()}
    pending = set(found)
    while pending:
        folder_names = folder_names_of(pending)
        pending = {caller for caller, tokens in scripts.items()
                   if caller not in found and calls_script(tokens, caller, pending, folder_names)}
        found |= pending
    if origins is not None:
        for target in found & changed:
            origins[target] = {target}
        edges: dict[str, set[str]] = {}
        for target in found:
            folder_names = folder_names_of({target})
            edges[target] = {caller for caller in (found & scripts.keys()) - {target}
                             if calls_script(scripts[caller], caller, {target}, folder_names)}
        pending = set(origins)
        while pending:
            target = pending.pop()
            for caller in edges[target]:
                inherited = origins.setdefault(caller, set())
                if not origins[target] <= inherited:
                    inherited.update(origins[target])
                    pending.add(caller)
    return found


@dataclass
class AffectedEvidence:
    graph: SourceGraph
    changed: set[str]
    removed: set[str]
    old_imports: dict[str, set[str]]
    named: set[str]
    folder_names: dict[str, set[str]]
    script_origins: dict[str, set[str]]
    declarations: dict[str, frozenset[str]]
    config_paths_by_stem: dict[str, set[str]]
    recorded_paths: set[str]
    content_paths: set[str]
    listed_parents: dict[str, set[str]]
    has_folder_records: bool
    has_content_records: bool

    @cached_property
    def changed_runner_files(self) -> frozenset[str]:
        """The changed files that every test process loads through its runner or its Python startup."""
        return frozenset(TEST_RUNNER_FILES) & self.changed

    @cached_property
    def changed_module_names(self) -> dict[str, str]:
        return {path: path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
                for path in self.changed if path.endswith(".py")}

    def matches(self, path: str, reads: ModuleReadRecord, evidence: SelectionEvidence) -> bool:
        if path in self.changed:
            if evidence is SKIP_EVIDENCE:
                return True
            evidence.append(SelectionMatch(EvidenceKind.CHANGED_MODULE, path, path, ""))
        if self.changed_runner_files:
            if evidence is SKIP_EVIDENCE:
                return True
            evidence.extend(SelectionMatch(EvidenceKind.TEST_RUNNER_FILE, target, path, "")
                            for target in self.changed_runner_files)
        if self.removed and (historical := self.old_imports.get(path, set()) & self.removed):
            if evidence is SKIP_EVIDENCE:
                return True
            evidence.extend(SelectionMatch(EvidenceKind.IMPORT, target, path, "import in the base")
                            for target in historical)
        sources = fixture_sources(self.graph.imports, path)
        for source in sources:
            if source != path and source in self.changed:
                if evidence is SKIP_EVIDENCE:
                    return True
                evidence.append(SelectionMatch(EvidenceKind.FIXTURE_IMPORT, source, source, "changed fixture"))
            imported = self.graph.imports.get(source, set())
            tokens = self.graph.tokens.get(source, frozenset())
            if ("scripts/lib/module_budget.py" in imported
                    and any(token.rpartition(".")[2] == "loaded_modules" for token in tokens)):
                for script in imported:
                    stated = self.graph.tokens.get(script, frozenset())
                    for changed, name in self.changed_module_names.items():
                        # A package file also runs when the script loads a module of the package.
                        if name in stated or (changed.endswith("/__init__.py")
                                              and any(token.startswith(name + ".") for token in stated)):
                            if evidence is SKIP_EVIDENCE:
                                return True
                            evidence.append(SelectionMatch(EvidenceKind.NAMED_PATH, changed, script, name))
            if evidence is SKIP_EVIDENCE:
                if not self.named.isdisjoint(imported) or names_path(tokens, source, self.named, self.folder_names):
                    return True
                continue
            kind = EvidenceKind.IMPORT if source == path else EvidenceKind.FIXTURE_IMPORT
            self.include_named(evidence, kind, source, imported & self.named)
            named: set[str] = set()
            if names_path(tokens, source, self.named, self.folder_names, named):
                self.include_named(evidence, EvidenceKind.NAMED_PATH, source, named)
        if self.scan_matches(path, sources, reads, evidence):
            return True
        return self.read_matches(path, sources, reads, evidence)

    def include_named(self, evidence: list[SelectionMatch], kind: EvidenceKind,
                      source: str, targets: set[str]) -> None:
        for target in targets:
            for changed in self.script_origins.get(target, {target}):
                evidence.append(SelectionMatch(kind, changed, source, target if changed != target else ""))

    def scan_matches(self, path: str, sources: set[str], reads: ModuleReadRecord,
                     evidence: SelectionEvidence) -> bool:
        if path in self.declarations:
            for root in self.declarations[path]:
                for target in self.changed:
                    if PurePosixPath(target).is_relative_to(root):
                        if evidence is SKIP_EVIDENCE:
                            return True
                        evidence.append(SelectionMatch(EvidenceKind.SCAN_ROOT, target, path, root))
            return False
        recorded = self.reads_replace_unresolved_scans(reads)
        for source in sources:
            for scan in self.graph.repository_scans.get(source, frozenset()):
                if recorded and isinstance(scan, UnresolvedRepositoryScan):
                    continue
                for target in repository_scan_matches(scan, self.changed):
                    if evidence is SKIP_EVIDENCE:
                        return True
                    kind = (EvidenceKind.UNRESOLVED_SCAN if isinstance(scan, UnresolvedRepositoryScan)
                            else EvidenceKind.SCAN_ROOT)
                    detail = posixpath.join(scan.directory, "**" if scan.recursive else "", scan.pattern)
                    evidence.append(SelectionMatch(kind, target, source, detail))
        return False

    def reads_replace_unresolved_scans(self, reads: ModuleReadRecord) -> bool:
        """A record of the file and folder reads of a module replaces its unresolved folder scans."""
        return (isinstance(reads.content_reads, RecordedContentReads)
                and isinstance(reads.folder_scans, RecordedFolderScans))

    def read_matches(self, path: str, sources: set[str], reads: ModuleReadRecord,
                     evidence: SelectionEvidence) -> bool:
        if self.config_paths_by_stem and self.config_matches(path, sources, reads, evidence):
            return True
        if isinstance(reads.content_reads, RecordedContentReads):
            if evidence is SKIP_EVIDENCE and not self.recorded_paths.isdisjoint(reads.content_reads.paths):
                return True
            if evidence is not SKIP_EVIDENCE:
                evidence.extend(SelectionMatch(EvidenceKind.RECORDED_FILE, target, path, "")
                                for target in reads.content_reads.paths & self.recorded_paths)
        elif self.has_content_records and self.content_paths:
            if evidence is SKIP_EVIDENCE:
                return True
            evidence.extend(SelectionMatch(EvidenceKind.MISSING_RECORD, target, path, "file reads")
                            for target in self.content_paths)
        if path not in self.declarations and self.has_folder_records:
            if isinstance(reads.folder_scans, NoFolderScanRecord):
                if evidence is SKIP_EVIDENCE:
                    return True
                evidence.extend(SelectionMatch(EvidenceKind.MISSING_RECORD, target, path, "folder reads")
                                for target in self.changed)
            else:
                for folder in reads.folder_scans.folders:
                    for target in folder_paths(folder, self.changed, self.listed_parents):
                        if evidence is SKIP_EVIDENCE:
                            return True
                        match folder:
                            case WholeRepository():
                                detail = "**/*"
                            case ListedDirectory(directory):
                                detail = directory
                            case RecursiveDirectory(prefix):
                                detail = prefix + "/**/*"
                        evidence.append(SelectionMatch(EvidenceKind.RECORDED_FOLDER, target, path, detail))
        return evidence is not SKIP_EVIDENCE and bool(evidence)

    def config_matches(self, path: str, sources: set[str], reads: ModuleReadRecord,
                       evidence: SelectionEvidence) -> bool:
        configs = reads.config_reads
        paths = self.config_paths_by_stem
        if evidence is SKIP_EVIDENCE:
            return (isinstance(configs, NoConfigReadRecord) or not paths.keys().isdisjoint(configs.stems)
                    or any("*" in names or not paths.keys().isdisjoint(names)
                           for source in sources if (names := self.graph.config_reads.get(source))))
        for stem, targets in paths.items():
            if isinstance(configs, NoConfigReadRecord):
                evidence.extend(SelectionMatch(EvidenceKind.MISSING_RECORD, target, path, "config reads")
                                for target in targets)
            elif stem in configs.stems:
                evidence.extend(SelectionMatch(EvidenceKind.CONFIG_READ, target, path, "recorded config read")
                                for target in targets)
            for source in sources:
                names = self.graph.config_reads.get(source, frozenset())
                if stem in names or "*" in names:
                    evidence.extend(SelectionMatch(EvidenceKind.CONFIG_READ, target, source, "config name in source")
                                    for target in targets)
        return False


def sibling_matches(module: Path, patterns_by_path: Mapping[str, re.Pattern[str]]) -> Iterator[str]:
    text = module.read_text(encoding="utf-8")
    if module.name == "test_affected_modules.py" or "send.py" in text:
        text = fixture_text(text, module.as_posix())
    for path, pattern in patterns_by_path.items():
        if pattern.search(text):
            yield path


def selection_inputs(repo: Path, base: CertifiedBase, modules: Sequence[Path], changed: set[str],
                     declarations: Mapping[str, frozenset[str]], recorded: Mapping[str, ModuleReadRecord]) -> str:
    """Name everything that decides the selection of a clean checkout. Equal names give equal modules."""
    def values(record: RecordedConfigReads | RecordedFolderScans | RecordedContentReads | NoConfigReadRecord
               | NoFolderScanRecord | NoContentReadRecord) -> list[str]:
        match record:
            case RecordedConfigReads(entries) | RecordedFolderScans(entries) | RecordedContentReads(entries):
                return ["recorded", *sorted(map(repr, entries))]
            case _:
                return []

    reads = [(path, values(record.config_reads), values(record.folder_scans), values(record.content_reads))
             for path, record in sorted(recorded.items())]
    tree = git_output(repo, "rev-parse", "HEAD^{tree}").strip()
    names = sorted(module.relative_to(repo).as_posix() for module in modules)
    scans = [(path, sorted(roots)) for path, roots in sorted(declarations.items())]
    return sha256(json.dumps([tree, base.commit, names, sorted(changed), scans, reads]).encode()).hexdigest()


def select_affected(repo: Path, base: CertifiedBase | NoCertifiedBase,
                    modules: Sequence[Path], dirty: set[str], *,
                    state_dir: Path | None = None, explain: bool = False,
                    early: EarlySelection | NoEarlySelection = NO_EARLY_SELECTION,
                    input_mode: LiveSelection | SelectionReplay = LIVE_SELECTION) -> AffectedSelection | FullSuite:
    started = monotonic()
    run = SelectionRun()
    try:
        settings = conf.read("gate")
        declarations = declared_scan_roots(repo, modules, settings.values().get("scan_roots", "").split())
        candidates = {base.commit: base} if isinstance(base, CertifiedBase) else {}
        branches = settings.words("landing_branches") if isinstance(input_mode, LiveSelection) else ()
        for branch in branches:
            ancestor = subprocess.run(["git", "-C", str(repo), "merge-base", "HEAD",
                                       f"refs/remotes/origin/{branch}"],
                                      capture_output=True, text=True, check=False)
            if ancestor.returncode:
                continue
            commit = ancestor.stdout.strip()
            if commit not in candidates:
                at = git_output(repo, "show", "-s", "--format=%cI", commit).strip()
                candidates[commit] = CertifiedBase(commit, at)
        if not candidates:
            return FullSuite("no certified base", run)
        git, files, base_files, build_graph = git_output, worktree_files, revision_files, graph_for_files
        if isinstance(input_mode, SelectionReplay):
            git = partial(git_output, env=input_mode.git_env)
            files = partial(worktree_files, env=input_mode.git_env)
            base_files = partial(revision_files, env=input_mode.git_env)
            build_graph = partial(graph_for_files, input_mode=input_mode)
        differences: list[tuple[CertifiedBase, set[str]]] = []
        for candidate in candidates.values():
            changes = git(repo, "diff", "--name-only", "-z", "--no-renames", candidate.commit, "HEAD")
            differences.append((candidate, set(changes.split("\0")) - {""}))
        base, committed_changes = min(differences, key=lambda item: len(item[1]))
        changed = committed_changes | dirty
        recorded: Mapping[str, ModuleReadRecord] = {}
        records: RecordAge = RECORD_AGE_NOT_READ
        if changed and isinstance(input_mode, SelectionReplay):
            recorded = input_mode.reads
        elif changed:
            limit = settings.value("affected_tests.record_max_age_hours", conf.positive_whole)
            latest = latest_module_reads(repo, limit, datetime.now(UTC))
            recorded, records = latest.reads, latest.records
            if isinstance(records, (RecordsTooOld, NoFullRunRecord)):
                return FullSuite(records.reason(), run)
        inputs = ""
        if isinstance(input_mode, LiveSelection) and not dirty:
            inputs = selection_inputs(repo, base, modules, changed, declarations, recorded)
        if isinstance(early, EarlySelection) and early.inputs == inputs and inputs and not explain:
            return AffectedSelection(base, tuple(sorted(changed)), tuple(repo / name for name in early.modules),
                                     run, records=records, inputs=inputs)
        paths, blobs = files(repo, dirty)
        processes = settings.value("affected_tests.extract.processes", conf.positive_whole)
        with fact_cache(state_dir, run) as cached:
            with run.graph_build():
                graph = build_graph(repo, paths, blobs, dirty, cached.facts, worktree=True, run=run, processes=processes)
            config_paths = {path for path in changed if path.startswith("config/") and path.endswith(".conf")}
            has_folder_records = any(isinstance(reads.folder_scans, RecordedFolderScans) for reads in recorded.values())
            has_content_records = any(isinstance(reads.content_reads, RecordedContentReads) for reads in recorded.values())
            content_changes = {path for path in changed if not path.startswith("config/")}
            python = {path for path in changed if path.endswith(".py")}
            removed = {path for path in python if not (repo / path).is_file()}
            needs_base_blobs = has_folder_records or bool(removed)
            base_blobs: dict[str, str] = {}
            if needs_base_blobs or cached.published:
                try:
                    base_blobs = base_files(repo, base.commit)
                except (GraphError, OSError, ValueError):
                    if needs_base_blobs:
                        raise
            scanned_parents = changed_path_parents(repo, changed, set(base_blobs)) if has_folder_records else {}
            base_paths = {path for path in base_blobs if path.endswith(".py")}
            old_graph: dict[str, set[str]] = {}
            if removed:
                with run.graph_build():
                    old_graph = build_graph(repo, base_paths, base_blobs, set(), cached.facts,
                                                worktree=False, run=run, processes=processes).imports
            cached.retain(source_blobs(paths | dirty, blobs) | source_blobs(base_paths, base_blobs))
        siblings: dict[str, dict[str, re.Pattern[str]]] = defaultdict(dict)
        for source in python:
            if not is_test_module(source):
                sibling = Path(source)
                siblings[str(sibling.parent)][source] = re.compile(rf"\b{re.escape(sibling.stem)}\b")
        script_origins: dict[str, set[str]] = {}
        named = changed | script_callers(repo, set(blobs) | dirty, changed,
                                         origins=script_origins if explain else None)
        config_paths_by_stem: dict[str, set[str]] = defaultdict(set)
        for path in config_paths:
            config_paths_by_stem[Path(path).name.removesuffix(".conf")].add(path)
        evidence = AffectedEvidence(graph, changed, removed, old_graph, named, folder_names_of(named),
                                    script_origins, declarations, config_paths_by_stem, config_paths | content_changes,
                                    content_changes, scanned_parents, has_folder_records, has_content_records)
        selected: list[Path] = []
        explanations: list[ModuleSelectionEvidence] = []
        empty = ModuleReadRecord(NoConfigReadRecord(), NoFolderScanRecord(), NoContentReadRecord())
        for module in modules:
            path = module.relative_to(repo).as_posix()
            matches: SelectionEvidence = [] if explain else SKIP_EVIDENCE
            matched = evidence.matches(path, recorded.get(path, empty), matches)
            if not matched or matches is not SKIP_EVIDENCE:
                same_folder = siblings.get(path.rpartition("/")[0] or ".")
                if same_folder:
                    siblings_found = sibling_matches(module, same_folder)
                    if matches is SKIP_EVIDENCE:
                        matched = next(siblings_found, None) is not None
                    else:
                        try:
                            matches.extend(SelectionMatch(EvidenceKind.NAMED_PATH, source, path, "sibling name")
                                           for source in siblings_found)
                        except (OSError, UnicodeError):
                            if not matched:
                                raise
                        matched = bool(matches)
            if matched:
                selected.append(module)
                if matches is not SKIP_EVIDENCE:
                    explanations.append(ModuleSelectionEvidence(module, tuple(sorted(set(matches)))))
        return AffectedSelection(base, tuple(sorted(changed)), tuple(selected), run, tuple(explanations), records, inputs)
    except (GraphError, OSError, ValueError, SyntaxError, sqlite3.Error) as error:
        return FullSuite(f"graph error: {error}", run)
    finally:
        run.total_s = monotonic() - started
