"""Store finding proofs and their immutable source dependencies."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
from pathlib import Path
from typing import cast

from scripts.style.refill_facts import RefillFacts
from scripts.style.refill_inputs import UnstoredFact, input_identity


FINDING_READER_VERSION = 1
FINDING_RESULT_VERSION = 4
OBJECT_GROUP_VERSION = 1
OBJECT_GROUP_PREFIX = "group:"


def proof_types(*namespaces: Mapping[str, object]) -> dict[str, Callable[..., object]]:
    """Register the constructors that a caller's semantic readers use."""
    result: dict[str, Callable[..., object]] = {}
    for namespace in namespaces:
        for value in namespace.values():
            if isinstance(value, type) and (is_dataclass(value) or issubclass(value, Enum)):
                result[value.__module__ + "." + value.__qualname__] = value
    return result


@dataclass(frozen=True)
class FindingFootprint:
    """The ordered source paths and uncertain module paths for one finding view."""

    files: tuple[str, ...]
    uncertain: tuple[str, ...]


def encode_proof(value: object) -> str:
    """Encode only values from the existing proof types."""
    def encode(item: object) -> object:
        if isinstance(item, Enum):
            return {"enum": type(item).__module__ + "." + type(item).__qualname__, "value": cast(object, item.value)}
        if isinstance(item, Path):
            return {"path": str(item)}
        if is_dataclass(item) and not isinstance(item, type):
            return {"type": type(item).__module__ + "." + type(item).__qualname__,
                    "fields": {field.name: encode(cast(object, getattr(item, field.name))) for field in fields(item)}}
        if isinstance(item, (tuple, list, frozenset, set)):
            kind = "tuple" if isinstance(item, tuple) else "set" if isinstance(item, (frozenset, set)) else "list"
            return {kind: [encode(part) for part in cast(tuple[object, ...], item)]}
        if isinstance(item, dict):
            return {"map": [[encode(key), encode(part)] for key, part in cast(dict[object, object], item).items()]}
        return item
    return json.dumps(encode(value), separators=(",", ":"), ensure_ascii=False)


def decode_proof(source: str, types: Mapping[str, Callable[..., object]]) -> object:
    """Restore registered proof types without importing stored names."""
    def decode(item: object) -> object:
        if not isinstance(item, dict):
            return item
        data = cast(dict[str, object], item)
        if "path" in data:
            return Path(cast(str, data["path"]))
        if "enum" in data:
            return types[cast(str, data["enum"])](data["value"])
        if "type" in data:
            arguments = cast(dict[str, object], data["fields"])
            return types[cast(str, data["type"])](**{name: decode(part) for name, part in arguments.items()})
        for key in ("tuple", "set", "list"):
            if key in data:
                parts = [decode(part) for part in cast(list[object], data[key])]
                return tuple(parts) if key == "tuple" else frozenset(parts) if key == "set" else parts
        return {decode(key): decode(part) for key, part in cast(list[tuple[object, object]], data["map"])}
    return decode(cast(object, json.loads(source)))


@dataclass(frozen=True)
class StoredFindingProof:
    """A result whose source versions and required objects still match."""

    result: str
    objects: tuple[str, ...]
    approvals: tuple[tuple[str, bool], ...]


class SearchIndex:
    """The search work of one ledger, shared by all of its write batches."""

    def __init__(self) -> None:
        self.word_blobs: dict[tuple[tuple[str, ...], str], set[str]] = {}
        self.indexed_words: set[tuple[str, tuple[str, ...]]] = set()
        self.indexed_domains: set[tuple[str, tuple[str, ...]]] = set()
        # Object groups that a committed batch or a ledger read holds.
        self.stored_groups: set[str] = set()


