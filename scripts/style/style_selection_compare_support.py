"""Compare the effects of Python and Rust selection."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import cast

LedgerRows = dict[str, list[tuple[object, ...]]]

# Python memoizes refill results in these tables. Rust uses its own cache.
PYTHON_REFILL_MEMO = frozenset({"refill_cells", "refill_objects", "refill_results", "refill_tables"})
LEDGER_TIMESTAMPS = frozenset({"built_at", "corrected_at", "created_at", "processed_at", "recorded_at",
                               "since", "synced_at", "unfolded_at", "updated_at", "widened_at"})


def ledger_rows(database: Path) -> LedgerRows:
    """Read each compared table without its write timestamps."""
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        tables = cast(list[tuple[str]], connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall())
        rows: LedgerRows = {}
        for (table,) in tables:
            # Each ledger write assigns a random revision.
            if table in PYTHON_REFILL_MEMO or table == "ledger_revision":
                continue
            quoted_table = quote_identifier(table)
            columns = [quote_identifier(name) for _, name, *_ in cast(list[tuple[object, str]], connection.execute(
                f"PRAGMA table_info({quoted_table})").fetchall()) if name not in LEDGER_TIMESTAMPS]
            rows[table] = sorted(cast(list[tuple[object, ...]], connection.execute(
                f"SELECT {','.join(columns)} FROM {quoted_table}").fetchall()), key=repr)
    return rows


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass(frozen=True)
class SelectionEffects:
    status: int
    output: str
    plan: str
    tables: LedgerRows
    files: dict[Path, bytes | str]


def normalize_reply(output: str) -> str:
    return "".join(line for line in output.splitlines(keepends=True) if not line.startswith("no available work: "))


def effect_files(paths: Iterable[tuple[Path, Path]]) -> dict[Path, bytes | str]:
    """Read the effect files under their original paths."""
    files: dict[Path, bytes | str] = {}
    for original, copy in paths:
        entries = copy.rglob("*") if copy.is_dir() and not copy.is_symlink() else (copy,)
        for entry in entries:
            name = original / entry.relative_to(copy) if entry != copy else original
            if entry.is_symlink():
                files[name] = str(entry.readlink())
            elif entry.is_file():
                files[name] = entry.read_bytes()
    return files


def differences(python: SelectionEffects, rust: SelectionEffects) -> Iterator[str]:
    if (python.status, python.output) != (rust.status, rust.output):
        yield f"reply output\n  python exit {python.status}: {python.output!r}\n  rust exit {rust.status}: {rust.output!r}\n"
    if python.plan != rust.plan:
        yield f"plan text\n  python: {python.plan!r}\n  rust: {rust.plan!r}\n"
    for table in sorted(python.tables.keys() | rust.tables.keys()):
        left, right = python.tables.get(table), rust.tables.get(table)
        if left != right:
            yield f"table {table}\n  python: {left!r}\n  rust: {right!r}\n"
    for path in sorted(python.files.keys() | rust.files.keys()):
        left, right = python.files.get(path), rust.files.get(path)
        if left != right:
            yield f"file {path}\n  python: {left!r}\n  rust: {right!r}\n"
