"""Store immutable source facts and replace candidate partitions with their dependencies."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import cast

from scripts.style import candidate_generators as generators
from scripts.style.git_process import TreeEntry
from scripts.style.refill_inputs import RefillInputs, UnstoredFact, UnstoredTree, input_identity

# Increase this version when a scanner or a partition policy changes.
CANDIDATE_READER_VERSION = 2


def ignore_derived_writes(changes: int) -> None:
    """The caller does not use a connection-local source revision."""
    _ = changes


@dataclass(frozen=True)
class CandidatePartition:
    """An ordered enumeration with all inputs that can change its result."""

    key: str
    dependencies: tuple[tuple[str, str, str], ...]


@dataclass(frozen=True)
class ImmediateRefillWrites:
    """Publish each operation before its caller returns."""


_IMMEDIATE_REFILL_WRITES = ImmediateRefillWrites()


class RefillWriteBatch:
    """Collect derived writes without holding a source transaction during proofs."""

    def __init__(self) -> None:
        self.operations: list[Callable[[], None]] = []
        self.inputs: dict[tuple[str, str, str, int], str] = {}
        self.writing: bool = False

    def flush(self, facts: RefillFacts) -> None:
        if not self.operations:
            return
        with facts.publication():
            self.writing = True
            try:
                for operation in self.operations:
                    operation()
            finally:
                self.writing = False
        self.operations.clear()
        self.inputs.clear()


class RefillFacts:
    """Own source facts, candidate partitions, and candidate dependency edges."""

    def __init__(self, connection: sqlite3.Connection, object_store: str, catalog: str, *,
                 rust: bool = False,
                 on_derived_write: Callable[[int], None] = ignore_derived_writes,
                 writes: RefillWriteBatch | ImmediateRefillWrites = _IMMEDIATE_REFILL_WRITES) -> None:
        self.connection: sqlite3.Connection = connection
        self.rust: Callable[..., object] | None = self._request if rust else None
        self.object_store: str = object_store
        self.catalog: str = catalog
        self.used: dict[str, set[str]] = {}
        self.failed_reads: int = 0
        self.failed_blobs: set[str] = set()
        self.on_derived_write: Callable[[int], None] = on_derived_write
        self.writes: RefillWriteBatch | ImmediateRefillWrites = writes
        self._source_versions: tuple[tuple[str, int], ...] = ()

    def _request(self, action: str, *values: object) -> object:
        if action.startswith("save-") and not self.connection.in_transaction:
            _ = self.connection.execute("BEGIN IMMEDIATE")
        row = cast(tuple[str], self.connection.execute(
            "SELECT style_ticket_write(?,?)", (action, json.dumps(values))).fetchone())
        return cast(dict[str, object], json.loads(row[0]))["result"]

    def _missing_sources(self, blobs: tuple[str, ...]) -> tuple[str, ...]:
        if self.rust:
            return tuple(cast(list[str], self._request("lookup-sources", self.object_store,
                                                       CANDIDATE_READER_VERSION, blobs)))
        return tuple(blob for blob in blobs if isinstance(self.fact(blob, "source_text"), UnstoredFact))

    @contextmanager
    def publication(self) -> Generator[None]:
        """Publish derived facts without committing a caller's source transaction."""
        before = self.connection.total_changes
        account = not isinstance(self.writes, RefillWriteBatch) or not self.writes.writing
        try:
            if not self.connection.in_transaction:
                with self.connection:
                    # Take the write lock before a source version read starts a read transaction.
                    _ = self.connection.execute("BEGIN IMMEDIATE")
                    yield
                return
            _ = self.connection.execute("SAVEPOINT refill_publication")
            try:
                yield
                _ = self.connection.execute("RELEASE refill_publication")
            except BaseException:
                _ = self.connection.execute("ROLLBACK TO refill_publication")
                _ = self.connection.execute("RELEASE refill_publication")
                raise
        finally:
            if account:
                self.on_derived_write(self.connection.total_changes - before)

    def publish(self, operation: Callable[[], None]) -> None:
        """Queue one operation, or publish it immediately outside a maintained read."""
        if isinstance(self.writes, RefillWriteBatch):
            self.writes.operations.append(operation)
        else:
            with self.publication():
                operation()

    def publish_input(self, kind: str, identities: object, version: int, result: str) -> None:
        """Share a pending immutable fact before the batch commits."""
        if isinstance(self.writes, RefillWriteBatch):
            key = (self.object_store, kind, input_identity(identities), version)
            if key in self.writes.inputs:
                return
            self.writes.inputs[key] = result
        self.publish(lambda: self.store_input(kind, identities, version, result))

    def source_versions(self) -> tuple[tuple[str, int], ...]:
        if self.rust:
            versions = tuple((table, version) for table, version in cast(
                list[tuple[str, int]], self._request("lookup-versions")))
        else:
            versions = tuple(cast(list[tuple[str, int]], self.connection.execute(
                "SELECT source_table,version FROM refill_tables ORDER BY source_table").fetchall()))
        # Queued writes share one copy of unchanged versions instead of one copy each.
        if versions == self._source_versions:
            return self._source_versions
        self._source_versions = versions
        return versions

    def observe_sources(self) -> None:
        """Acknowledge versions whose triggers already marked dependent rows."""
        def publish() -> None:
            if self.rust:
                _ = self._request("save-versions")
                return
            _ = self.connection.execute(
                "UPDATE refill_tables SET applied_version=version WHERE applied_version<>version")
        self.publish(publish)

    def dependencies(self, table: str, key: str, edges: tuple[tuple[str, str, str], ...]) -> None:
        """Replace the stored edges of one consumer row. A Git object never changes, so no trigger reads its edge: the
        consumer row keeps its objects in its own `objects` column, and this stores no `git_object` edge.
        Unchanged edges stay as they are, so a recalculation with the same sources writes no page (List 203)."""
        wanted = {(kind, source): identity for kind, source, identity in edges if kind != "git_object"}
        stored = cast(list[tuple[str, str, str]], self.connection.execute(
            "SELECT source_kind,source_key,source_identity FROM refill_dependencies WHERE consumer_table=? AND consumer_key=?",
            (table, key)).fetchall())
        if {(kind, source): identity for kind, source, identity in stored} == wanted:
            return
        _ = self.connection.execute(
            "DELETE FROM refill_dependencies WHERE consumer_table=? AND consumer_key=?", (table, key))
        _ = self.connection.executemany("INSERT OR REPLACE INTO refill_dependencies VALUES (?,?,?,?,?)",
                                      ((table, key, kind, source, identity) for kind, source, identity in edges
                                       if kind != "git_object"))

    def replace_row(self, table: str, values: Mapping[str, object]) -> None:
        """Write one memo row by its consumer key. A stored row gets only its changed columns, so SQLite rewrites no
        index whose columns kept their values (List 203). The update fires the table's UPDATE triggers."""
        columns = tuple(values)
        stored = cast(tuple[object, ...] | None, self.connection.execute(
            f"SELECT {','.join(columns)} FROM {table} WHERE consumer_key=?", (values["consumer_key"],)).fetchone())
        if stored is None:
            _ = self.connection.execute(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' * len(columns))})",
                                        tuple(values.values()))
            return
        changed = {column: value for (column, value), old in zip(values.items(), stored, strict=True) if value != old}
        if changed:
            _ = self.connection.execute(f"UPDATE {table} SET {','.join(f'{column}=?' for column in changed)} WHERE consumer_key=?",
                                        (*changed.values(), values["consumer_key"]))

    def input_fact(self, kind: str, identities: object, version: int) -> str | UnstoredFact:
        key = (self.object_store, kind, input_identity(identities), version)
        if isinstance(self.writes, RefillWriteBatch) and key in self.writes.inputs:
            return self.writes.inputs[key]
        if self.rust:
            result = self._request("lookup-input", *key)
            return UnstoredFact() if result is None else cast(str, result)
        row = cast(tuple[str] | None, self.connection.execute(
            "SELECT result FROM refill_inputs WHERE object_store=? AND input_kind=? "
            + "AND input_identity=? AND comparator_version=?",
            (self.object_store, kind, input_identity(identities), version)).fetchone())
        return UnstoredFact() if row is None else row[0]

    def store_input(self, kind: str, identities: object, version: int, result: str) -> None:
        if self.rust:
            _ = self._request("save-input", self.object_store, kind, input_identity(identities), version, result)
            return
        _ = self.connection.execute(
            "INSERT OR IGNORE INTO refill_inputs VALUES (?,?,?,?,?)",
            (self.object_store, kind, input_identity(identities), version, result))

    def fact(self, object_id: str, kind: str, key: str = "") -> str | UnstoredFact:
        if self.rust:
            result = self._request("lookup-fact", self.object_store, object_id, CANDIDATE_READER_VERSION, kind, key)
            return UnstoredFact() if result is None else cast(str, result)
        row = cast(tuple[str] | None, self.connection.execute(
            "SELECT fact_text FROM refill_objects WHERE object_store=? AND object_id=? "
            + "AND reader_version=? AND fact_kind=? AND fact_key=?",
            (self.object_store, object_id, CANDIDATE_READER_VERSION, kind, key)).fetchone())
        return UnstoredFact() if row is None else row[0]

    def store_fact(self, object_id: str, kind: str, key: str, value: str) -> None:
        if self.rust:
            _ = self._request("save-fact", self.object_store, object_id, CANDIDATE_READER_VERSION, kind, key, value)
            return
        _ = self.connection.execute(
            "INSERT OR IGNORE INTO refill_objects "
            + "(object_store,object_id,reader_version,fact_kind,fact_key,line_count,fact_text) VALUES (?,?,?,?,?,0,?)",
            (self.object_store, object_id, CANDIDATE_READER_VERSION, kind, key, value))

    def tree(self, object_id: str) -> dict[str, TreeEntry] | UnstoredTree:
        if self.rust:
            entries = cast(list[tuple[str, str, str, str]] | None, self._request(
                "lookup-tree", self.object_store, object_id, CANDIDATE_READER_VERSION))
            if entries is None:
                return UnstoredTree()
            return {name: TreeEntry(mode, kind, target) for name, mode, kind, target in entries}
        if isinstance(self.fact(object_id, "tree"), UnstoredFact):
            return UnstoredTree()
        rows = cast(list[tuple[str, str, str, str]], self.connection.execute(
            "SELECT fact_key,entry_mode,entry_kind,entry_object FROM refill_objects "
            + "WHERE object_store=? AND object_id=? AND reader_version=? AND fact_kind='tree_entry' ORDER BY fact_key",
            (self.object_store, object_id, CANDIDATE_READER_VERSION)).fetchall())
        return {name: TreeEntry(mode, kind, value) for name, mode, kind, value in rows}

    def store_tree(self, object_id: str, entries: Mapping[str, TreeEntry]) -> None:
        if self.rust:
            _ = self._request("save-tree", self.object_store, object_id, CANDIDATE_READER_VERSION,
                              [(name, item.mode, item.kind, item.object) for name, item in entries.items()])
            return
        _ = self.connection.executemany(
            "INSERT OR IGNORE INTO refill_objects "
            + "(object_store,object_id,reader_version,fact_kind,fact_key,line_count,entry_mode,entry_kind,entry_object) "
            + "VALUES (?,?,?,'tree_entry',?,0,?,?,?)",
            ((self.object_store, object_id, CANDIDATE_READER_VERSION, name, entry.mode, entry.kind, entry.object)
             for name, entry in entries.items()))
        self.store_fact(object_id, "tree", "", "")

    def masked(self, blob: str, text: Callable[[], str]) -> generators.MaskedSource:
        stored = self.fact(blob, "masked_source")
        if isinstance(stored, UnstoredFact):
            masked = generators.mask_source(text())
            self.store_fact(blob, "masked_source", "", json.dumps((masked.lines, [asdict(s) for s in masked.strings])))
            return masked
        lines, strings = cast(tuple[list[str], list[dict[str, str | int]]], json.loads(stored))
        return generators.MaskedSource(lines, [generators.StringLiteral(
            cast(int, item["line"]), cast(int, item["col"]), cast(str, item["text"]), cast(str, item["kind"]))
            for item in strings])

    def consumer_key(self, rule: str, partition: str) -> str:
        return json.dumps((self.catalog, rule, partition), separators=(",", ":"))

    def partition(self, rule: str, spec: object, partition: CandidatePartition,
                  calculate: Callable[[], generators.Enumeration]) -> generators.Enumeration:
        self.used.setdefault(rule, set()).add(partition.key)
        identity = input_identity((spec, partition.dependencies, CANDIDATE_READER_VERSION))
        failed = any(kind == "blob" and value in self.failed_blobs for kind, _, value in partition.dependencies)
        if self.rust:
            saved = self._request("lookup-partition", self.catalog, rule, partition.key, identity, CANDIDATE_READER_VERSION)
            if not failed and isinstance(saved, str):
                return decode_enumeration(saved)
        else:
            row = cast(tuple[str, int, str] | None, self.connection.execute(
                "SELECT input_identity,generator_version,sites FROM refill_candidates WHERE catalog=? AND rule=? AND partition=?",
                (self.catalog, rule, partition.key)).fetchone())
            if not failed and row is not None and row[:2] == (identity, CANDIDATE_READER_VERSION):
                return decode_enumeration(row[2])
        before = self.failed_reads
        result = calculate()
        if failed or self.failed_reads != before:
            return result
        if self.rust:
            _ = self._request("save-partition", self.catalog, rule, partition.key, identity,
                              CANDIDATE_READER_VERSION, encode_enumeration(result), partition.dependencies)
            return result
        _ = self.connection.execute("INSERT OR REPLACE INTO refill_candidates VALUES (?,?,?,?,?,?)",
                                    (self.catalog, rule, partition.key, identity, CANDIDATE_READER_VERSION,
                                     encode_enumeration(result)))
        key = self.consumer_key(rule, partition.key)
        _ = self.connection.execute("DELETE FROM refill_dependencies WHERE consumer_table='refill_candidates' AND consumer_key=?",
                                    (key,))
        _ = self.connection.executemany("INSERT INTO refill_dependencies VALUES ('refill_candidates',?,?,?,?)",
                                        ((key, kind, source, value) for kind, source, value in partition.dependencies))
        return result

    def finish(self) -> None:
        if self.rust:
            _ = self._request("save-membership", self.catalog, [(rule, key) for rule, keys in self.used.items() for key in keys])
            return
        rows = cast(list[tuple[str, str]], self.connection.execute(
            "SELECT rule,partition FROM refill_candidates WHERE catalog=?", (self.catalog,)).fetchall())
        for rule, partition in rows:
            if partition in self.used.get(rule, set()):
                continue
            _ = self.connection.execute("DELETE FROM refill_candidates WHERE catalog=? AND rule=? AND partition=?",
                                        (self.catalog, rule, partition))
            _ = self.connection.execute(
                "DELETE FROM refill_dependencies WHERE consumer_table='refill_candidates' AND consumer_key=?",
                (self.consumer_key(rule, partition),))

    def file_enumeration(self, spec: generators.CandidatesSpec, inputs: RefillInputs, path: str) -> generators.Enumeration:
        blob = inputs.blobs[path]
        key = input_identity((asdict(spec), path))
        stored = self.fact(blob, "generator", key)
        if isinstance(stored, UnstoredFact):
            before = self.failed_reads
            result = generators.enumerate_candidates(spec, inputs.root, inputs=inputs.view((path,)))
            if self.failed_reads != before:
                return result
            self.store_fact(blob, "generator", key, encode_enumeration(result))
            return result
        return decode_enumeration(stored)

    def enumerate(self, rule: str, spec: generators.CandidatesSpec, inputs: RefillInputs) -> generators.Enumeration:
        if spec.kind == "regex":
            return self.regex(rule, spec, inputs)
        if spec.kind == "single_impl_traits":
            return self.traits(rule, spec, inputs)
        paths = inputs.rust_paths(inputs.root)
        if spec.kind != "submodule_names":
            inputs.prepare_text(paths, self._missing_sources)
        manifests = tuple((path, blob) for path, blob in sorted(inputs.blobs.items()) if path.split("/")[-1] == "Cargo.toml")
        cross: tuple[tuple[str, str, str], ...] = ()
        if spec.kind in {"workspace_deps", "bevy_kana_usage"}:
            # Membership includes absent and newly added manifests through the path-set identity.
            cross = (("manifest_membership", ".", input_identity(manifests)),
                     *(("manifest", path, blob) for path, blob in manifests))
            view = inputs.view(tuple(inputs.blobs))
            members = generators.member_manifests(inputs.root, view)
            if spec.kind == "workspace_deps":
                paths = tuple(dict.fromkeys(path.relative_to(inputs.root).as_posix() for path in members))
            else:
                manifest_paths = tuple(dict.fromkeys((inputs.root / "Cargo.toml", *members)))
                sources = tuple(path for manifest in manifest_paths for path in inputs.rust_paths(manifest.parent / "src"))
                paths = tuple(dict.fromkeys((*(path.relative_to(inputs.root).as_posix() for path in manifest_paths), *sources)))
                paths = tuple(path for path in paths if path in inputs.blobs)
                libraries = tuple(path for path in inputs.blobs.keys() | inputs.directories
                                  if path.endswith("/src/lib.rs") or path == "src/lib.rs")
                cross += (("library_membership", ".", input_identity(sorted(libraries))),)
        if not paths:
            return self.partition(rule, asdict(spec), CandidatePartition("@empty", cross),
                                  lambda: generators.enumerate_candidates(spec, inputs.root, inputs=inputs.view(())))
        results: list[generators.Candidate] = []
        source = ""
        for index, path in enumerate(paths):
            dependencies = (("blob", path, inputs.blobs[path]), *cross)
            partition = CandidatePartition(path if spec.kind != "workspace_deps" else f"{index}:{path}", dependencies)
            def calculate(path: str = path) -> generators.Enumeration:
                if cross:
                    return generators.enumerate_candidates(spec, inputs.root, inputs=inputs.view((path,)))
                return self.file_enumeration(spec, inputs, path)
            result = self.partition(rule, asdict(spec), partition, calculate)
            results.extend(result.candidates)
            source = result.source
        results.sort(key=lambda candidate: (candidate.file, candidate.line, candidate.text)
                     if spec.kind in {"field_affixes", "test_allow_boilerplate"} else (candidate.file, candidate.line))
        return generators.Enumeration(tuple(results), source)

    def regex(self, rule: str, spec: generators.CandidatesSpec, inputs: RefillInputs) -> generators.Enumeration:
        selection, ignores = inputs.regex_identity(spec)
        dependencies = (("regex_selection", ".", selection), *(("ignore", path, blob) for path, blob in ignores))
        if not inputs.blobs:
            return self.partition(rule, asdict(spec), CandidatePartition("@empty", dependencies),
                                  lambda: inputs.regex(spec, ()))
        identities = {path: input_identity((asdict(spec), (("blob", path, blob), *dependencies), CANDIDATE_READER_VERSION))
                      for path, blob in inputs.blobs.items()}
        if self.rust:
            rows = dict(cast(list[tuple[str, str]], self._request("lookup-partitions", self.catalog, rule)))
        else:
            rows = dict(cast(list[tuple[str, str]], self.connection.execute(
                "SELECT partition,input_identity FROM refill_candidates WHERE catalog=? AND rule=?",
                (self.catalog, rule)).fetchall()))
        pending = tuple(path for path in sorted(inputs.blobs) if rows.get(path) != identities[path])
        by_path: dict[str, list[generators.Candidate]] = {}
        if pending:
            enumeration = inputs.regex(spec, pending)
            for candidate in enumeration.candidates:
                by_path.setdefault(candidate.file, []).append(candidate)
        result: list[generators.Candidate] = []
        for path in sorted(inputs.blobs):
            partition = CandidatePartition(path, (("blob", path, inputs.blobs[path]), *dependencies))
            current = self.partition(rule, asdict(spec), partition,
                                     lambda path=path: generators.Enumeration(tuple(by_path.get(path, ())), f"regex:{spec.pattern}"))
            result.extend(current.candidates)
        result.sort(key=lambda candidate: (candidate.file, candidate.line))
        return generators.Enumeration(tuple(result), f"regex:{spec.pattern}")

    def trait_declarations(self, blob: str, masked: Callable[[], generators.MaskedSource]) -> tuple[tuple[str, int], ...]:
        if self.rust:
            saved = cast(list[tuple[str, int]] | None, self._request(
                "lookup-traits", self.object_store, blob, CANDIDATE_READER_VERSION))
            if saved is not None:
                return tuple((name, line) for name, line in saved)
            declarations = generators.trait_declarations(masked())
            if blob not in self.failed_blobs:
                _ = self._request("save-traits", self.object_store, blob, CANDIDATE_READER_VERSION, declarations)
            return declarations
        if isinstance(self.fact(blob, "trait_declarations"), UnstoredFact):
            declarations = generators.trait_declarations(masked())
            if blob not in self.failed_blobs:
                _ = self.connection.executemany(
                    "INSERT OR IGNORE INTO refill_objects "
                    + "(object_store,object_id,reader_version,fact_kind,fact_key,line_count,declaration_name,source_line) "
                    + "VALUES (?,?,?,'trait_declaration',?,0,?,?)",
                    ((self.object_store, blob, CANDIDATE_READER_VERSION, str(line), name, line)
                     for name, line in declarations))
                self.store_fact(blob, "trait_declarations", "", "")
            return declarations
        return tuple(cast(list[tuple[str, int]], self.connection.execute(
            "SELECT declaration_name,source_line FROM refill_objects WHERE object_store=? AND object_id=? "
            + "AND reader_version=? AND fact_kind='trait_declaration' ORDER BY source_line",
            (self.object_store, blob, CANDIDATE_READER_VERSION)).fetchall()))

    def traits(self, rule: str, spec: generators.CandidatesSpec, inputs: RefillInputs) -> generators.Enumeration:
        paths = inputs.rust_paths(inputs.root)
        inputs.prepare_text(paths, self._missing_sources)
        declarations: dict[str, list[generators.Candidate]] = {}
        for path in paths:
            blob = inputs.blobs[path]
            declared = self.trait_declarations(
                blob, lambda path=path: generators.read_masked(inputs.root / path, inputs.view((path,))))
            for name, line in declared:
                declarations.setdefault(name, []).append(generators.Candidate(path, line, ""))
        dependencies = (("rust_membership", ".", input_identity(paths)),
                        *(("blob", path, inputs.blobs[path]) for path in paths))
        if not declarations:
            return self.partition(rule, asdict(spec), CandidatePartition("@empty", dependencies),
                                  lambda: generators.Enumeration((), "parse:trait-decls-with-impl-count<=1"))
        result: list[generators.Candidate] = []
        for name, sites in declarations.items():
            def calculate(name: str = name, sites: list[generators.Candidate] = sites) -> generators.Enumeration:
                count = 0
                for path in paths:
                    blob = inputs.blobs[path]
                    stored = self.fact(blob, "trait_impl_count", name)
                    if isinstance(stored, UnstoredFact):
                        masked = generators.read_masked(inputs.root / path, inputs.view((path,)))
                        stored = str(generators.trait_impl_count(name, masked))
                        if blob not in self.failed_blobs:
                            self.store_fact(blob, "trait_impl_count", name, stored)
                    count += int(stored)
                return generators.Enumeration(tuple(
                    generators.Candidate(site.file, site.line, f"trait {name}: {count} impl(s) project-wide")
                    for site in sites if count <= 1), "parse:trait-decls-with-impl-count<=1")
            result.extend(self.partition(rule, asdict(spec), CandidatePartition(name, dependencies), calculate).candidates)
        result.sort(key=lambda candidate: (candidate.file, candidate.line))
        return generators.Enumeration(tuple(result), "parse:trait-decls-with-impl-count<=1")

    def pre_filter(self, rule: str, pattern: str, inputs: RefillInputs,
                   paths: tuple[str, ...]) -> tuple[generators.Candidate, ...]:
        compiled = re.compile(pattern)
        if not paths:
            return self.partition(rule, pattern, CandidatePartition("@empty", (("listed_membership", ".", "empty"),)),
                                  lambda: generators.Enumeration((), "pre_filter:" + pattern)).candidates
        inputs.prepare_text(paths, self._missing_sources)
        result: list[generators.Candidate] = []
        for path in paths:
            partition = CandidatePartition(path, (("blob", path, inputs.blobs[path]), ("listed_membership", path, "present")))
            def calculate(path: str = path) -> generators.Enumeration:
                text = inputs.view((path,)).text(inputs.root / path)
                return generators.Enumeration(tuple(generators.Candidate(path, line, text)
                                                    for line, text in enumerate(text.splitlines(), 1) if compiled.search(text)),
                                              "pre_filter:" + pattern)
            result.extend(self.partition(rule, pattern, partition, calculate).candidates)
        return tuple(result)


def encode_enumeration(enumeration: generators.Enumeration) -> str:
    return json.dumps((enumeration.source, [(site.file, site.line, site.text) for site in enumeration.candidates]),
                      separators=(",", ":"))


def decode_enumeration(value: str) -> generators.Enumeration:
    source, sites = cast(tuple[str, list[tuple[str, int, str]]], json.loads(value))
    return generators.Enumeration(tuple(generators.Candidate(*site) for site in sites), source)
