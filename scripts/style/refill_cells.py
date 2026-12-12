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

    def __init__(self, facts: RefillFacts, view: str) -> None:
        self.facts: RefillFacts = facts
        self.connection: sqlite3.Connection = facts.connection
        self.view: str = view
        self.used: set[tuple[str, str]] = set()

    def result(self, rule: str, path: str, identity: Callable[[str], str | None], available: Callable[[tuple[str, ...]], bool],
               calculate: Callable[[], tuple[CellState, str]],
               dependencies: Callable[[], CellDependencies], *, crate: str, family: str | None,
               tier: str) -> tuple[CellState, str]:
        self.used.add((rule, path))
        key = json.dumps((self.facts.catalog, rule, path, self.view), separators=(",", ":"))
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
        def publish() -> None:
            if versions == self.facts.source_versions() and verified:
                state, verdict = result
                self.facts.replace_row("refill_cells", {
                    "consumer_key": key, "catalog": self.facts.catalog, "rule": rule, "path": path, "view": self.view,
                    "input_identity": current_identity, "state": state, "verdict": verdict, "dirty_version": 0,
                    "objects": json.dumps(objects), "crate": crate, "family": family, "tier": tier,
                    "tip_reads": reads.tip_reads})
                self.facts.dependencies("refill_cells", key, edges)
        self.facts.publish(publish)
        return result

    def finish(self, rules: Iterable[str], crate: str | None, *, all_rules: bool = False) -> None:
        """Remove vanished membership only within the requested coverage domain."""
        observed = tuple(rules)
        def publish() -> None:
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