class FindingResults:
    """Own each finding's result at a named revision view."""

    def __init__(self, facts: RefillFacts, search: SearchIndex) -> None:
        self.facts: RefillFacts = facts
        self.search: SearchIndex = search
        self.published_groups: set[str] = set()

    def word_index(self, blob: str, locale: tuple[str, ...], calculate: Callable[[], frozenset[str]]) -> None:
        """Queue each new word index once for each ledger."""
        key = (blob, locale)
        if key in self.search.indexed_words:
            return
        if isinstance(self.facts.input_fact("finding_words", key, 2), UnstoredFact):
            words = calculate()
            for word in words:
                self.search.word_blobs.setdefault((locale, word), set()).add(blob)
            locale_key = input_identity(locale)
            def publish() -> None:
                _ = self.facts.connection.executemany(
                    "INSERT OR IGNORE INTO refill_objects "
                    + "(object_store,object_id,reader_version,fact_kind,fact_key,line_count,declaration_name) "
                    + "VALUES (?,?,2,'finding_word',?,0,?)",
                    ((self.facts.object_store, blob, locale_key + ":" + word, word) for word in words))
                self.facts.store_input("finding_words", key, 2, "complete")
            self.facts.publish(publish)
        self.search.indexed_words.add(key)

    def blobs_with_word(self, word: str, locale: tuple[str, ...], blobs: frozenset[str]) -> frozenset[str]:
        """Return the blobs of one search domain whose word index holds word."""
        rows = cast(list[tuple[str]], self.facts.connection.execute(
            "SELECT object_id FROM refill_objects WHERE object_store=? AND reader_version=2 "
            + "AND fact_kind='finding_word' AND declaration_name=? AND fact_key=?",
            (self.facts.object_store, word, input_identity(locale) + ":" + word)).fetchall())
        found = {blob for (blob,) in rows}
        found.update(self.search.word_blobs.get((locale, word), ()))
        return frozenset(found & blobs)

    def publish_group(self, name: str, members: tuple[str, ...]) -> None:
        """Store the members of one immutable object group once for each write batch."""
        if name in self.published_groups or name in self.search.stored_groups:
            return
        self.published_groups.add(name)
        self.facts.publish_input("object_group", name, OBJECT_GROUP_VERSION, json.dumps(members))

    def group_members(self, name: str) -> tuple[str, ...] | UnstoredFact:
        """Read the members of a stored object group."""
        stored = self.facts.input_fact("object_group", name, OBJECT_GROUP_VERSION)
        if isinstance(stored, UnstoredFact):
            return stored
        self.search.stored_groups.add(name)
        return tuple(cast(list[str], json.loads(stored)))

    def key(self, finding: str, view: str) -> str:
        return json.dumps((self.facts.catalog, finding, view), separators=(",", ":"), ensure_ascii=False)

    def prepare(self, findings: tuple[str, ...], view: str, available: Callable[[tuple[str, ...]], bool]) -> None:
        """Verify the observation's required objects in one Git batch."""
        rows = cast(list[tuple[str]], self.facts.connection.execute(
            "SELECT DISTINCT objects.value FROM refill_findings f,json_each(f.objects) objects "
            + "WHERE f.catalog=? AND f.view=? AND f.finding_id IN (SELECT value FROM json_each(?))",
            (self.facts.catalog, view, json.dumps(findings))).fetchall())
        _ = available(tuple(name for (name,) in rows))

    def prepare_footprints(self, available: Callable[[tuple[str, ...]], bool]) -> None:
        """Verify the source objects for the footprint observation together."""
        if self.facts.rust:
            _ = available(tuple(cast(list[str], self.facts.rust("lookup-footprint-objects", self.facts.catalog))))
            return
        rows = cast(list[tuple[str]], self.facts.connection.execute(
            "SELECT DISTINCT objects.value FROM refill_findings f,json_each(f.objects) objects "
            + "WHERE f.catalog=? AND f.view LIKE 'footprint:%'", (self.facts.catalog,)).fetchall())
        _ = available(tuple(name for (name,) in rows))

    def load(self, finding: str, view: str, identity: object,
             available: Callable[[tuple[str, ...]], bool],
             approved: Callable[[Path], bool]) -> StoredFindingProof | UnstoredFact:
        return self._load(finding, view, identity, available, approved, "r.result")

    def load_follow_outcome(self, finding: str, identity: object,
                            available: Callable[[tuple[str, ...]], bool],
                            approved: Callable[[Path], bool]) -> StoredFindingProof | UnstoredFact:
        """Read the outcome without sending the source proof to Python."""
        result = ("CASE json_extract(r.result,'$.tuple[0].type') "
                  + "WHEN 'scripts.style.style_ledger.DeclarationInPlace' THEN 'in_place' "
                  + "WHEN 'scripts.style.style_ledger.DeclarationNotRead' THEN 'not_read' "
                  + "ELSE json_extract(r.result,'$.tuple[0]') END")
        return self._load(finding, "synced", identity, available, approved, result)

    def _load(self, finding: str, view: str, identity: object,
              available: Callable[[tuple[str, ...]], bool],
              approved: Callable[[Path], bool], result: str) -> StoredFindingProof | UnstoredFact:
        key = self.key(finding, view)
        fingerprint = input_identity((FINDING_RESULT_VERSION, identity))
        rust = self.facts.rust
        if rust and (view.startswith("footprint:") or result != "r.result"):
            action = "lookup-footprint" if view.startswith("footprint:") else "lookup-footprint-follow-outcome"
            row = cast(tuple[str, str, str] | None, rust(action, key, fingerprint))
        else:
            row = cast(tuple[str, str, str] | None, self.facts.connection.execute(
                f"SELECT {result},f.objects,f.approvals FROM refill_findings f "
                + "JOIN refill_finding_results r ON r.digest=f.result "
                + "WHERE f.consumer_key=? AND f.input_identity=? AND f.dirty_version=0",
                (key, fingerprint)).fetchone())
        if row is None:
            return UnstoredFact()
        objects = tuple(cast(list[str], json.loads(row[1])))
        approvals = tuple((path, answer) for path, answer in cast(list[tuple[str, bool]], json.loads(row[2])))
        if rust and view.startswith("footprint:"):
            present = available(objects)
            checks = [(answer, approved(Path(path))) for path, answer in approvals] if present else []
            if not rust("lookup-footprint-valid", present, checks):
                return UnstoredFact()
        elif not available(objects) or any(approved(Path(path)) != answer for path, answer in approvals):
            return UnstoredFact()
        return StoredFindingProof(row[0], objects, approvals)

    def store(self, finding: str, view: str, identity: object, result: object,
              versions: tuple[tuple[str, int], ...], edges: tuple[tuple[str, str, str], ...],
              objects: tuple[str, ...], approvals: tuple[tuple[str, bool], ...], *,
              crate: str = "", old_name: str = "", new_name: str = "", owner: str = "",
              footprint: tuple[str, ...] = ()) -> None:
        key = self.key(finding, view)
        encoded = encode_proof(result)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        def publish() -> None:
            footprint_writer = self.facts.rust if view.startswith("footprint:") else None
            if not footprint_writer and versions != self.facts.source_versions():
                return
            connection = self.facts.connection
            row: dict[str, object] = {
                "consumer_key": key, "catalog": self.facts.catalog, "finding_id": finding, "view": view,
                "input_identity": input_identity((FINDING_RESULT_VERSION, identity)), "dirty_version": 0,
                "result": digest, "objects": json.dumps(objects), "approvals": json.dumps(approvals, ensure_ascii=False),
                "crate": crate, "old_name": old_name, "new_name": new_name, "owner": owner,
                "footprint": json.dumps(footprint, ensure_ascii=False)}
            if footprint_writer:
                _ = footprint_writer("save-footprint", {"versions": versions, "values": row, "edges": edges}, encoded)
                return
            previous = cast(tuple[str] | None, connection.execute(
                "SELECT result FROM refill_findings WHERE consumer_key=?", (key,)).fetchone())
            # A proof is stored once by its digest, so a dirty mark or an unchanged recomputation rewrites no proof.
            _ = connection.execute("INSERT OR IGNORE INTO refill_finding_results VALUES (?,?)", (digest, encoded))
            if view == "built":
                # An update of a built row's dirty_version fires refill_built_endpoint_dirty; a replacement does not.
                _ = connection.execute(f"INSERT OR REPLACE INTO refill_findings ({','.join(row)}) VALUES "
                                       + f"({','.join('?' * len(row))})", tuple(row.values()))
            else:
                self.facts.replace_row("refill_findings", row)
            if previous is not None and previous[0] != digest:
                _ = connection.execute(
                    "DELETE FROM refill_finding_results WHERE digest=? "
                    + "AND NOT EXISTS (SELECT 1 FROM refill_findings WHERE result=?)", (previous[0], previous[0]))
            self.facts.dependencies("refill_findings", key, edges)
        self.facts.publish(publish)

    def source_fact[T](self, kind: str, identity: object, calculate: Callable[[], T],
                       decode: Callable[[str], T]) -> T:
        """Share immutable comparisons and compact source facts."""
        stored = self.facts.input_fact(kind, identity, FINDING_READER_VERSION)
        if not isinstance(stored, UnstoredFact):
            return decode(stored)
        result = calculate()
        self.facts.publish_input(kind, identity, FINDING_READER_VERSION, encode_proof(result))
        return result
