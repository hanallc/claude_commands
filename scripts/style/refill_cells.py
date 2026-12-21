"""Maintain coverage cells without changing judgment decisions."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal, cast

from scripts.style.refill_facts import RefillFacts
from scripts.style.refill_inputs import input_identity

CellState = Literal["current", "stale", "open", "awaiting merge"]


JUDGMENT_READER_VERSION = 2


@dataclass(frozen=True)
class CellDependencies:
    """The source rows and immutable objects that supplied a cell result."""

    edges: tuple[tuple[str, str, str], ...]
    tip_reads: str = ""


class JudgmentCells:
    """Replace affected coverage rows within one catalog observation."""

    def __init__(self, facts: RefillFacts, view: str, crate: str | None = None) -> None:
        self.facts: RefillFacts = facts
        self.connection: sqlite3.Connection = facts.connection
        self.view: str = view
        self.used: set[tuple[str, str]] = set()
        self._revision: tuple[int, int] = (-1, -1)
        self._rule: str = ""
        self._crate: str | None = crate
        self._rows: dict[str, tuple[str, CellState, str, str, str]] = {}

    def _changes(self) -> tuple[int, int]:
        version = cast(tuple[int], self.connection.execute("PRAGMA data_version").fetchone())
        return self.connection.total_changes, version[0]

    def result(self, rule: str, path: str, identity: Callable[[str], str | None], available: Callable[[tuple[str, ...]], bool],
               calculate: Callable[[], tuple[CellState, str]],
               dependencies: Callable[[], CellDependencies], *, crate: str, family: str | None,
               tier: str) -> tuple[CellState, str]:
        self.used.add((rule, path))
        key = json.dumps((self.facts.catalog, rule, path, self.view), separators=(",", ":"))
        if self.facts.rust:
            # SQLite counts writes but does not count a rollback to a caller's savepoint.
            if self.connection.in_transaction:
                saved = cast(tuple[str, CellState, str, str, str] | None, self.facts.rust("lookup-cell", key))
            else:
                revision = self._changes()
                if self._rule != rule or self._revision != revision:
                    self._rows = cast(dict[str, tuple[str, CellState, str, str, str]], self.facts.rust(
                        "lookup-cells", self.facts.catalog, self.view, rule, self._crate))
                    self._rule = rule
                    self._revision = revision
                saved = self._rows.get(key)
            if saved is not None and saved[0] == identity(saved[4]) and available(tuple(cast(list[str], json.loads(saved[3])))):
                return saved[1], saved[2]
        else:
            stored = cast(tuple[str, CellState, str, int, str, str] | None, self.connection.execute(
                "SELECT input_identity,state,verdict,dirty_version,objects,tip_reads FROM refill_cells "
                + "WHERE consumer_key=?", (key,)).fetchone())
            if stored is not None and not stored[3] and stored[0] == identity(stored[5]):
                objects = tuple(cast(list[str], json.loads(stored[4])))
                if available(objects):
                    return stored[1], stored[2]
        versions = self.facts.source_versions()
        result = calculate()
        reads = dependencies()
        edges = reads.edges
        current_identity = identity(reads.tip_reads)
        if current_identity is None:
            return result
        objects = tuple(sorted({source for kind, source, _ in edges if kind == "git_object"}))
        # A newer source mutation retains its dirty work.
        verified = available(objects)
        cache_save = not self.connection.in_transaction
        published = False
        def publish() -> None:
            nonlocal published
            if not verified:
                return
            state, verdict = result
            values: dict[str, object] = {
                "consumer_key": key, "catalog": self.facts.catalog, "rule": rule, "path": path, "view": self.view,
                "input_identity": current_identity, "state": state, "verdict": verdict, "dirty_version": 0,
                "objects": json.dumps(objects), "crate": crate, "family": family, "tier": tier,
                "tip_reads": reads.tip_reads}
            if self.facts.rust:
                before = self.connection.total_changes
                _ = self.facts.rust("save-cell", {"versions": versions, "values": values, "edges": edges})
                published = (cache_save and self._rule == rule and self._revision[0] == before
                             and self.connection.total_changes != before)
            elif versions == self.facts.source_versions():
                self.facts.replace_row("refill_cells", values)
                self.facts.dependencies("refill_cells", key, edges)
        self.facts.publish(publish)
        if published:
            # A queued write or a failed commit cannot reach this point with published set.
            self._rows[key] = (current_identity, result[0], result[1], json.dumps(objects), reads.tip_reads)
            self._revision = self.connection.total_changes, self._revision[1]
        return result

    def finish(self, rules: Iterable[str], crate: str | None, *, all_rules: bool = False) -> None:
        """Remove vanished membership only within the requested coverage domain."""
        observed = tuple(rules)
        def publish() -> None:
            if self.facts.rust:
                _ = self.facts.rust("save-domain", {
                    "catalog": self.facts.catalog, "view": self.view, "rules": observed,
                    "owner": crate, "used": sorted(self.used), "all_rules": all_rules})
                return
            observed_rules = observed
            if all_rules:
                observed_rules = tuple(rule for (rule,) in cast(list[tuple[str]], self.connection.execute(
                    "SELECT DISTINCT rule FROM refill_cells WHERE catalog=? AND view=?",
                    (self.facts.catalog, self.view)).fetchall()))
            for rule in observed_rules:
                rows = cast(list[tuple[str, str]], self.connection.execute(
                    "SELECT consumer_key,path FROM refill_cells WHERE catalog=? AND view=? AND rule=? "
                    + "AND (? IS NULL OR crate=?)", (self.facts.catalog, self.view, rule, crate, crate)).fetchall())
                for key, path in rows:
                    if (rule, path) not in self.used:
                        _ = self.connection.execute("DELETE FROM refill_cells WHERE consumer_key=?", (key,))
                        _ = self.connection.execute(
                            "DELETE FROM refill_dependencies WHERE consumer_table='refill_cells' AND consumer_key=?", (key,))
        self.facts.publish(publish)


def cell_identity(inputs: object) -> str:
    return input_identity((JUDGMENT_READER_VERSION, inputs))
