"""Read and publish the facts that finding and coverage checks use."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import cast

from scripts.style.refill_inputs import UnstoredFact, input_identity


def ignore_derived_writes(changes: int) -> None:
    """The caller does not use a connection-local source revision."""
    _ = changes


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
    """Share input facts and source versions across ledger reads."""

    def __init__(self, connection: sqlite3.Connection, object_store: str, catalog: str, *,
                 on_derived_write: Callable[[int], None] = ignore_derived_writes,
                 writes: RefillWriteBatch | ImmediateRefillWrites = _IMMEDIATE_REFILL_WRITES) -> None:
        self.connection: sqlite3.Connection = connection
        self.object_store: str = object_store
        self.catalog: str = catalog
        self.on_derived_write: Callable[[int], None] = on_derived_write
        self.writes: RefillWriteBatch | ImmediateRefillWrites = writes
        self._source_versions: tuple[tuple[str, int], ...] = ()

    def rust(self, action: str, *values: object) -> object:
        if action.startswith("save-") and not self.connection.in_transaction:
            _ = self.connection.execute("BEGIN IMMEDIATE")
        row = cast(tuple[str], self.connection.execute(
            "SELECT style_ticket_write(?,?)", (action, json.dumps(values))).fetchone())
        return cast(dict[str, object], json.loads(row[0]))["result"]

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
        versions = tuple((table, version) for table, version in cast(
            list[tuple[str, int]], self.rust("lookup-versions")))
        # Queued writes share one copy of unchanged versions instead of one copy each.
        if versions == self._source_versions:
            return self._source_versions
        self._source_versions = versions
        return versions

    def observe_sources(self) -> None:
        """Acknowledge versions whose triggers already marked dependent rows."""
        def publish() -> None:
            _ = self.rust("save-versions")
        self.publish(publish)

    def input_fact(self, kind: str, identities: object, version: int) -> str | UnstoredFact:
        key = (self.object_store, kind, input_identity(identities), version)
        if isinstance(self.writes, RefillWriteBatch) and key in self.writes.inputs:
            return self.writes.inputs[key]
        result = self.rust("lookup-input", *key)
        return UnstoredFact() if result is None else cast(str, result)

    def store_input(self, kind: str, identities: object, version: int, result: str) -> None:
        _ = self.rust("save-input", self.object_store, kind, input_identity(identities), version, result)
