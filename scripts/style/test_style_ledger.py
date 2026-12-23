"""Ledger records behavior, using independent copied repositories."""

from __future__ import annotations

from scripts.berth import work_name
from scripts.style.ledger_test_support import add_saved_reservation_path, legacy_overlapping_tickets
from scripts.style.ledger_test_support import ticket_owner_id

import unittest
import fcntl
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from contextlib import ExitStack, closing, contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from functools import lru_cache
from typing import IO, cast, final
from unittest import mock
from scripts.style import rules, candidate_generators
from scripts.style import style_config, style_footprint, style_ledger
from scripts.style.refill_facts import RefillFacts
from scripts.style.refill_inputs import RefillInputs
from scripts.style.approved_renames import AppliedInCode


from scripts.style.ledger_test_support import (remove_generation_schema, LedgerTestCase, LedgerStatus, PARENT_FILE, style_unit_id)
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.direct import phase_reservation, recorder_state
from scripts.lib import berth_board, unit_runs
from scripts.lib.berth_board import read_board as read_berth_board
from scripts.lib.file_lock import LockAvailability, probe_existing_exclusive
from scripts.production import staff
from scripts.style.style_plan_test_support import StylePlanFixture


@final
class StyleLedgerRecordsTests(LedgerTestCase):
    def test_path_attributes_classify_meta_roles_and_nested_cfg_attr_payloads(self) -> None:
        from scripts.style.style_ledger import _path_attributes  # pyright: ignore[reportPrivateUsage]
        data = ('#[cfg(path = "predicate.rs")] fn f() {} '
                '#[cfg_attr(path = "predicate.rs", allow(dead_code))] fn g() {} '
                '#[custom(path = "argument.rs")] fn h() {} '
                '#[path::metadata(path = "argument.rs")] fn j() {}')
        self.assertEqual(_path_attributes("src/lib.rs", data.encode()), ())
        source = ('#[cfg_attr(path = "predicate.rs", '
                  'cfg_attr(all(), path = "child.rs"))] mod child; '
                  '#[path="direct.rs"] mod direct; '
                  '#[r#path="raw.rs"] mod raw;')
        mounts = _path_attributes("src/lib.rs", source.encode())
        self.assertEqual(mounts, (style_ledger.MountedFile("src/lib.rs", ("src/child.rs",)),
                                 style_ledger.MountedFile("src/lib.rs", ("src/direct.rs",)),
                                 style_ledger.MountedFile("src/lib.rs", ("src/raw.rs",))))

    def test_private_rule_scope_nests_and_restores_after_interruption(self) -> None:
        rule_id = self.rule("private-rules")
        private, nested = self.root / "private", self.root / "nested"
        private.mkdir()
        nested.mkdir()
        roots: list[Path] = []
        load = rules.load_rules

        def observed(repo: Path) -> tuple[rules.Rule, ...]:
            roots.append(repo)
            return load(repo)

        with self.ledger() as initial:
            initial.set_tip(self.initial_tip)
        invalid = self.repo / "docs/style/invalid.md"
        invalid.parent.mkdir(parents=True)
        _ = invalid.write_text("---\ninvalid: [\n")
        with self.ledger() as ledger:
            with mock.patch.object(rules, "load_rules", side_effect=observed):
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    with ledger.rules_from_checkout(private):
                        ledger.ticket_add("24001", ticket_owner_id("scope"), "read", "names", "crates/alpha",
                                          [self.sources[0]], [rule_id])
                        with ledger.rules_from_checkout(nested):
                            ledger.ticket_add("24002", ticket_owner_id("scope"), "read", "names", "crates/alpha",
                                              [self.sources[0]], [rule_id])
                        ledger.ticket_add("24003", ticket_owner_id("scope"), "read", "names", "crates/alpha",
                                          [self.sources[0]], [rule_id])
                        raise RuntimeError("interrupted")
                invalid.unlink()
                ledger.ticket_add("24004", ticket_owner_id("scope"), "read", "names", "crates/alpha",
                                  [self.sources[0]], [rule_id])
            self.assertEqual(roots, [private, nested, private, self.repo])
            self.assertEqual(ledger.repo, self.repo)

    def test_tree_entries_share_commit_and_bare_tree_inventory(self) -> None:
        path = self.sources[0]
        _ = self.git("update-index", "--chmod=+x", path)
        tree = self.git("write-tree")
        commit = self.git("commit-tree", tree, "-p", self.initial_tip, "-m", "inventory")
        inventory = style_ledger.tree_entries(self.repo, tree)
        self.assertEqual(inventory, style_ledger.tree_entries(self.repo, commit))
        self.assertEqual(inventory[path].mode, "100755")
        self.assertEqual(inventory[path].kind, "blob")
        cache = style_ledger.GitReadCache(self.repo)
        self.assertEqual(inventory, cache.tip(commit).entries)
        contents = dict(style_ledger.blob_contents(self.repo, {path: inventory[path].object}))
        self.assertEqual(contents[path], (self.repo / path).read_bytes())
        # These blob contents share a four-digit object prefix.
        first, second = ("126", "337") if len(tree) == 64 else ("142", "784")
        self.write("ambiguous-first", first)
        self.write("ambiguous-second", second)
        ambiguous = self.git("hash-object", "-w", "ambiguous-first")[:4]
        _ = self.git("hash-object", "-w", "ambiguous-second")
        read_tip = cast(Callable[[Path, str], style_ledger.RepositoryTip], vars(style_ledger)["_tip"])
        for name, revision in (("missing", "missing-revision"), ("non-commit", tree),
                               ("ambiguous", ambiguous), ("range", "HEAD..HEAD")):
            with self.subTest(revision=name):
                with self.assertRaises(style_ledger.GitReadFailed) as refused:
                    _ = read_tip(self.repo, revision)
                if name != "range":
                    self.assertEqual(refused.exception.status, 128)
                if name == "ambiguous":
                    self.assertIn("is ambiguous", refused.exception.stderr)

        samples = ("", "one", "one\n", "one\r\ntwo\rthree\n", "first\u2028second\n", "one")
        paths = tuple(f"line-count-{index}.txt" for index in range(len(samples)))
        for path, text in zip(paths, samples):
            self.write(path, text)
        counted_tip = self.commit("Line counts")
        with self.ledger() as ledger:
            _ = ledger._tip(counted_tip)  # pyright: ignore[reportPrivateUsage]
            with mock.patch.object(style_ledger, "blob_contents", wraps=style_ledger.blob_contents) as batch:
                counts = ledger.line_counts(counted_tip, paths)
                self.assertEqual(counts, {path: len(text.splitlines()) for path, text in zip(paths, samples)})
                batch.assert_called_once()
            with mock.patch.object(subprocess, "run", side_effect=AssertionError("unexpected Git process")):
                self.assertEqual(ledger.line_counts(counted_tip, paths), counts)
            with closing(sqlite3.connect(ledger.database)) as connection:
                stored = cast(tuple[int], connection.execute("SELECT COUNT(*) FROM refill_objects").fetchone())[0]
                self.assertEqual(stored, len(set(samples)))
        # Stored lengths survive a new ledger handle.
        with self.ledger() as ledger:
            self.assertEqual(ledger.line_counts(counted_tip, paths), counts)
        self.write("invalid-lines.txt", "")
        _ = (self.repo / "invalid-lines.txt").write_bytes(b"\xff")
        invalid_tip = self.commit("Invalid source encoding")
        with self.ledger() as ledger, self.assertRaises(UnicodeDecodeError):
            _ = ledger.line_counts(invalid_tip, ("invalid-lines.txt",))

        with self.ledger() as ledger, closing(sqlite3.connect(ledger.database)) as connection:
            facts = RefillFacts(connection, str(self.repo / ".git"), "inventory")
            inputs = RefillInputs(self.repo, tree, facts)
            self.assertEqual(inputs.entries, inventory)
            connection.commit()
            with mock.patch.object(RefillInputs, "read_trees", side_effect=AssertionError("unchanged subtree")):
                self.assertEqual(RefillInputs(self.repo, tree, facts).entries, inventory)
            object_path = self.git("rev-parse", "--git-path", f"objects/{tree[:2]}/{tree[2:]}")
            tree_file = self.repo / object_path
            content = tree_file.read_bytes()
            tree_file.unlink()
            try:
                with self.assertRaises(style_ledger.GitReadFailed):
                    _ = RefillInputs(self.repo, tree, facts)
            finally:
                _ = tree_file.write_bytes(content)
            self.assertEqual(RefillInputs(self.repo, tree, facts).entries, inventory)

    def test_metadata_only_rule_edit_accepts_pin_and_keeps_cell_current_but_body_edit_does_not(self) -> None:
        rule_id = self.rule("metadata")
        path = self.rule_dir / "metadata.md"
        _ = subprocess.run(["git", "init", "-q", str(self.rule_dir.parent)], check=True)
        _ = subprocess.run(["git", "-C", str(self.rule_dir.parent), "hash-object", "-w", str(path)], check=True,
                           capture_output=True)
        with self.ledger() as ledger:
            ledger.set_tip(self.initial_tip)
            old = self.blob(rule_id)
            ledger.ticket_add("1001", style_unit_id("read"), "read", "names", "crates/alpha", [self.sources[0]], [rule_id])
            ledger.record(rule_id, self.sources[0], self.initial_tip, old, "clean", ticket="1001", worker="old")
            _ = path.write_text(path.read_text().replace("input_scope: file", "input_scope: file\napproval: always"))
            current = self.blob(rule_id)
            with self.ledger() as refreshed:
                self.assertTrue(any(cell.path == self.sources[0] and cell.state == "current"
                                    for cell in refreshed.cells(rule_id)))
            try:
                ledger.record(rule_id, self.sources[0], self.initial_tip, current, "clean", ticket="1001", worker="new")
            except style_ledger.LedgerError as error:
                self.fail(f"metadata-only pin must remain valid: {error}")
            self.assertEqual(ledger._judgments(rule_id, self.sources[0])[0].rule_blob, current)  # pyright: ignore[reportPrivateUsage]
            with self.ledger() as refreshed:
                state = tuple(refreshed.cells())
                self.assertTrue(any(cell.rule == rule_id and cell.path == self.sources[0] and cell.state == "current"
                                    for cell in state))
            _ = path.write_text(path.read_text() + "Changed body\n")
            with self.assertRaisesRegex(style_ledger.LedgerError, "differs from ticket pin"):
                ledger.record(rule_id, self.sources[0], self.initial_tip, self.blob(rule_id), "clean", ticket="1001", worker="body")

    def test_refill_lock_blocks_another_worktree_until_the_body_exits(self) -> None:
        worktree = self.root / "other-checkout"
        _ = self.git("worktree", "add", "-q", "-b", "other", str(worktree))
        lock_path = self.root / "state" / self.repo.name / "refill.lock"
        self.assertEqual(lock_path.parent, style_ledger.ledger_location(self.repo).database.parent)
        for checkout in (self.repo, worktree):
            with self.subTest(checkout=checkout):
                self.assertEqual(style_ledger.ledger_location(checkout / "crates/alpha"),
                                 style_ledger.LedgerLocation(checkout.resolve(), lock_path.parent / "ledger.sqlite"))
        self.assertFalse(lock_path.parent.exists())
        blocked, acquired = threading.Event(), threading.Event()
        flock = fcntl.flock

        def observe_lock(file: IO[str], operation: int) -> None:
            self.assertEqual(operation, fcntl.LOCK_EX)
            try:
                flock(file, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                blocked.set()
                flock(file, operation)

        def take_lock() -> None:
            with style_ledger.refill_lock(worktree):
                acquired.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with style_ledger.refill_lock(self.repo):
                self.assertTrue(lock_path.is_file())
                with mock.patch.object(fcntl, "flock", side_effect=observe_lock):
                    contender = pool.submit(take_lock)
                    self.assertTrue(blocked.wait(TEST_HANG_GUARD_SECS), "second worktree did not contend for refill")
                    self.assertFalse(acquired.is_set(), "second worktree entered a held refill lock")
            contender.result(timeout=TEST_HANG_GUARD_SECS)
        self.assertTrue(acquired.is_set(), "refill lock was not released on context exit")

    def test_record_waits_for_another_worktree_before_opening_the_ledger(self) -> None:
        worktree = self.root / "other-checkout"
        _ = self.git("worktree", "add", "-q", "-b", "other", str(worktree))
        lock_path = style_ledger.ledger_location(self.repo).database.parent / "record.lock"
        lock_path.parent.mkdir(parents=True)
        flock = fcntl.flock

        for verdict in ("clean", "removed"):
            with self.subTest(verdict=verdict), ExitStack() as stack:
                with lock_path.open("a") as lock:
                    flock(lock, fcntl.LOCK_EX)
                    holder = stack.enter_context(subprocess.Popen(
                        [sys.executable, "-c", "import sys\nsys.stdin.read()"],
                        stdin=subprocess.PIPE, pass_fds=(lock.fileno(),),
                    ))
                    _ = stack.callback(holder.kill)
                record = mock.Mock()
                record_removed = mock.Mock(return_value=style_ledger.removed_cell(
                    "ticket", "rule", self.sources[0], self.initial_tip))
                ledger = mock.Mock(spec=style_ledger.Ledger, record=record, record_removed=record_removed)

                @contextmanager
                def open_stub(*_args: object, **_kwargs: object) -> Generator[mock.Mock]:
                    self.assertIs(probe_existing_exclusive(lock_path), LockAvailability.HELD)
                    yield ledger
                    self.assertIs(probe_existing_exclusive(lock_path), LockAvailability.HELD)

                def observe_lock(descriptor: int, operation: int) -> None:
                    if operation == fcntl.LOCK_EX:
                        with self.assertRaises(BlockingIOError):
                            flock(descriptor, operation | fcntl.LOCK_NB)
                        opened.assert_not_called()
                        _ = holder.communicate(timeout=TEST_HANG_GUARD_SECS)
                    flock(descriptor, operation)

                arguments = ["style_ledger.py", "record", "--repo", str(worktree), "--rule", "rule",
                             "--path", self.sources[0], "--commit", self.initial_tip, "--ticket", "ticket",
                             "--worker", "worker", "--verdict", verdict]
                with (mock.patch.object(fcntl, "flock", side_effect=observe_lock),
                      mock.patch.object(style_ledger, "open_ledger", side_effect=open_stub) as opened,
                      mock.patch.object(sys, "argv", arguments), redirect_stdout(io.StringIO())):
                    style_ledger.main()
                self.assertEqual(holder.returncode, 0)
                opened.assert_called_once()
                (record if verdict == "clean" else record_removed).assert_called_once()
                self.assertIs(probe_existing_exclusive(lock_path), LockAvailability.AVAILABLE)

    def assert_generation_backfill(
        self, rows: tuple[tuple[str, str, str, str], ...], expected: dict[str, str],
        invalidations: tuple[tuple[int, str], ...] = (),
    ) -> None:
        """Upgrade distinct historical evidence through the real constructor transaction."""
        with self.ledger() as ledger:
            database = ledger.database
        with closing(sqlite3.connect(database)) as connection, connection:
            remove_generation_schema(connection)
            for id, (rule, blob, at, verdict) in enumerate(rows, 1):
                _ = connection.execute(
                    'INSERT INTO judgments(id,rule,rule_blob,input_scope,input_fingerprint,path,"commit",'
                    + "verdict,verdict_detail,ticket,worker,recorded_at) VALUES (?,?,?,'file','input','path','tip',?,'','outside',?,?)",
                    (id, rule, blob, verdict, str(id), at))
            _ = connection.executemany("INSERT INTO invalidated_held_judgments VALUES (?,?)", invalidations)
            _ = connection.execute("UPDATE schema_version SET version=29")
        with style_ledger.Ledger(self.repo, database):
            pass
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(dict(cast(list[tuple[str, str]], connection.execute("SELECT rule,rule_blob FROM rule_generations").fetchall())), expected)
            self.assertEqual(connection.execute("SELECT DISTINCT generation FROM rule_generations").fetchall(), [(0,)])
            invalidated = {style_ledger.base_rule(rows[id - 1][0]) for id, at in invalidations
                           if rows[id - 1][2] == at}
            self.assertEqual(connection.execute("SELECT id,generation FROM judgments ORDER BY id").fetchall(),
                             [(id, -1 if style_ledger.base_rule(rule) in invalidated and verdict != "removed" else 0)
                              for id, (rule, _, _, verdict) in enumerate(rows, 1)])
            self.assertEqual(connection.execute("SELECT id FROM active_judgments ORDER BY id").fetchall(),
                             [(id,) for id, (rule, _, _, verdict) in enumerate(rows, 1)
                              if style_ledger.base_rule(rule) not in invalidated or verdict == "removed"])

    def test_generation_backfill_timestamp_tie_uses_higher_id_blob(self) -> None:
        self.assert_generation_backfill((("rule", "first", "2", "clean"), ("rule", "second", "2", "held")),
                                        {"rule": "second"})

    def test_generation_backfill_newer_timestamp_wins_over_higher_id(self) -> None:
        self.assert_generation_backfill((("rule", "newer", "3", "clean"), ("rule", "older", "2", "held")),
                                        {"rule": "newer"})

    def test_generation_backfill_partitions_uncovered_component_with_its_base_rule(self) -> None:
        self.assert_generation_backfill((("rule", "base", "1", "clean"),
                                         ("rule#uncovered", "component", "2", "held")), {"rule": "component"})

    def test_generation_backfill_ranks_removed_and_invalidated_rows_and_keeps_barriers(self) -> None:
        self.assert_generation_backfill((("rule", "clean", "1", "clean"),
                                         ("rule#uncovered", "held", "2", "held"),
                                         ("rule", "removed", "3", "removed")), {"rule": "removed"}, ((2, "2"),))

    def test_generation_backfill_invalidation_requires_matching_timestamp(self) -> None:
        self.assert_generation_backfill((("rule", "clean", "1", "clean"),
                                         ("rule#uncovered", "held", "2", "held")), {"rule": "held"}, ((2, "old"),))

    def test_generation_backfill_preserves_embedded_marker_and_removes_one_suffix(self) -> None:
        self.assert_generation_backfill((("rule#uncovered.md", "embedded", "1", "clean"),
                                         ("rule.md", "other", "2", "held"),
                                         ("rule#uncovered#uncovered", "once", "3", "held")),
                                        {"rule#uncovered.md": "embedded", "rule.md": "other", "rule#uncovered": "once"},
                                        ((1, "1"),))

    def test_live_generation_writer_and_reconciliation_preserve_embedded_marker(self) -> None:
        rule = self.rule("embedded#uncovered-marker")
        rule_file = self.rule_dir / "embedded#uncovered-marker.md"
        with self.ledger() as ledger:
            ledger.set_tip(self.initial_tip, "main")
            ledger.record(rule, self.sources[0], self.initial_tip, self.blob(rule), "clean", ticket="outside", worker="old")
            _ = rule_file.write_text(rule_file.read_text() + "Changed body.\n")
            ledger.record(rule, self.sources[0], self.initial_tip, self.blob(rule), "clean", ticket="outside", worker="fresh")
            _ = ledger.withdraw_superseded({item.rule_id: item for item in rules.load_rules(self.repo)})
            self.assertEqual(next(ledger.cells(rule)).state, "current")
            self.assertEqual(tuple(judgment.rule_blob for judgment in ledger._judgments(rule, self.sources[0])), (self.blob(rule),))  # pyright: ignore[reportPrivateUsage]
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT rule,generation FROM rule_generations").fetchall(), [(rule, 1)])

    def test_generation_migration_preserves_prior_withdrawals_and_invalidations(self) -> None:
        rule = self.rule("legacy-generation")
        path = self.sources[0]
        rule_file = self.rule_dir / "legacy-generation.md"
        original = rule_file.read_text()
        with self.ledger() as ledger:
            ledger.set_tip(self.initial_tip, "main")
            blob = self.blob(rule)
            ledger.record(rule, path, self.initial_tip, blob, "clean", ticket="outside", worker="clean")
            finding = ledger.hold(rule, path, 1, "violation", "rename", "old", "new", blob, "outside")
            ledger.record(rule, path, self.initial_tip, blob, "held", ticket="outside", worker="held")
            _ = rule_file.write_text(original + "Body B.\n")
            _ = ledger.withdraw_superseded({item.rule_id: item for item in rules.load_rules(self.repo)})
            database = ledger.database
        with closing(sqlite3.connect(database)) as connection, connection:
            remove_generation_schema(connection)
            _ = connection.execute("INSERT INTO invalidated_held_judgments SELECT id,recorded_at FROM judgments WHERE verdict='held'")
            _ = connection.execute("UPDATE schema_version SET version=29")
        _ = rule_file.write_text(original)
        with self.ledger() as ledger:
            _ = ledger.withdraw_superseded({item.rule_id: item for item in rules.load_rules(self.repo)})
            self.assertNotEqual(next(ledger.cells(rule)).state, "current")
            self.assertIsInstance(ledger.named_held((finding.finding_id,))[0].state, style_ledger.Withdrawn)
            ledger.record(rule, path, self.initial_tip, blob, "clean", ticket="outside", worker="clean")
            self.assertEqual(next(ledger.cells(rule)).state, "current")

    def test_open_adds_withdrawal_indexes_to_an_existing_ledger(self) -> None:
        indexes = ("withdrawal_open_findings", "withdrawal_open_tickets", "withdrawal_recent_judgments")
        rule = self.rule("withdrawal-indexes")
        with self.ledger() as ledger:
            database = ledger.database
            finding = ledger.hold(rule, self.sources[0], 1, "rename", "rename", "old", "new",
                                  self.blob(rule), "outside")
        with closing(sqlite3.connect(database)) as connection, connection:
            _ = connection.execute("DROP INDEX withdrawal_open_findings")
            _ = connection.execute("DROP INDEX withdrawal_open_tickets")
            _ = connection.execute("DROP INDEX withdrawal_recent_judgments")
            version = cast(tuple[int], connection.execute("SELECT version FROM schema_version").fetchone())
            revision = cast(tuple[int], connection.execute("SELECT revision FROM ledger_revision").fetchone())
        for _ in range(2):
            with self.ledger() as ledger:
                self.assertEqual(ledger.named_held((finding.finding_id,)), (finding,))
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT version FROM schema_version").fetchone(), version)
            self.assertEqual(connection.execute("SELECT revision FROM ledger_revision").fetchone(), revision)
            self.assertEqual(connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='index' AND name IN (?,?,?) ORDER BY name", indexes,
            ).fetchall(), [(name,) for name in indexes])

    def test_migration_27_upgrades_copies_at_25_and_26_and_is_repeatable(self) -> None:
        rule = self.rule("pipeline")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("9", ticket_owner_id("names"), "read", "names", "crates/alpha", [self.sources[0]], [rule])
        ledger.ticket_assign("9", "main")
        _ = ledger.ticket_base("9")
        self.record(rule, self.sources[0], self.initial_tip, ticket="9")
        ledger.ticket_checkpoint("9", self.initial_tip)
        schema = {"bulk_workspace_tickets", "bulk_workspace_batch", "ticket_predecessors", "ticket_counter"}
        with closing(sqlite3.connect(ledger.database)) as fresh:
            self.assertEqual(fresh.execute("SELECT version FROM schema_version").fetchone(), (max(style_ledger.MIGRATIONS),))
            names = cast(list[tuple[str]], fresh.execute("SELECT name FROM sqlite_master").fetchall())
            self.assertTrue(schema.issubset({row[0] for row in names}))
            self.assertNotIn("tickets_one_assigned", {row[0] for row in names})
        for version in (25, 26):
            with self.subTest(version=version):
                database = self.root / f"existing-copy-{version}.sqlite"
                with closing(sqlite3.connect(ledger.database)) as source, closing(sqlite3.connect(database)) as copy:
                    source.backup(copy)
                    remove_generation_schema(copy)
                    _ = copy.executescript("""
                        DROP INDEX IF EXISTS tickets_one_assigned;
                        DROP TABLE ticket_predecessors;
                        CREATE UNIQUE INDEX tickets_one_open ON tickets(unit) WHERE state IN ('assigned','checkpointed');
                    """)
                    if version == 25:
                        _ = copy.execute("DROP TABLE bulk_workspace_tickets")
                    else:
                        _ = copy.execute("INSERT INTO bulk_workspace_tickets VALUES ('9','existing-batch')")
                    _ = copy.execute("UPDATE schema_version SET version=?", (version,))
                    copy.commit()
                    rows = copy.execute("SELECT * FROM tickets").fetchall()
                    # Migration 30 appends the initial generation to each preserved historical row.
                    judgments = copy.execute("SELECT *,0 FROM judgments").fetchall()
                for _ in range(2):
                    with style_ledger.Ledger(self.repo, database):
                        pass
                with closing(sqlite3.connect(database)) as copy:
                    self.assertEqual(copy.execute("SELECT version FROM schema_version").fetchone(), (max(style_ledger.MIGRATIONS),))
                    names = cast(list[tuple[str]], copy.execute("SELECT name FROM sqlite_master").fetchall())
                    self.assertTrue(schema.issubset({row[0] for row in names}))
                    self.assertNotIn("tickets_one_assigned", {row[0] for row in names})
                    self.assertEqual(copy.execute("SELECT * FROM tickets").fetchall(), rows)
                    self.assertEqual(copy.execute("SELECT * FROM judgments").fetchall(), judgments)
                    self.assertEqual(copy.execute("SELECT * FROM bulk_workspace_tickets").fetchall(),
                                     [("9", "existing-batch")] if version == 26 else [])
                    for _ in range(2):
                        _ = copy.executescript(style_ledger.MIGRATIONS[27])
                    self.assertEqual(copy.execute("SELECT name FROM sqlite_master WHERE name='tickets_one_open'").fetchall(), [])
                with style_ledger.Ledger(self.repo, database) as upgraded:
                    upgraded.ticket_add("10", ticket_owner_id("names"), "read", "names", "crates/beta", [self.sources[2]], [rule])
                    upgraded.ticket_assign("10", "main")
                    self.assertEqual(upgraded.ticket_base("10"), self.initial_tip)
                    self.assertEqual(len(upgraded.ticket_open(ticket_owner_id("names"))), 2)
        self.assertEqual(len(ledger.ticket_open(ticket_owner_id("names"))), 1)

        for source_version, route in ((40, "sql"), (40, "ledger"), (41, "sql"), (41, "ledger"),
                                      (42, "sql"), (42, "ledger"), (46, "sql"), (46, "ledger")):
            with self.subTest(candidate_migration=route, source_version=source_version):
                database = self.root / f"phase-one-{source_version}-{route}.sqlite"
                with closing(sqlite3.connect(database)) as connection:
                    for number, migration in sorted(style_ledger.MIGRATIONS.items()):
                        if number <= source_version:
                            _ = connection.executescript(migration)
                    _ = connection.execute(
                        "INSERT INTO refill_objects(object_store,object_id,reader_version,fact_kind,fact_key,line_count) "
                        + "VALUES ('store','blob',1,'line_count','',7)")
                    if source_version >= 42:
                        old_modules = json.dumps({"type": "scripts.style.style_plan.ModuleDeclarationText", "fields": {
                            "words": {"tuple": ["mod", "child", ";"]}, "starts": {"set": [0]},
                            "modules": {"tuple": []}, "declarations": {"tuple": []}}})
                        _ = connection.execute(
                            "INSERT INTO refill_inputs VALUES ('store','footprint_modules','blob',1,?)", (old_modules,))
                    _ = connection.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
                    _ = connection.execute("INSERT INTO schema_version VALUES (?)", (source_version,))
                    connection.commit()
                    if route == "sql":
                        for number, migration in sorted(style_ledger.MIGRATIONS.items()):
                            if number > source_version:
                                _ = connection.executescript(migration)
                if route == "ledger":
                    with style_ledger.Ledger(self.repo, database):
                        pass
                with closing(sqlite3.connect(database)) as connection, closing(sqlite3.connect(":memory:")) as fresh:
                    for _, migration in sorted(style_ledger.MIGRATIONS.items()):
                        _ = fresh.executescript(migration)
                    query = "SELECT name,sql FROM sqlite_master WHERE name LIKE 'refill_%' ORDER BY name"
                    schema_rows = cast(list[tuple[str, str]], connection.execute(query).fetchall())
                    self.assertEqual(schema_rows, cast(list[tuple[str, str]], fresh.execute(query).fetchall()))
                    counts = cast(list[tuple[int]], connection.execute(
                        "SELECT line_count FROM refill_objects WHERE fact_kind='line_count'").fetchall())
                    self.assertEqual(counts, [(7,)])
                    self.assertEqual(connection.execute(
                        "SELECT result FROM refill_inputs WHERE input_kind='footprint_modules'").fetchall(), [])

    def pipeline_tickets(self) -> tuple[style_ledger.Ledger, str, str]:
        rule = self.rule("pipeline")
        ledger = self.ledger()
        _ = self.git("branch", "style/main")
        ledger.set_tip(self.initial_tip, "style/main")
        # A queued lower-number id proves reconcile follows dependencies rather than textual/numeric ids.
        for ticket, path in (("10", self.sources[0]), ("2", self.sources[2]), ("11", self.sources[3])):
            ledger.ticket_add(ticket, ticket_owner_id("names"), "read", "names", path.split("/src/")[0], [path], [rule])
        ledger.ticket_assign("10", "main")
        _ = ledger.ticket_base("10")
        self.write(self.sources[0], "pub fn first() {}\n")
        first = self.commit("First ticket")
        self.record(rule, self.sources[0], first, ticket="10")
        ledger.ticket_checkpoint("10", first)
        ledger.ticket_assign("2", "main")
        self.assertEqual(ledger.ticket_base("2"), first)
        self.write(self.sources[2], "pub fn second() {}\n")
        second = self.commit("Second ticket")
        self.record(rule, self.sources[2], second, ticket="2")
        ledger.ticket_checkpoint("2", second)
        return ledger, first, second

    def test_pipeline_bounds_assignment_and_merge_waits_for_the_predecessor(self) -> None:
        ledger, _, second = self.pipeline_tickets()
        with self.assertRaisesRegex(style_ledger.LedgerError, "already has"):
            ledger.ticket_assign("11", "main")
        _ = self.git("update-ref", "refs/heads/style/main", second)
        with self.assertRaisesRegex(style_ledger.LedgerError, "waiting for predecessor 10"):
            _ = ledger.ticket_merge("2")
        self.assertEqual(len(ledger.ticket_open(ticket_owner_id("names"))), 2)
        _ = ledger.ticket_merge("10")
        _ = ledger.ticket_merge("2")
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names")), ())

    def test_pipeline_reconcile_merges_predecessors_before_successors(self) -> None:
        ledger, _, second = self.pipeline_tickets()
        _ = self.git("update-ref", "refs/heads/style/main", second)
        output = self.cli("reconcile", "--branch-point", "main", "--style-branch", "style/main")
        self.assertLess(output.stdout.index("ticket 10:"), output.stdout.index("ticket 2:"))
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names")), ())

    def test_pipeline_growth_merge_refuses_legacy_overlap_even_after_predecessor_merged(self) -> None:
        ledger, _, second = self.pipeline_tickets()
        _ = self.git("update-ref", "refs/heads/style/main", second)
        add_saved_reservation_path(ledger, "2", self.sources[0], style_ledger.ReservationRole.SOURCE)
        with self.assertRaisesRegex(style_ledger.LedgerError, "overlap: " + self.sources[0]):
            _ = ledger.ticket_merge("10")
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET state='merged' WHERE id='10'")
        with self.assertRaisesRegex(style_ledger.LedgerError, "overlap: " + self.sources[0]):
            _ = ledger.ticket_merge("2")
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names"))[0]["state"], "checkpointed")

    def test_pipeline_assignment_refuses_an_assigned_predecessor_and_wrong_branch_tip(self) -> None:
        rule = self.rule("pipeline")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        for number in (1, 2):
            ledger.ticket_add(f"{number}", ticket_owner_id("names"), "read", "names", "crates/alpha", [self.sources[number - 1]], [rule])
        ledger.ticket_assign("1", "main")
        with self.assertRaisesRegex(style_ledger.LedgerError, "already has"):
            ledger.ticket_assign("2", "main")
        self.record(rule, self.sources[0], self.initial_tip, ticket="1")
        ledger.ticket_checkpoint("1", self.initial_tip)
        self.write(self.sources[0], "pub fn unrelated() {}\n")
        _ = self.commit("Wrong branch tip")
        with self.assertRaisesRegex(style_ledger.LedgerError, "branch must start at waiting checkpoint"):
            ledger.ticket_assign("2", "main")
        self.assertEqual(len(ledger.ticket_open(ticket_owner_id("names"))), 1)

    def test_migration_25_backfills_from_merged_build_ticket_else_the_finding(self) -> None:
        database = self.root / "version-24.sqlite"
        rule = self.rule("backfill")
        with closing(sqlite3.connect(database)) as connection, connection:
            for number, migration in sorted(style_ledger.MIGRATIONS.items()):
                if number <= 24:
                    _ = connection.executescript(migration)
            _ = connection.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (24)")
            for ticket, state in (("merged", "merged"), ("pending", "checkpointed")):
                _ = connection.execute(
                    "INSERT INTO tickets(id,unit,kind,family,rule,crate,files,sites,rules,rule_blobs,state,branch,"
                    + "checkpoint,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ticket, ticket, "proposal", "names", rule, "crates/alpha", "[]", "[]", "[]", "{}", state,
                     "main", "", "created", "2026-10-20T08:00:00+00:00"),
                )
            for finding_id, state, ticket in (("merged-build", "built", "merged"), ("pending-build", "built", "pending"),
                                               ("no-ticket", "built", ""), ("missing-ticket", "built", "missing"),
                                               ("not-built", "filed", "merged")):
                _ = connection.execute(
                    "INSERT INTO held_findings(finding_id,rule,path,line,text,kind,before,after,rule_blob,ticket,state,"
                    + "proposal,created_at,updated_at,build_ticket) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (finding_id, rule, self.sources[0], 1, "change", "type", "u32", "u64", self.blob(rule), "judge",
                     state, "", "created", "2026-10-21T09:00:00+00:00", ticket),
                )
            legacy_times = dict(cast(list[tuple[str, str]], connection.execute(
                f"SELECT h.finding_id,{style_ledger.legacy_built_at_sql('h')} FROM held_findings h WHERE h.state='built'",
            ).fetchall()))
        with style_ledger.Ledger(self.repo, database):
            pass
        with closing(sqlite3.connect(database)) as connection:
            rows = cast(list[tuple[str, str]], connection.execute(
                "SELECT finding_id,built_at FROM held_findings ORDER BY finding_id",
            ).fetchall())
            self.assertEqual(dict(rows), {
                "merged-build": "2026-10-20T08:00:00+00:00",
                "pending-build": "2026-10-21T09:00:00+00:00",
                "no-ticket": "2026-10-21T09:00:00+00:00",
                "missing-ticket": "2026-10-21T09:00:00+00:00", "not-built": "",
            })
            self.assertEqual({finding: at for finding, at in rows if finding != "not-built"}, legacy_times)
            self.assertEqual(connection.execute("SELECT * FROM refill_results").fetchall(), [])

    def test_record_refill_upserts_only_the_outcome_and_leaves_reserved_columns_alone(self) -> None:
        ledger = self.ledger()
        first = "2026-10-27T08:15:00+00:00"
        later = "2026-10-28T09:30:00+00:00"
        with (mock.patch.object(rules, "load_rules", side_effect=AssertionError("record_refill loads no catalog")),
              mock.patch.object(style_ledger, "open_ledger", side_effect=AssertionError("record_refill runs no migration"))):
            with mock.patch.object(style_ledger, "_now", return_value=first):
                style_ledger.record_refill(self.repo, "names", "phase written")
            self.assertEqual(self.refill_result(ledger.database), (first, "phase written", "", 0, 0, 0, 0))
            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                _ = connection.execute("UPDATE refill_results SET split_at=?,ready=1,changed=2,structure=3,other=4", (first,))
            with mock.patch.object(style_ledger, "_now", return_value=later):
                style_ledger.record_refill(self.repo, "names", "repair first")
                style_ledger.record_refill(self.repo, "types", "board unavailable")
            self.assertEqual(self.refill_result(ledger.database), (later, "repair first", first, 1, 2, 3, 4))
            self.assertEqual(self.refill_result(ledger.database, "types"), (later, "board unavailable", "", 0, 0, 0, 0))
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM refill_results").fetchone(), (2,))

    def test_record_refill_does_nothing_without_a_database_or_table(self) -> None:
        database = style_ledger.ledger_location(self.repo).database
        style_ledger.record_refill(self.repo, "names", "repair first")
        self.assertFalse(database.exists())
        database.parent.mkdir(parents=True)
        with closing(sqlite3.connect(database)) as connection, connection:
            _ = connection.execute("CREATE TABLE existing(value TEXT)")
            _ = connection.execute("INSERT INTO existing VALUES ('kept')")
        before = database.read_bytes()
        style_ledger.record_refill(self.repo, "names", "no work")
        self.assertEqual(database.read_bytes(), before)
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [("existing",)])

    def test_a_first_split_inserts_counts_without_inventing_a_refill(self) -> None:
        ledger = self.ledger()
        measured_at = "2026-10-28T10:01:02+00:00"
        split = style_ledger.RecordedSplit(7, 6, 5, 4, measured_at)
        with (mock.patch.object(rules, "load_rules", side_effect=AssertionError("no catalog write")),
              mock.patch.object(style_ledger, "open_ledger", side_effect=AssertionError("no migration"))):
            style_ledger.record_split(self.repo, "names", split)
        self.assertEqual(self.refill_result(ledger.database), ("", "", measured_at, 7, 6, 5, 4))

    def test_the_split_blob_cache_reads_each_tree_once_and_keeps_versions_distinct(self) -> None:
        path = self.sources[0]
        old = (self.repo / path).read_text()
        self.write(path, "pub fn changed() -> u64 { 2 }\n")
        current = self.commit("Change one source")
        read = style_ledger._git  # pyright: ignore[reportPrivateUsage]
        trees: list[tuple[str, ...]] = []

        def git(repo: Path, *arguments: str) -> str:
            if arguments[0] == "ls-tree":
                trees.append(arguments)
            return read(repo, *arguments)

        with mock.patch.object(style_ledger, "_git", side_effect=git):
            cache = style_ledger.GitReadCache(self.repo)
            for _ in range(2):
                self.assertEqual(cache.text(self.initial_tip, path), old)
                self.assertEqual(cache.text(current, path), "pub fn changed() -> u64 { 2 }\n")
                self.assertEqual(cache.blob(current, self.sources[1]), cache.blob(self.initial_tip, self.sources[1]))
        self.assertEqual(len(trees), 2)
        self.assertEqual({arguments[-1] for arguments in trees}, {self.initial_tip, current})
        self.assertTrue(all(any(option.startswith("-") and "r" in option for option in arguments[1:-1])
                            for arguments in trees))

    def test_git_read_cache_and_ledgers_resolve_a_branch_again_after_it_moves(self) -> None:
        cache = style_ledger.GitReadCache(self.repo)
        ledger = self.ledger()
        with style_ledger.Ledger(self.repo, ledger.database, git_cache=cache) as cached_ledger:
            self.assertEqual(cache.tip("main").commit, self.initial_tip)
            self.assertEqual(cached_ledger._tip("main").commit, self.initial_tip)  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(ledger._tip("main").commit, self.initial_tip)  # pyright: ignore[reportPrivateUsage]
            self.write(self.sources[0], "pub fn advanced() {}\n")
            current = self.commit("Advance main after caching its tip")
            with self.subTest(reader="cache"):
                self.assertEqual(cache.tip("main").commit, current)
            with self.subTest(reader="cached ledger"):
                self.assertEqual(cached_ledger._tip("main").commit, current)  # pyright: ignore[reportPrivateUsage]
            with self.subTest(reader="ledger"):
                self.assertEqual(ledger._tip("main").commit, current)  # pyright: ignore[reportPrivateUsage]
            self.assertNotIn("main", cache.tips)
            self.assertEqual(cache.tip(self.initial_tip).commit, self.initial_tip)

    def test_site_proof_shares_blob_reads_with_the_split_cache(self) -> None:
        source = "fn work() {\n    let old = 791;\n}\n"
        ledger, _, finding = self.site_fixture(source=source)
        base = ledger.synced_commit()
        tip = self.commit_tip(ledger, {PARENT_FILE: "// header\n" + source})
        cache = style_ledger.GitReadCache(self.repo)
        with mock.patch.object(style_ledger, "blob_contents", wraps=style_ledger.blob_contents) as reads:
            self.assertEqual(cache.file(base, PARENT_FILE), source.encode())
            self.assertEqual(cache.file(tip, PARENT_FILE), ("// header\n" + source).encode())
            # The direct site read and the declaration step's batched preparation share those bytes.
            with style_ledger.Ledger(self.repo, ledger.database, git_cache=cache) as cached_ledger:
                self.assertIsInstance(self.strict_site(cached_ledger, finding, tip), style_ledger.UnchangedSite)
            with style_ledger.Ledger(self.repo, ledger.database, git_cache=cache) as cached_ledger:
                self.assertIsInstance(cached_ledger.finding_site(finding, tip), style_ledger.UnchangedSite)
        requested = [blob for call in reads.call_args_list for blob in cast(dict[str, str], call.args[1]).values()]
        for commit in (base, tip):
            with self.subTest(commit=commit):
                self.assertEqual(requested.count(cache.blob(commit, PARENT_FILE)), 1)

    def test_split_write_uses_a_small_busy_timeout_on_a_locked_ledger(self) -> None:
        ledger = self.ledger()
        previous = style_ledger.RecordedSplit(9, 8, 7, 6, "2026-10-27T12:00:00+00:00")
        style_ledger.record_split(self.repo, "names", previous)
        before = self.refill_result(ledger.database)
        with closing(sqlite3.connect(ledger.database)) as writer:
            _ = writer.execute("BEGIN IMMEDIATE")
            connect = sqlite3.connect
            busy_budgets: list[int] = []

            def observe_timeout(action: int, pragma: str | None, value: str | None,
                                _schema: str | None, _trigger: str | None) -> int:
                if action == sqlite3.SQLITE_PRAGMA and pragma == "busy_timeout" and value is not None:
                    busy_budgets.append(int(value))
                return sqlite3.SQLITE_OK

            def observe_connect(database: str, *, uri: bool, timeout: float) -> sqlite3.Connection:
                connection = connect(database, uri=uri, timeout=timeout)
                connection.set_authorizer(observe_timeout)
                return connection

            deadline = style_ledger.SplitDeadline(0.05, 0.05 / 60, lambda: 0.0)
            attempted = style_ledger.RecordedSplit(1, 2, 3, 4, "2026-10-28T12:00:00+00:00")
            with (mock.patch.object(sqlite3, "connect", side_effect=observe_connect),
                  self.assertRaises(style_ledger.SplitTimedOut) as caught):
                style_ledger.record_split_at(ledger.database, "names", attempted, deadline=deadline)
            writer.rollback()
        self.assertIsInstance(caught.exception.__cause__, sqlite3.OperationalError)
        self.assertEqual(str(caught.exception.__cause__), "database is locked")
        self.assertEqual(busy_budgets, [50])
        self.assertEqual(self.refill_result(ledger.database), before)

    def test_a_later_split_preserves_the_refill_and_a_refill_preserves_the_split(self) -> None:
        ledger = self.ledger()
        first_at = "2026-10-27T12:00:00+00:00"
        later_at = "2026-10-28T10:00:00+00:00"
        with mock.patch.object(style_ledger, "_now", return_value=first_at):
            style_ledger.record_refill(self.repo, "names", "phase written")
        style_ledger.record_split(self.repo, "names", style_ledger.RecordedSplit(1, 2, 3, 4, first_at))
        style_ledger.record_split(self.repo, "names", style_ledger.RecordedSplit(0, 0, 0, 0, later_at))
        self.assertEqual(self.refill_result(ledger.database), (first_at, "phase written", later_at, 0, 0, 0, 0))
        with mock.patch.object(style_ledger, "_now", return_value=later_at):
            style_ledger.record_refill(self.repo, "names", "waiting for sync")
        self.assertEqual(self.refill_result(ledger.database), (later_at, "waiting for sync", later_at, 0, 0, 0, 0))

    def test_withdraw_duplicates_is_idempotent_refuses_an_open_ticket_and_the_held_list_names_the_duplicate(self) -> None:
        rule, issue, ids = self.decision_findings()
        ledger = self.ledger()
        bare = [ledger.hold(rule, path, 5, "required change", "rename", "Old", "New", self.blob(rule), "outside").finding_id
                for path in self.sources[:2]]
        for finding_id in bare:
            ledger.file_held(finding_id, issue)
        duplicates = [style_ledger.BareDuplicate(finding_id, qualified, issue) for finding_id, qualified in zip(bare, ids)]
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [self.sources[1]], [rule],
                          proposal=str(issue), finding_ids=(bare[1],))
        before = self.held_rows(ledger.database)
        with self.assertRaisesRegex(style_ledger.LedgerError, re.escape(f"{bare[1]}: build ticket 1 still holds the finding")):
            ledger.withdraw_duplicates(duplicates)
        self.assertEqual(self.held_rows(ledger.database), before)
        ledger.withdraw_duplicates(duplicates[:1])
        withdrawn = self.held_rows(ledger.database)
        ledger.withdraw_duplicates(duplicates[:1])
        self.assertEqual(self.held_rows(ledger.database), withdrawn)
        held = {finding.finding_id: finding.state for finding in ledger.proposal_findings(issue)}
        self.assertEqual((held[bare[0]], held[bare[1]]),
                         (style_ledger.Withdrawn(issue, style_ledger.DuplicateOf(ids[0])), style_ledger.Filed(issue)))
        listed = {cast(str, finding["finding_id"]): finding
                  for finding in cast(list[dict[str, object]], json.loads(self.cli("held", "list", "--json").stdout))}
        self.assertEqual((listed[bare[0]]["withdrawn_by"], listed[bare[0]]["duplicate_of"]), (0, ids[0]))
        self.assertNotIn("duplicate_of", listed[bare[1]])
        lines = {line.split("\t")[0]: line.split("\t")[3:] for line in self.cli("held", "list").stdout.splitlines()}
        self.assertEqual((lines[bare[0]], lines[bare[1]]), (["withdrawn", f"duplicate of {ids[0]}"], ["filed"]))

    def test_a_person_reading_stays_on_the_row_and_the_held_list_shows_it_by_state(self) -> None:
        rule_id = self.rule("read")
        self.set_tip(self.initial_tip)
        not_applied, checked, applied = (self.hold_finding(rule_id, line) for line in (1, 2, 3))
        proposal = self.root / "issues/rename.md"
        ledger = self.ledger()
        for finding in (not_applied, checked, applied):
            ledger.file_held(finding, proposal)
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET state='built'")
        ledger.return_to_filed({not_applied: style_ledger.ReadByPerson("nate"), checked: style_ledger.NotReadByPerson()})
        ledger.record_person_applied({applied: style_ledger.ReadByPerson("ana")})
        with self.assertRaisesRegex(style_ledger.LedgerError, f"{checked}: finding is not built"):
            ledger.record_person_applied({checked: style_ledger.ReadByPerson("ana")})
        held = {finding.finding_id: finding for finding in ledger.proposal_findings(proposal)}
        self.assertEqual([(held[finding].state, held[finding].reading) for finding in (not_applied, checked, applied)],
                         [(style_ledger.Filed(proposal), style_ledger.ReadByPerson("nate")),
                          (style_ledger.Filed(proposal), style_ledger.NotReadByPerson()),
                          (style_ledger.Built(proposal), style_ledger.ReadByPerson("ana"))])
        expected = ledger.held_findings(style_ledger.AllHeldFindings())
        with mock.patch.object(ledger, "_held", side_effect=AssertionError("bulk read used a point lookup")):
            for selection in (style_ledger.AllHeldFindings(), style_ledger.HeldFindingsInState("filed"),
                              style_ledger.HeldFindingsInState("built"), style_ledger.UnfiledFindingsFromOpenTickets()):
                with self.subTest(selection=selection):
                    queries: list[str] = []
                    ledger_connection = ledger._connection  # pyright: ignore[reportPrivateUsage]
                    ledger_connection.set_trace_callback(queries.append)
                    try:
                        observed = ledger.held_findings(selection)
                    finally:
                        ledger_connection.set_trace_callback(None)
                    self.assertEqual(sum("FROM held_findings h LEFT JOIN" in query for query in queries), 1)
                    if isinstance(selection, style_ledger.AllHeldFindings):
                        self.assertEqual(observed, expected)
                    elif isinstance(selection, style_ledger.HeldFindingsInState):
                        expected_state = style_ledger.Filed if selection.state == "filed" else style_ledger.Built
                        self.assertEqual(observed, tuple(finding for finding in expected if isinstance(finding.state, expected_state)))
                    else:
                        self.assertEqual(observed, ())
        shown = {not_applied: "filed again by nate: a person read the code", checked: "",
                 applied: "applied, read by ana: a person read the code"}
        listed = cast(list[dict[str, object]], json.loads(self.cli("held", "list", "--json").stdout))
        self.assertEqual({finding["finding_id"]: finding["reading"] for finding in listed}, shown)
        lines = {line.split("\t")[0]: line.split("\t")[4:] for line in self.cli("held", "list").stdout.splitlines()}
        self.assertEqual(lines, {finding: [text] if text else [] for finding, text in shown.items()})
        # A later state change keeps the reading.
        ledger.waive_held(not_applied, style_ledger.WaiveByPerson("nate"))
        self.assertEqual(ledger.proposal_findings(proposal)[0].reading, style_ledger.ReadByPerson("nate"))

    def test_decision_migration_eleven_preserves_version_ten_findings_and_tickets(self) -> None:
        rule = self.rule("read")
        database = self.root / "version-ten.sqlite"
        with closing(sqlite3.connect(database)) as connection:
            for number, migration in sorted(style_ledger.MIGRATIONS.items()):
                if number <= 10:
                    _ = connection.executescript(migration)
            _ = connection.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (10)")
            _ = connection.execute("INSERT INTO held_findings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   ("legacy", rule, self.sources[0], 2, "change", "rename", "old", "new", self.blob(rule),
                                    "1001", "filed", str(self.root / "issue.md"), "created", "updated"))
            _ = connection.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   ("1001", style_unit_id("read"), "read", "names", "", "crates/alpha", json.dumps(list(self.sources[:2])), "[]",
                                    json.dumps([rule]), json.dumps({rule: self.blob(rule)}), "assigned", "refs/heads/main", "", "created", "updated", "", "", "[]"))
            connection.commit()
        with style_ledger.Ledger(self.repo, database) as ledger:
            finding, = ledger.proposal_findings(self.root / "issue.md")
            self.assertEqual((finding.finding_id, finding.before, finding.after, finding.ticket), ("legacy", "old", "new", "1001"))
            self.assertIsInstance(finding.build_ticket, style_ledger.NoBuildTicket)
            self.assertEqual(ledger.ticket_open(ticket_owner_id("read"))[0]["files"], list(self.sources[:2]))
            ledger.record_candidate("1001", self.sources[0], 2, "Check this idea")
            self.assertEqual(ledger.rule_candidates()[0].idea, "Check this idea")

    def test_file_scope_verdict_crate_clean_tracks_only_its_file_and_rule(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        ledger.record(rule, self.sources[0], self.initial_tip, self.blob(rule), "clean",
                      input_scope=style_ledger.DeclaredInputScope.FILE)
        self.record(rule, self.sources[1], self.initial_tip)
        self.write(self.sources[1], "pub fn sibling_changed() {}\n")
        self.set_tip(self.commit("Change sibling"))
        self.assertEqual(self.states(rule)[self.sources[0]], "current")
        self.assertEqual(self.states(rule)[self.sources[1]], "stale")
        self.assertEqual(next(row for row in ledger.rule_counts(style_ledger.WholeRepository())
                              if row.rule_id == rule).current, 1)
        self.write(self.sources[0], "pub fn own_file_changed() {}\n")
        tip = self.commit("Change judged file")
        self.set_tip(tip)
        self.assertEqual(self.states(rule)[self.sources[0]], "stale")
        ledger.record(rule, self.sources[0], tip, self.blob(rule), "clean",
                      input_scope=style_ledger.DeclaredInputScope.FILE)
        _ = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n# Revised rule\n")
        self.assertEqual(self.states(rule)[self.sources[0]], "stale")

    def test_file_scope_verdict_module_exception_tracks_only_its_file_and_rule(self) -> None:
        rule = self.rule("structure", "tier: D\nfamily: modules\n")
        path, sibling, _, base = self.structure_module()
        self.set_tip(base)
        ledger = self.ledger()
        ledger.record(rule, path, base, self.blob(rule), "exception",
                      input_scope=style_ledger.DeclaredInputScope.FILE)
        self.record(rule, sibling, base, "exception")
        self.write(sibling, "pub fn sibling_changed() {}\n")
        self.set_tip(self.commit("Change module sibling"))
        self.assertEqual(self.states(rule)[path], "current")
        self.assertEqual(self.states(rule)[sibling], "stale")
        self.write(path, "pub fn own_file_changed() {}\n")
        tip = self.commit("Change module file")
        self.set_tip(tip)
        self.assertEqual(self.states(rule)[path], "stale")
        ledger.record(rule, path, tip, self.blob(rule), "exception",
                      input_scope=style_ledger.DeclaredInputScope.FILE)
        _ = self.rule("structure", "tier: D\nfamily: modules\n# Revised rule\n")
        self.assertEqual(self.states(rule)[path], "stale")

    def test_file_scope_verdict_rejects_other_verdicts(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        ledger = self.ledger()
        for verdict in ("fixed", "waived"):
            with self.subTest(verdict=verdict), self.assertRaisesRegex(style_ledger.LedgerError, verdict):
                ledger.record(rule, self.sources[0], self.initial_tip, self.blob(rule), verdict,
                              input_scope=style_ledger.DeclaredInputScope.FILE)
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM judgments").fetchone(), (0,))

    def test_scoped_verdict_without_input_scope_is_refused_on_crate_and_module_cells(self) -> None:
        read = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        structure = self.rule("structure", "tier: D\nfamily: modules\n")
        module_path, _, _, base = self.structure_module()
        ledger = self.ledger()
        refusal = "say --input-scope file \\(the verdict rests on this file alone; .*--input-scope rule \\("
        for rule, path in ((read, self.sources[0]), (structure, module_path)):
            for verdict in style_ledger.SCOPED_VERDICTS:
                with self.subTest(rule=rule, verdict=verdict), self.assertRaisesRegex(style_ledger.LedgerError, refusal):
                    ledger.record(rule, path, base, self.blob(rule), verdict)
        result = self.cli("record", "--rule", read, "--path", self.sources[0], "--commit", base,
                          "--rule-blob", self.blob(read), "--verdict", "clean", "--ticket", "outside", "--worker", "test", success=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{read}: {self.sources[0]}: say --input-scope file", result.stderr)
        self.assertIn("or --input-scope rule", result.stderr)
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM judgments").fetchone(), (0,))

    def test_scoped_verdicts_record_with_either_declared_scope(self) -> None:
        read = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        structure = self.rule("structure", "tier: D\nfamily: modules\n")
        module_path, _, _, base = self.structure_module()
        ledger = self.ledger()
        recorded: list[tuple[str, str, str, str]] = []
        for rule, path in ((read, self.sources[0]), (structure, module_path)):
            _ = ledger.hold(rule, path, 1, "Required change", "restructure", "before", "after", self.blob(rule), "outside")
            for verdict in style_ledger.SCOPED_VERDICTS:
                for scope in style_ledger.DeclaredInputScope:
                    ledger.record(rule, path, base, self.blob(rule), verdict, ticket=f"{verdict}-{scope}",
                                  input_scope=scope)
                    recorded.append((rule, verdict, scope.value, self.git("rev-parse", f"{base}:{path}")
                                     if scope == style_ledger.DeclaredInputScope.FILE else ""))
        with closing(sqlite3.connect(ledger.database)) as connection:
            rows = cast(list[tuple[str, str, str, str, str]], connection.execute(
                "SELECT rule,verdict,declared_scope,input_scope,input_fingerprint FROM judgments ORDER BY id").fetchall())
        self.assertEqual([(rule, verdict, declared, fingerprint if declared == "file" else "")
                          for rule, verdict, declared, _, fingerprint in rows], recorded)
        self.assertEqual({(declared, scope) for _, _, declared, scope, _ in rows},
                         {("file", "file"), ("rule", "crate"), ("rule", "module")})

    def test_file_scoped_held_verdict_stays_current_after_a_crate_change(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        findings: dict[str, style_ledger.HeldFinding] = {}
        for path, scope in ((self.sources[0], style_ledger.DeclaredInputScope.FILE),
                            (self.sources[1], style_ledger.DeclaredInputScope.RULE)):
            findings[path] = ledger.hold(rule, path, 1, "Rename value", "rename", "value", "amount", self.blob(rule), "outside")
            ledger.record(rule, path, self.initial_tip, self.blob(rule), "held", ticket="outside", input_scope=scope)
        self.write("crates/alpha/src/added.rs", "pub fn added() {}\n")
        self.set_tip(self.commit("Add a file to the crate"))
        self.assertEqual({path: state for path, state in self.states(rule).items() if path in findings},
                         {self.sources[0]: "current", self.sources[1]: "stale"})
        self.assertEqual(next(row for row in ledger.rule_counts(style_ledger.WholeRepository())
                              if row.rule_id == rule).held, 1)
        outcomes = ledger.decline_findings((finding.finding_id for finding in findings.values()), "declined", style_ledger.WaiveByPerson("user"))
        self.assertIsInstance(outcomes[findings[self.sources[0]].finding_id], style_ledger.CellWaived)
        self.assertIsInstance(outcomes[findings[self.sources[1]].finding_id], style_ledger.InputChangedSinceJudged)

    def test_local_rule_cell_requires_an_input_scope_like_a_catalog_rule(self) -> None:
        local_dir = self.repo / "docs/style"
        local_dir.mkdir(parents=True)
        _ = (local_dir / "local.md").write_text("---\ntier: C\nfamily: names\ninput_scope: crate\n---\n# Local\n")
        rule = "local:docs/style/local.md"
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        with self.assertRaisesRegex(style_ledger.LedgerError, f"{rule}: {self.sources[0]}: say --input-scope file"):
            ledger.record(rule, self.sources[0], self.initial_tip, self.blob(rule), "clean")
        ledger.record(rule, self.sources[0], self.initial_tip, self.blob(rule), "clean",
                      input_scope=style_ledger.DeclaredInputScope.FILE)
        ledger.record(rule, self.sources[1], self.initial_tip, self.blob(rule), "clean",
                      input_scope=style_ledger.DeclaredInputScope.RULE)
        self.write("crates/alpha/src/added.rs", "pub fn added() {}\n")
        self.set_tip(self.commit("Add a file to the crate"))
        self.assertEqual({path: state for path, state in self.states(rule).items() if path in self.sources[:2]},
                         {self.sources[0]: "current", self.sources[1]: "stale"})

    def test_cells_without_file_scope_record_without_an_input_scope(self) -> None:
        read = self.rule("read")
        crate_read = self.rule("crate-read", "tier: C\nfamily: types\ninput_scope: crate\n")
        manifest = self.rule("manifest", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        structure = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        ledger = self.ledger()
        cells: tuple[tuple[str, str, style_ledger.Verdict], ...] = (
            (read, self.sources[0], "clean"), (manifest, "crates/alpha", "held"),
            (structure, "crates/alpha", "exception"),
            (crate_read, self.sources[0], "fixed"), (crate_read, self.sources[1], "waived"),
        )
        _ = ledger.hold(manifest, "crates/alpha", 1, "Change manifest", "restructure", "before", "after", self.blob(manifest), "outside")
        for rule, path, verdict in cells:
            ledger.record(rule, path, self.initial_tip, self.blob(rule), verdict)
        with closing(sqlite3.connect(ledger.database)) as connection:
            rows = cast(list[tuple[str, str, str]], connection.execute(
                "SELECT rule,path,declared_scope FROM judgments ORDER BY id").fetchall())
        self.assertEqual(rows, [(rule, path, "rule") for rule, path, _ in cells])

    def test_file_scope_verdict_rejects_manifest_crate_and_excluded_paths(self) -> None:
        manifest = self.rule("manifest", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        structure = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        read = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        ledger = self.ledger()
        for rule, path in ((manifest, "crates/alpha"), (manifest, self.sources[0]),
                           (structure, "crates/alpha"), (read, "crates/alpha/vendor/embedded.rs")):
            with self.subTest(rule=rule, path=path), self.assertRaises(style_ledger.LedgerError):
                ledger.record(rule, path, self.initial_tip, self.blob(rule), "clean",
                              input_scope=style_ledger.DeclaredInputScope.FILE)

    def test_file_scope_verdict_already_file_scope_preserves_behavior(self) -> None:
        rule = self.rule("read")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        ledger.record(rule, self.sources[0], self.initial_tip, self.blob(rule), "clean",
                      input_scope=style_ledger.DeclaredInputScope.FILE)
        self.write(self.sources[1], "pub fn sibling_changed() {}\n")
        self.set_tip(self.commit("Change sibling"))
        self.assertEqual(self.states(rule)[self.sources[0]], "current")
        self.write(self.sources[0], "pub fn own_file_changed() {}\n")
        self.set_tip(self.commit("Change judged file"))
        self.assertEqual(self.states(rule)[self.sources[0]], "stale")

        listed = self.rule("shell", "tier: B\nfamily: values\ninput_scope: crate\ncandidates:\n"
                           + "  kind: regex\n  pattern: cargo test\n  globs: ['*.sh']\n  surface: whole\n")
        script = "crates/alpha/check.sh"
        self.write(script, "cargo test\n")
        tip = self.commit("Add already file-scoped shell site")
        self.set_tip(tip)
        ledger.record(listed, script, tip, self.blob(listed), "exception",
                      input_scope=style_ledger.DeclaredInputScope.FILE)
        self.write(self.sources[0], "pub fn unrelated_change() {}\n")
        self.set_tip(self.commit("Change source outside shell cell"))
        self.assertEqual(self.states(listed), {script: "current"})
        self.write(script, "cargo test --workspace\n")
        self.set_tip(self.commit("Change shell cell"))
        self.assertEqual(self.states(listed), {script: "stale"})

    def test_file_scope_verdict_no_op_keeps_older_ancestor_current(self) -> None:
        rule = self.rule("read")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.record(rule, self.sources[0], self.initial_tip, self.blob(rule), "clean")
        _ = self.git("checkout", "-q", "-b", "outside")
        self.write("README.md", "Unmerged work\n")
        unmerged = self.commit("Work outside the synced branch")
        ledger.record(rule, self.sources[0], unmerged, self.blob(rule), "exception",
                      input_scope=style_ledger.DeclaredInputScope.FILE)
        cell = next(cell for cell in ledger.cells(rule=rule) if cell.path == self.sources[0])
        self.assertEqual(cell.state, "current")

    def test_file_scope_verdict_cli_passes_declaration_and_persists_file_fingerprint(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        self.set_tip(self.initial_tip)
        _ = self.subprocess_cli("record", "--rule", rule, "--path", self.sources[0], "--commit", self.initial_tip,
                     "--rule-blob", self.blob(rule), "--verdict", "exception", "--ticket", "outside",
                     "--worker", "test", "--input-scope", "file")
        with closing(sqlite3.connect(self.ledger().database)) as connection:
            row = cast(tuple[str, str], connection.execute("SELECT declared_scope,input_fingerprint FROM judgments").fetchone())
        self.assertEqual(row, ("file", self.git("rev-parse", f"{self.initial_tip}:{self.sources[0]}")))
        self.write(self.sources[1], "pub fn sibling_changed() {}\n")
        self.set_tip(self.commit("Change sibling"))
        status = cast(LedgerStatus, json.loads(self.cli("status", "--json").stdout))
        cell = next(cell for cell in status["cells"] if cell["rule"] == rule and cell["path"] == self.sources[0])
        self.assertEqual(cell["state"], "current")

    def test_rule_reads_stays_current_after_unrelated_crate_and_module_changes(self) -> None:
        crate_rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        module_rule = self.rule("structure", "tier: D\nfamily: modules\n")
        module_path, _, _, base = self.structure_module()
        self.set_tip(base)
        for rule, path in ((crate_rule, self.sources[0]), (module_rule, module_path)):
            _ = self.ledger().hold(rule, path, 1, "Required change", "restructure", "before", "after",
                                   self.blob(rule), "outside")
        self.write("crates/alpha/src/added.rs", "pub fn added() {}\n")
        self.write("crates/alpha/src/theme/added.rs", "pub fn added() {}\n")
        self.set_tip(self.commit("Change unrelated crate and module files"))
        for rule, path in ((crate_rule, self.sources[0]), (module_rule, module_path)):
            for verdict in style_ledger.SCOPED_VERDICTS:
                with self.subTest(rule=rule, verdict=verdict):
                    self.record_reads(rule, path, base, (self.sources[1],), verdict=verdict, ticket=verdict)
                    self.assertEqual(self.states(rule)[path], "current")

    def test_rule_reads_becomes_stale_when_own_file_changes(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        self.set_tip(self.initial_tip)
        self.record_reads(rule, self.sources[0], self.initial_tip, (self.sources[1],))
        self.assertEqual(self.states(rule)[self.sources[0]], "current")
        self.write(self.sources[0], "pub fn changed() {}\n")
        self.set_tip(self.commit("Change judged file"))
        self.assertEqual(self.states(rule)[self.sources[0]], "stale")

    def test_rule_reads_becomes_stale_when_read_file_changes(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        self.set_tip(self.initial_tip)
        self.record_reads(rule, self.sources[0], self.initial_tip, (self.sources[1],))
        self.assertEqual(self.states(rule)[self.sources[0]], "current")
        self.write(self.sources[1], "pub fn changed() {}\n")
        self.set_tip(self.commit("Change read file"))
        self.assertEqual(self.states(rule)[self.sources[0]], "stale")

    def test_rule_reads_becomes_stale_when_read_file_is_deleted(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        self.set_tip(self.initial_tip)
        self.record_reads(rule, self.sources[0], self.initial_tip, (self.sources[1],))
        self.assertEqual(self.states(rule)[self.sources[0]], "current")
        (self.repo / self.sources[1]).unlink()
        self.set_tip(self.commit("Delete read file"))
        self.assertEqual(self.states(rule)[self.sources[0]], "stale")

    def test_rule_reads_awaiting_merge_uses_only_named_files(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        _ = self.cli("set-tip", "--tip", self.initial_tip, "--style-branch", "style/main")
        _ = self.git("checkout", "-q", "-b", "style/main")
        self.write(self.sources[0], "pub fn checked() {}\n")
        checked = self.commit("Change judged file on style branch")
        self.record_reads(rule, self.sources[0], checked, (self.sources[1],))
        self.write("crates/alpha/src/added.rs", "pub fn unrelated() {}\n")
        style_tip = self.commit("Advance style branch unrelated file")
        self.assertEqual(self.states(rule)[self.sources[0]], "awaiting merge")
        self.set_tip(style_tip)
        self.assertEqual(self.states(rule)[self.sources[0]], "current")
        self.write(self.sources[1], "pub fn changed() {}\n")
        _ = self.commit("Advance style branch read file")
        self.set_tip(self.initial_tip)
        self.assertEqual(self.states(rule)[self.sources[0]], "stale")

    def test_rule_reads_judged_at_base_uses_only_named_files(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        self.set_tip(self.initial_tip)
        self.record_reads(rule, self.sources[0], self.initial_tip, (self.sources[1],))
        self.write("crates/alpha/src/added.rs", "pub fn unrelated() {}\n")
        base = self.commit("Advance unit base unrelated file")
        self.write(self.sources[1], "pub fn changed() {}\n")
        changed = self.commit("Change read file at synced tip")
        self.set_tip(changed)
        cell = next(cell for cell in self.cells(rule) if cell.path == self.sources[0])
        self.assertEqual(cell.state, "stale")
        ledger = self.ledger()
        self.assertEqual(ledger.judged_at_base((cell,), base), (cell,))
        self.assertEqual(ledger.judged_at_base((cell,), changed), ())
        # A later refill reads the stored comparisons and compares no inputs again.
        with mock.patch.object(style_ledger.Ledger, "_compare_judgment_inputs") as compared:
            self.assertEqual(self.ledger().judged_at_base((cell,), base), (cell,))
            self.assertEqual(self.ledger().judged_at_base((cell,), changed), ())
        compared.assert_not_called()

    def test_rule_reads_checkpoint_keeps_named_files_for_later_comparisons(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: names\ninput_scope: crate\n")
        path = self.sources[0]
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        ledger.ticket_assign("1", "main")
        self.assertEqual(ledger.ticket_base("1"), self.initial_tip)
        self.record_reads(rule, path, self.initial_tip, (self.sources[1],), ticket="1")
        self.write(path, "pub fn ticket_changed() {}\n")
        checkpoint = self.commit("Ticket edit")
        ledger.ticket_checkpoint("1", checkpoint)
        _ = ledger.ticket_merge("1")
        self.write("crates/alpha/src/added.rs", "pub fn unrelated() {}\n")
        ledger.set_tip(self.commit("Unrelated change after checkpoint"), "main")
        self.assertEqual({cell.path: cell.state for cell in ledger.cells(rule=rule)}[path], "current")
        self.write(self.sources[1], "pub fn changed() {}\n")
        ledger.set_tip(self.commit("Read file change after checkpoint"), "main")
        self.assertEqual({cell.path: cell.state for cell in ledger.cells(rule=rule)}[path], "stale")

    def test_checkpoint_restamp_ids_do_not_depend_on_phase_indexes(self) -> None:
        later, earlier = self.rule("z-restamp"), self.rule("a-restamp")
        path = self.sources[0]
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [later, earlier])
        ledger.ticket_assign("1", "main")
        _ = ledger.ticket_base("1")
        for rule in (later, earlier):
            self.record(rule, path, self.initial_tip, ticket="1")
        self.write(path, "pub fn ticket_changed() {}\n")
        checkpoint = self.commit("Ticket edit")
        without_indexes = ledger.database.with_name("without-phase-indexes.sqlite")
        style_ledger.backup_ledger(ledger.database, without_indexes)
        with style_ledger.Ledger(self.repo, without_indexes) as base:
            with closing(sqlite3.connect(without_indexes)) as connection, connection:
                for index in ("judgments_ticket_cell", "proposal_completion", "withdrawal_open_findings",
                              "withdrawal_open_tickets", "withdrawal_recent_judgments"):
                    _ = connection.execute(f"DROP INDEX {index}")
            base.ticket_checkpoint("1", checkpoint)
        ledger.ticket_checkpoint("1", checkpoint)
        rows: list[list[tuple[int, str]]] = []
        for database in (without_indexes, ledger.database):
            with closing(sqlite3.connect(database)) as connection:
                rows.append(cast(list[tuple[int, str]], connection.execute(
                    'SELECT id,rule FROM judgments WHERE "commit"=? ORDER BY id', (checkpoint,),
                ).fetchall()))
        self.assertEqual([rule for _, rule in rows[0]], [later, earlier])
        self.assertEqual(rows[1], rows[0])

    def test_rule_reads_latest_declared_scope_supersedes_old_file_verdict(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        path = self.sources[0]
        self.set_tip(self.initial_tip)
        self.record(rule, path, self.initial_tip, input_scope=style_ledger.DeclaredInputScope.FILE)
        self.record_reads(rule, path, self.initial_tip, (self.sources[1],))
        self.write(self.sources[1], "pub fn changed() {}\n")
        self.set_tip(self.commit("Change named read after scope declaration"))
        self.assertEqual(self.states(rule)[path], "stale")
        self.record(rule, path, self.initial_tip, input_scope=style_ledger.DeclaredInputScope.FILE)
        self.assertEqual(self.states(rule)[path], "current")

    def test_rule_reads_requires_rule_scope_and_scoped_verdict(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        for scope, verdict, message in (
            ((), "clean", "--reads requires --input-scope rule"),
            (("--input-scope", "file"), "clean", "--reads requires --input-scope rule"),
            (("--input-scope", "rule"), "fixed", "fixed: --reads requires clean, exception or held"),
            (("--input-scope", "rule"), "waived", "waived: --reads requires clean, exception or held"),
        ):
            with self.subTest(scope=scope, verdict=verdict):
                result = self.cli(
                    "record", "--rule", rule, "--path", self.sources[0], "--commit", self.initial_tip,
                    "--rule-blob", self.blob(rule), "--verdict", verdict, "--ticket", "outside", "--worker", "test",
                    *scope, "--reads", self.sources[1], success=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stderr.strip(), f"style_ledger: {message}")
        with closing(sqlite3.connect(self.ledger().database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM judgments").fetchone(), (0,))

    def test_rule_reads_rejects_file_manifest_and_crate_cells(self) -> None:
        file_rule = self.rule("file")
        manifest_rule = self.rule("manifest", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        crate_rule = self.rule("crate", "tier: D\nfamily: modules\ninput_scope: file\n")
        for rule, path in ((file_rule, self.sources[0]), (manifest_rule, "crates/alpha"), (crate_rule, "crates/alpha")):
            with self.subTest(rule=rule, path=path):
                result = self.cli(
                    "record", "--rule", rule, "--path", path, "--commit", self.initial_tip,
                    "--rule-blob", self.blob(rule), "--verdict", "clean", "--ticket", "outside", "--worker", "test",
                    "--input-scope", "rule", "--reads", self.sources[1], success=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(
                    result.stderr.strip(),
                    f"style_ledger: {rule}: {path}: --reads requires a crate or module cell of an included Rust file",
                )

    def test_rule_reads_rejects_path_missing_at_recorded_commit(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        missing = "crates/alpha/src/not_committed.rs"
        self.write(missing, "pub fn uncommitted() {}\n")
        result = self.cli(
            "record", "--rule", rule, "--path", self.sources[0], "--commit", self.initial_tip,
            "--rule-blob", self.blob(rule), "--verdict", "clean", "--ticket", "outside", "--worker", "test",
            "--input-scope", "rule", "--reads", missing, success=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr.strip(), f"style_ledger: {missing}: no file at {self.initial_tip}")

    def test_rule_reads_normalizes_paths_and_ignores_order_duplicates_and_own_path(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        self.set_tip(self.initial_tip)
        self.record_reads(rule, self.sources[0], self.initial_tip, (self.sources[1], self.sources[2]), ticket="first")
        self.record_reads(rule, self.sources[0], self.initial_tip,
                          (self.sources[2], "./" + self.sources[1], self.sources[1], self.sources[0]),
                          ticket="second")
        with closing(sqlite3.connect(self.ledger().database)) as connection:
            rows = cast(list[tuple[str, str]], connection.execute(
                "SELECT declared_scope,input_fingerprint FROM judgments ORDER BY id").fetchall())
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], rows[1])
        self.assertEqual(rows[0][0], "rule")
        self.assertEqual(self.states(rule)[self.sources[0]], "current")

    def test_rule_reads_migration_eighteen_preserves_schema_seventeen_crate_judgments(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        database = self.root / "version-seventeen.sqlite"
        with closing(sqlite3.connect(database)) as connection:
            for number, migration in sorted(style_ledger.MIGRATIONS.items()):
                if number <= 17:
                    _ = connection.executescript(migration)
            _ = connection.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (17)")
            _ = connection.execute(
                'INSERT INTO judgments(rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,'
                + 'verdict_detail,ticket,worker,recorded_at,declared_scope) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (rule, self.blob(rule), "crate", self.git("rev-parse", f"{self.initial_tip}:crates/alpha"),
                 self.sources[0], self.initial_tip, "clean", "old detail", "old-ticket", "test", "2026-01-01", "rule"))
            connection.commit()
        with style_ledger.Ledger(self.repo, database) as ledger:
            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(connection.execute("SELECT version FROM schema_version").fetchone(), (max(style_ledger.MIGRATIONS),))
            ledger.set_tip(self.initial_tip)
            self.assertEqual({cell.path: cell.state for cell in ledger.cells(rule=rule)}[self.sources[0]], "current")
            self.write(self.sources[1], "pub fn changed() {}\n")
            ledger.set_tip(self.commit("Change old judgment crate inputs"))
            self.assertEqual({cell.path: cell.state for cell in ledger.cells(rule=rule)}[self.sources[0]], "stale")

    def test_file_scope_verdict_migration_ten_keeps_version_nine_rows_unmarked(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        database = self.root / "version-nine.sqlite3"
        with closing(sqlite3.connect(database)) as connection:
            for number, migration in sorted(style_ledger.MIGRATIONS.items()):
                if number <= 9:
                    _ = connection.executescript(migration)
            _ = connection.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (9)")
            for index, path in enumerate(self.sources[:2]):
                _ = connection.execute(
                    'INSERT INTO judgments(rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,'
                    + 'verdict_detail,ticket,worker,recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                    (rule, self.blob(rule), "crate", self.git("rev-parse", f"{self.initial_tip}:crates/alpha"),
                     path, self.initial_tip, "clean", "original detail", f"ticket-{index}", "test", "2026-01-01"))
            connection.commit()
        with style_ledger.Ledger(self.repo, database) as ledger:
            with closing(sqlite3.connect(database)) as connection:
                rows = cast(list[tuple[str, str, str]], connection.execute(
                    "SELECT path,declared_scope,verdict_detail FROM judgments ORDER BY id").fetchall())
                version = cast(tuple[int], connection.execute("SELECT version FROM schema_version").fetchone())
            self.assertEqual(version, (max(style_ledger.MIGRATIONS),))
            self.assertEqual(rows, [(path, "rule", "original detail") for path in self.sources[:2]])
            self.write(self.sources[1], "pub fn sibling_changed() {}\n")
            ledger.set_tip(self.commit("Change sibling after migration"))
            self.assertEqual({cell.path: cell.state for cell in ledger.cells(rule=rule)}[self.sources[0]], "stale")

    def test_file_scope_verdict_awaiting_merge_tracks_file_on_style_branch(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        _ = self.cli("set-tip", "--tip", self.initial_tip, "--style-branch", "style/main")
        _ = self.git("checkout", "-q", "-b", "style/main")
        self.write(self.sources[0], "pub fn checked() {}\n")
        checked = self.commit("Change judged file on style branch")
        self.ledger().record(rule, self.sources[0], checked, self.blob(rule), "clean",
                             input_scope=style_ledger.DeclaredInputScope.FILE)
        self.write(self.sources[1], "pub fn sibling_changed() {}\n")
        style_tip = self.commit("Advance style branch sibling")
        self.assertEqual(self.states(rule)[self.sources[0]], "awaiting merge")
        self.set_tip(style_tip)
        self.assertEqual(self.states(rule)[self.sources[0]], "current")
        self.write(self.sources[0], "pub fn changed_again() {}\n")
        _ = self.commit("Advance style branch judged file")
        self.set_tip(self.initial_tip)
        self.assertEqual(self.states(rule)[self.sources[0]], "stale")

    def test_file_scope_verdict_latest_declaration_supersedes_both_directions(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        ledger = self.ledger()
        ledger.record(rule, self.sources[0], self.initial_tip, self.blob(rule), "clean",
                      input_scope=style_ledger.DeclaredInputScope.FILE)
        ledger.record(rule, self.sources[0], self.initial_tip, self.blob(rule), "exception",
                      input_scope=style_ledger.DeclaredInputScope.RULE)
        self.write(self.sources[1], "pub fn sibling_changed() {}\n")
        tip = self.commit("Change sibling")
        self.set_tip(tip)
        self.assertEqual(self.states(rule)[self.sources[0]], "stale")
        ledger.record(rule, self.sources[0], self.initial_tip, self.blob(rule), "clean",
                      input_scope=style_ledger.DeclaredInputScope.FILE)
        self.assertEqual(self.states(rule)[self.sources[0]], "current")

    def test_file_scope_verdict_checkpoint_preserves_declaration(self) -> None:
        rule = self.rule("read", "tier: C\nfamily: names\ninput_scope: crate\n")
        path = self.sources[0]
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        ledger.ticket_assign("1", "main")
        self.assertEqual(ledger.ticket_base("1"), self.initial_tip)
        ledger.record(rule, path, self.initial_tip, self.blob(rule), "clean", ticket="1",
                      input_scope=style_ledger.DeclaredInputScope.FILE)
        self.write(path, "pub fn ticket_changed() {}\n")
        checkpoint = self.commit("Ticket edit")
        ledger.ticket_checkpoint("1", checkpoint)
        _ = ledger.ticket_merge("1")
        self.write(self.sources[1], "pub fn later_sibling_changed() {}\n")
        ledger.set_tip(self.commit("Change sibling after checkpoint"), "main")
        self.assertEqual(self.states(rule)[path], "current")
        with closing(sqlite3.connect(ledger.database)) as connection:
            rows = cast(list[tuple[str, str, str]], connection.execute(
                'SELECT "commit",declared_scope,input_fingerprint FROM judgments ORDER BY id').fetchall())
        self.assertEqual(rows, [
            (self.initial_tip, "file", self.git("rev-parse", f"{self.initial_tip}:{path}")),
            (checkpoint, "file", self.git("rev-parse", f"{checkpoint}:{path}")),
        ])

    def test_latest_held_judgments_selects_each_cells_latest_commit_and_excludes_later_non_held_verdicts(self) -> None:
        rule = self.rule("read")
        other_rule = self.rule("other-read")
        ledger = self.ledger()
        for held_rule, path in ((rule, self.sources[0]), (rule, self.sources[1]), (other_rule, self.sources[0])):
            _ = ledger.hold(held_rule, path, 1, "Required rename", "rename", "value", "amount", self.blob(held_rule), "outside")
        self.record(rule, self.sources[0], self.initial_tip, "held")
        self.record(rule, self.sources[1], self.initial_tip, "held")
        self.record(other_rule, self.sources[0], self.initial_tip, "held")
        self.write(self.sources[0], "pub fn changed() {}\n")
        tip = self.commit("Change the held file")
        self.record(rule, self.sources[0], tip, "held")
        ledger = self.ledger()
        self.assertEqual(ledger.latest_held_judgments(), {
            (rule, self.sources[0]): tip,
            (rule, self.sources[1]): self.initial_tip,
            (other_rule, self.sources[0]): self.initial_tip,
        })

        self.record(rule, self.sources[0], tip, "clean", ticket="later-clean")
        self.assertEqual(ledger.latest_held_judgments(), {
            (rule, self.sources[1]): self.initial_tip,
            (other_rule, self.sources[0]): self.initial_tip,
        })

    def test_structure_module_cell_ignores_other_directories_but_tracks_siblings_and_parent(self) -> None:
        rule = self.rule("structure", "tier: D\nfamily: modules\n")
        path, sibling, parent, base = self.structure_module()
        self.set_tip(base)
        self.record(rule, path, base)
        self.write("crates/alpha/src/unrelated/item.rs", "pub fn unrelated() {}\n")
        self.set_tip(self.commit("Change another module"))
        self.assertEqual(self.states(rule)[path], "current")
        for changed in (sibling, parent, path):
            with self.subTest(changed=changed):
                self.write(changed, "pub fn changed() {}\n")
                tip = self.commit("Change a module input")
                self.set_tip(tip)
                self.assertEqual(self.states(rule)[path], "stale")
                self.record(rule, path, tip)
                self.assertEqual(self.states(rule)[path], "current")
        with closing(sqlite3.connect(self.ledger().database)) as connection:
            scopes = cast(list[tuple[str]], connection.execute("SELECT DISTINCT input_scope FROM judgments").fetchall())
        self.assertEqual(scopes, [("module",)])

    def test_a_modules_cell_stays_current_after_a_comment_only_change_at_each_scope(self) -> None:
        from scripts.style.style_ledger import _only_comments_changed, _rust_code  # pyright: ignore[reportPrivateUsage]
        source = "mod first {\n//! Inner doc.\nfn value() { work(); }\n}\nmod second {}\n"
        changes = (
            ("equal code", source, True),
            ("comment", "// A note.\n" + source, True),
            ("moved inner doc", source.replace("//! Inner doc.\n", "").replace("mod second {}", "mod second {\n//! Inner doc.\n}"), False),
            ("code", source.replace("work()", "other()"), False),
        )
        for label, changed, expected in changes:
            with self.subTest(comparison=label):
                old_code, new_code = _rust_code(source.encode()), _rust_code(changed.encode())
                self.assertIsInstance(old_code, style_ledger.RustCode)
                assert isinstance(old_code, style_ledger.RustCode)
                self.assertEqual(len(old_code.digest), 32)
                code = {"old": old_code, "new": new_code}
                before = {"file.rs": style_ledger.TreeEntry("100644", "blob", "old")}
                after = {"file.rs": style_ledger.TreeEntry("100644", "blob", "new")}
                self.assertEqual(_only_comments_changed(before, after, code.__getitem__), expected)
        reads = mock.Mock(wraps=style_footprint.tokenized_text.__wrapped__)
        with mock.patch.object(style_footprint, "tokenized_text", lru_cache(maxsize=128)(reads)):
            _ = _rust_code(source.encode())
        # One token read gives both the code fingerprint and the comment gaps.
        self.assertEqual(reads.call_count, 1)
        file_rule, module_rule, crate_rule, _, path = self.comment_scope_rules()
        for relative in (self.sources[0], self.sources[1], path, "crates/alpha/src/theme/mod.rs", "crates/alpha/src/theme.rs"):
            self.comment_only_change(relative)
        self.set_tip(self.commit("Change comments only"))
        with self.ledger() as ledger, self.tip_builds() as builds:
            for _ in range(2):
                for rule, judged in ((file_rule, self.sources[0]), (module_rule, path), (crate_rule, self.sources[0])):
                    with self.subTest(rule=rule):
                        states = {cell.path: cell.state for cell in ledger.cells(rule=rule)}
                        self.assertEqual(states[judged], "current")
            _ = ledger.declaration_reading((), lambda _: False)
        commits = [cast(tuple[Path, str], call.args)[1] for call in builds.call_args_list]
        self.assertGreaterEqual(len(commits), 2)
        self.assertEqual(len(commits), len(set(commits)))

    def test_a_names_cell_goes_stale_after_a_comment_only_change(self) -> None:
        _, _, _, names_rule, _ = self.comment_scope_rules()
        self.comment_only_change(self.sources[0])
        self.set_tip(self.commit("Change comments only"))
        self.assertEqual(self.states(names_rule)[self.sources[0]], "stale")

    def test_a_modules_cell_goes_stale_after_a_code_inner_doc_file_set_or_manifest_change(self) -> None:
        file_rule, module_rule, crate_rule, _, path = self.comment_scope_rules()
        sibling = "crates/alpha/src/theme/mod.rs"
        library = (self.repo / self.sources[0]).read_text()
        changes: tuple[tuple[str, str, str, str, str | None], ...] = (
            ("code", module_rule, path, sibling, "pub fn changed() {}\n"),
            ("inner line doc", module_rule, path, sibling, "//! Theme values.\npub fn changed() {}\n"),
            ("inner block doc", file_rule, self.sources[0], self.sources[0], "/*! The alpha crate. */\n" + library),
            ("added file", module_rule, path, "crates/alpha/src/theme/added.rs", "pub fn added() {}\n"),
            ("manifest", crate_rule, self.sources[0], "crates/alpha/Cargo.toml",
             (self.repo / "crates/alpha/Cargo.toml").read_text() + "# A note.\n"),
            ("removed file", crate_rule, self.sources[0], self.sources[1], None),
            ("removed module file", module_rule, path, "crates/alpha/src/theme.rs", None),
        )
        tip = self.git("rev-parse", "HEAD")
        for label, rule, judged, relative, content in changes:
            with self.subTest(change=label):
                self.record(rule, judged, tip)
                if content is None:
                    (self.repo / relative).unlink()
                else:
                    self.write(relative, content)
                tip = self.commit(f"Change {label}")
                self.set_tip(tip)
                self.assertEqual(self.states(rule)[judged], "stale")

    def test_a_modules_cell_goes_stale_when_an_inner_doc_moves_to_another_module_block(self) -> None:
        file_rule, _, _, _, _ = self.comment_scope_rules()
        blocks = "mod alpha {{\n{}    pub fn a() {{}}\n}}\nmod beta {{\n{}    pub fn b() {{}}\n}}\n"
        doc = "    //! Alpha facade.\n"
        self.write(self.sources[0], blocks.format(doc, ""))
        tip = self.commit("Document the alpha block")
        self.set_tip(tip)
        self.record(file_rule, self.sources[0], tip)
        self.write(self.sources[0], blocks.format("", doc))
        self.set_tip(self.commit("Move the inner doc to the beta block"))
        self.assertEqual(self.states(file_rule)[self.sources[0]], "stale")

    def test_a_modules_cell_goes_stale_after_a_mode_or_submodule_change_beside_a_comment_edit(self) -> None:
        _, _, crate_rule, _, _ = self.comment_scope_rules()
        submodule = self.repo / "crates/alpha/vendored"
        submodule.mkdir()

        def submodule_commit(message: str) -> None:
            _ = subprocess.run(["git", "-C", str(submodule), "-c", "user.name=Ledger tests", "-c",
                                "user.email=ledger-tests@example.invalid", "commit", "-q", "--allow-empty", "-m", message],
                               check=True, capture_output=True)

        _ = subprocess.run(["git", "-C", str(submodule), "init", "-q"], check=True, capture_output=True)
        submodule_commit("First")
        tip = self.commit("Add a submodule")
        self.assertIn("160000 commit", self.git("ls-tree", tip, "crates/alpha/vendored"))
        changes: tuple[tuple[str, Callable[[], None]], ...] = (
            ("submodule pointer", lambda: submodule_commit("Second")),
            ("manifest mode", lambda: (self.repo / "crates/alpha/Cargo.toml").chmod(0o755)),
            ("Rust file mode", lambda: (self.repo / self.sources[1]).chmod(0o755)),
        )
        for label, change in changes:
            with self.subTest(change=label):
                self.set_tip(tip)
                self.record(crate_rule, self.sources[0], tip)
                change()
                self.comment_only_change(self.sources[0])
                tip = self.commit(f"Change {label} and a comment")
                self.set_tip(tip)
                self.assertEqual(self.states(crate_rule)[self.sources[0]], "stale")

    def test_a_modules_judgment_with_reads_stays_current_after_a_comment_only_change_in_a_read(self) -> None:
        rule = self.rule("structure", "tier: D\nfamily: modules\n")
        path, _, _, base = self.structure_module()
        self.set_tip(base)
        self.record_reads(rule, path, base, (self.sources[1],))
        self.comment_only_change(self.sources[1])
        self.set_tip(self.commit("Change comments in a read file"))
        self.assertEqual(self.states(rule)[path], "current")

    def test_legacy_structure_crate_key_carries_over_without_rewriting_the_row(self) -> None:
        rule = self.rule("structure", "tier: D\nfamily: modules\n")
        path, sibling, _, base = self.structure_module()
        self.set_tip(base)
        self.insert_legacy_structure_judgment(rule, path, base)
        self.write("crates/alpha/src/unrelated/item.rs", "pub fn unrelated() {}\n")
        self.set_tip(self.commit("Change outside the judged module"))
        self.assertEqual(self.states(rule)[path], "current")
        with closing(sqlite3.connect(self.ledger().database)) as connection:
            stored = cast(list[tuple[str, str, str]], connection.execute(
                'SELECT input_scope,input_fingerprint,"commit" FROM judgments').fetchall())
        self.assertEqual(stored, [("crate", self.git("rev-parse", f"{base}:crates/alpha"), base)])
        self.write(sibling, "pub fn sibling_changed() {}\n")
        self.set_tip(self.commit("Change a sibling after legacy judgment"))
        self.assertEqual(self.states(rule)[path], "stale")

    def test_legacy_structure_module_key_carries_over_on_the_style_branch(self) -> None:
        rule = self.rule("structure", "tier: D\nfamily: modules\n")
        path, sibling, _, base = self.structure_module()
        _ = self.cli("set-tip", "--tip", base, "--style-branch", "style/main")
        _ = self.git("checkout", "-q", "-b", "style/main")
        self.write(path, "pub fn fixed() {}\n")
        checked = self.commit("Fix module on style branch")
        self.insert_legacy_structure_judgment(rule, path, checked, "fixed")
        self.write("crates/alpha/src/unrelated/item.rs", "pub fn unrelated() {}\n")
        _ = self.commit("Change another module on style branch")
        self.assertEqual(self.states(rule)[path], "awaiting merge")
        self.write(sibling, "pub fn changed() {}\n")
        _ = self.commit("Change judged module on style branch")
        self.assertEqual(self.states(rule)[path], "stale")
        self.record(rule, path, self.git("rev-parse", "HEAD"), "fixed")
        self.write("crates/alpha/src/unrelated/item.rs", "pub fn unrelated_again() {}\n")
        _ = self.commit("Change another module after new judgment")
        self.assertEqual(self.states(rule)[path], "awaiting merge")

    def test_legacy_structure_held_judgment_carries_over_for_decline(self) -> None:
        rule = self.rule("structure", "tier: D\nfamily: modules\n")
        path, _, _, base = self.structure_module()
        self.set_tip(base)
        ledger = self.ledger()
        finding = ledger.hold(rule, path, 1, "Split module", "restructure", "before", "after", self.blob(rule), "outside")
        self.insert_legacy_structure_judgment(rule, path, base, "held")
        self.write("crates/alpha/src/unrelated/item.rs", "pub fn unrelated() {}\n")
        self.set_tip(self.commit("Change outside held module"))
        self.assertIsInstance(ledger.decline_findings((finding.finding_id,), "declined", style_ledger.WaiveByPerson("user"))[finding.finding_id], style_ledger.CellWaived)
        self.assertEqual(self.states(rule)[path], "current")

    def test_structure_row_with_an_unresolvable_commit_counts_as_changed(self) -> None:
        rule = self.rule("structure", "tier: D\nfamily: modules\n")
        path, _, _, base = self.structure_module()
        self.set_tip(base)
        ledger = self.ledger()
        finding = ledger.hold(rule, path, 1, "Split module", "restructure", "before", "after", self.blob(rule), "outside")
        self.insert_legacy_structure_judgment(rule, path, base, "held")
        with closing(sqlite3.connect(ledger.database)) as connection:
            _ = connection.execute('UPDATE judgments SET "commit"=?', ("0" * 40,))
            connection.commit()
        self.assertEqual(self.states(rule)[path], "stale")
        self.assertIsInstance(ledger.decline_findings((finding.finding_id,), "declined", style_ledger.WaiveByPerson("user"))[finding.finding_id], style_ledger.InputChangedSinceJudged)

    def test_structure_crate_and_manifest_cells_retain_their_original_keys(self) -> None:
        crate_rule = self.rule("structure", "tier: D\nfamily: modules\n")
        manifest_rule = self.rule("manifests", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        finding = ledger.hold(crate_rule, "crates/alpha", 1, "Split crate", "restructure",
                              "before", "after", self.blob(crate_rule), "outside")
        self.record(crate_rule, "crates/alpha", self.initial_tip, "held")
        self.record(manifest_rule, "crates/alpha", self.initial_tip)
        self.write(self.sources[1], "pub fn changed() {}\n")
        self.set_tip(self.commit("Change crate source"))
        with closing(sqlite3.connect(ledger.database)) as connection:
            stored = cast(list[tuple[str, str, str]], connection.execute(
                "SELECT rule,input_scope,input_fingerprint FROM judgments ORDER BY id").fetchall())
        self.assertEqual(stored[0], (crate_rule, "crate", self.git("rev-parse", f"{self.initial_tip}:crates/alpha")))
        self.assertEqual(stored[1][1], "manifest")
        self.assertEqual(self.states(manifest_rule)["crates/alpha"], "current")
        self.assertIsInstance(ledger.decline_findings((finding.finding_id,), "declined", style_ledger.WaiveByPerson("user"))[finding.finding_id], style_ledger.InputChangedSinceJudged)
        self.write("crates/alpha/Cargo.toml", (self.repo / "crates/alpha/Cargo.toml").read_text() + "\n[features]\nextra = []\n")
        self.set_tip(self.commit("Change workspace manifest"))
        self.assertEqual(self.states(manifest_rule)["crates/alpha"], "stale")

    def test_celled_structure_record_refuses_rule_path_pairs_outside_ticket_ownership(self) -> None:
        rule = self.rule("structure", "tier: D\nfamily: modules\n")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        _ = self.cli("ticket", "add", "--id", "3001", "--unit", "modules", "--kind", "structure",
                     "--family", "modules", "--crate", "crates/alpha", "--files", json.dumps(list(self.sources[:2])),
                     "--rules", json.dumps([rule]), "--cells", json.dumps([[rule, self.sources[0]]]))
        ledger.ticket_assign("3001", "main")
        with self.assertRaisesRegex(style_ledger.LedgerError, f"{rule} {self.sources[1]} is outside ticket cells"):
            ledger.record(rule, self.sources[1], self.initial_tip, "", "clean", ticket="3001")
        ledger.record(rule, self.sources[0], self.initial_tip, "", "clean", ticket="3001",
                      input_scope=style_ledger.DeclaredInputScope.RULE)
        self.assertEqual(ledger.unjudged_ticket_cells("3001", "HEAD", self.in_worktree), ())
        with self.assertRaisesRegex(style_ledger.LedgerError, "different fields"):
            ledger.ticket_add("3001", ticket_owner_id("modules"), "structure", "modules", "crates/alpha",
                              list(self.sources[:2]), [rule], cells=((rule, self.sources[1]),))

    def test_migration_nine_preserves_legacy_crate_ticket_and_does_not_cover_new_file_cells(self) -> None:
        rule = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("3001", ticket_owner_id("modules"), "structure", "modules", "crates/alpha", list(self.sources[:2]), [rule])
        ledger.ticket_assign("3001", "main")
        database = ledger.database
        ledger.close()
        with closing(sqlite3.connect(database)) as connection:
            _ = connection.execute("ALTER TABLE tickets DROP COLUMN cells")
            _ = connection.execute("ALTER TABLE judgments DROP COLUMN declared_scope")
            _ = connection.execute("ALTER TABLE judgments DROP COLUMN read_files")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN waive_provenance")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN waived_by")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN build_ticket")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN moved_from")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN withdrawn_by")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN person_read_by")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN duplicate_of")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN unwaived_by")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN followed_from")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN followed_from_line")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN followed_at")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN declaration_gone_at")
            _ = connection.execute("ALTER TABLE tickets DROP COLUMN finding_ids")
            _ = connection.execute("DROP TABLE rule_candidates")
            _ = connection.execute("DROP TABLE ticket_widened_paths")
            _ = connection.execute("ALTER TABLE tickets DROP COLUMN reservation_session_dir")
            _ = connection.execute("ALTER TABLE tickets DROP COLUMN reservation_phase")
            _ = connection.execute("ALTER TABLE processed_tips DROP COLUMN reason")
            _ = connection.execute("DROP TABLE refill_results")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN built_at")
            remove_generation_schema(connection)
            _ = connection.execute("UPDATE schema_version SET version=8")
            connection.commit()
        migrated = self.ledger()
        self.assertEqual(migrated.ticket_open(ticket_owner_id("modules"))[0]["cells"], [])
        self.assertEqual(migrated.unjudged_ticket_cells("3001", "HEAD", self.in_worktree), (style_ledger.UnjudgedTicketCell(rule, "crates/alpha"),))
        migrated.record(rule, "crates/alpha", self.initial_tip, "", "clean", ticket="3001")
        migrated.ticket_checkpoint("3001", self.initial_tip)
        self.assertEqual(migrated.ticket_open(ticket_owner_id("modules"))[0]["state"], "checkpointed")
        self.assertEqual(self.states(rule), dict.fromkeys(self.sources, "open"))

    def test_structure_file_cells_track_module_inputs_and_decline_only_the_matching_file(self) -> None:
        rule = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: crate\n")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        holds = [ledger.hold(rule, path, 1, "Split module", "restructure", "before", "after", self.blob(rule), "outside")
                 for path in self.sources[:2]]
        for path in self.sources[:2]:
            self.record(rule, path, self.initial_tip, "held")
        self.assertIsInstance(ledger.decline_findings((holds[0].finding_id,), "declined", style_ledger.WaiveByPerson("user"))[holds[0].finding_id], style_ledger.CellWaived)
        progress = next(row for row in ledger.rule_counts(style_ledger.WholeRepository()) if row.rule_id == rule)
        self.assertEqual((progress.current, progress.held), (2, 1))
        self.write(self.sources[0], "pub fn changed() {}\n")
        self.set_tip(self.commit("Change a crate input"))
        self.assertEqual(self.states(rule), {**dict.fromkeys(self.sources[:2], "stale"), **dict.fromkeys(self.sources[2:], "open")})

    def test_structure_file_scope_keys_rust_modules_and_preserves_non_rust_site_fingerprints(self) -> None:
        rule = self.rule("structure-sites", "tier: D\nfamily: modules\ninput_scope: file\ncandidates:\n"
                         + "  kind: regex\n  pattern: PLACEHOLDER\n  globs: [README.md]\n  surface: partial\n"
                         + "  uncovered: Read module ownership.\n")
        self.write("README.md", "PLACEHOLDER module documentation\n")
        tip = self.commit("Add a non-Rust structure site")
        self.set_tip(tip)
        ledger = self.ledger()
        self.assertEqual({(cell.path, cell.crate) for cell in ledger.cells(rule)},
                         {(path, "crates/alpha" if "/alpha/" in path else "crates/beta") for path in self.sources}
                         | {("README.md", ".")})
        self.record(rule, "README.md", tip)
        self.record(rule, self.sources[0], tip)
        self.write(self.sources[1], "pub fn changed() {}\n")
        self.set_tip(self.commit("Change another file"))
        self.assertEqual(self.states(rule), {**dict.fromkeys(self.sources, "open"),
                                           self.sources[0]: "stale", "README.md": "current"})

    def test_initial_universe_has_file_cells_but_no_vendor_or_process_cells(self) -> None:
        file_rule = self.rule("read")
        structure = self.rule("structure", "tier: D\nfamily: modules\n")
        listed = self.rule("listed", "tier: B\nfamily: names\npre_filter: word\n")
        process = self.rule("process", "tier: E\n")
        self.set_tip(self.initial_tip)

        self.assertEqual(self.states(file_rule), dict.fromkeys(self.sources, "open"))
        self.assertEqual(self.states(structure), dict.fromkeys(self.sources, "open"))
        self.assertEqual(self.cells(listed), [])
        self.assertEqual(self.cells(process), [])
        ledger = self.ledger()
        progress = {rule.rule_id: rule for rule in ledger.rule_counts(style_ledger.WholeRepository())}
        self.assertTrue(progress[listed].complete)
        self.assertEqual(progress[listed].total, 0)
        self.assertEqual(progress[file_rule].total, 4)
        self.assertFalse(progress[file_rule].complete)
        self.assertEqual({cell.path for cell in ledger.cells(crate="crates/alpha")}, {
            "crates/alpha/src/lib.rs", "crates/alpha/src/other.rs",
        })
        status = self.cli("status").stdout
        self.assertIn(file_rule, status)
        self.assertIn(listed, status)
        self.assertNotIn("unclassified:", status)

    def test_rule_counts_fold_components_and_filter_every_state_and_current_held_verdicts(self) -> None:
        read = self.rule("read")
        partial = self.rule(
            "partial", "tier: B\nfamily: types\ninput_scope: file\ncandidates:\n"
            + "  kind: regex\n  pattern: value\n  surface: partial\n  uncovered: other sites\n",
        )
        process = self.rule("process", "tier: E\n")
        _ = self.rule("legacy", "mechanism: llm\n")
        self.set_tip(self.initial_tip)
        _ = self.hold_finding(read, 1)
        self.record(read, self.sources[0], self.initial_tip, "held")
        self.record(read, self.sources[1], self.initial_tip)
        for path in self.sources:
            self.record(partial, path, self.initial_tip)
        _ = self.hold_finding(partial + "#uncovered", 1)
        self.record(partial + "#uncovered", self.sources[0], self.initial_tip, "held")
        self.write(self.sources[1], "pub fn value() -> u32 { 2 }\n")
        main_tip = self.commit("Make judged inputs stale")
        _ = self.cli("set-tip", "--tip", main_tip, "--style-branch", "style/main")
        _ = self.git("checkout", "-qb", "style/main")
        self.write(self.sources[2], "pub fn corrected() {}\n")
        pending_tip = self.commit("Judge a pending style correction")
        _ = self.ledger().hold(read, self.sources[2], 1, "Required rename", "rename", "corrected", "value", self.blob(read), "outside")
        self.record(read, self.sources[2], pending_tip, "held")
        ledger = self.ledger()

        with mock.patch.object(ledger, "_coverage", wraps=cast(object, getattr(ledger, "_coverage"))) as coverage:
            repository_counts = ledger.rule_counts(style_ledger.WholeRepository())
            coverage.assert_called_once_with(None, None)
        by_rule = {row.rule_id: row for row in repository_counts}
        self.assertEqual(by_rule, {
            read: style_ledger.RuleCounts(read, "C", 1, 1, 1, 1, 1, "file"),
            partial: style_ledger.RuleCounts(partial, "B", 4, 1, 3, 0, 1, "file"),
            process: style_ledger.RuleCounts(process, "E", 0, 0, 0, 0, 0, "crate"),
        })
        self.assertEqual({row.rule_id: (row.total, row.complete) for row in repository_counts}, {
            read: (4, False), partial: (8, False), process: (0, True),
        })
        text_rows = [line.split("\t") for line in self.cli("status").stdout.splitlines()
                     if line.startswith("global:")]
        self.assertEqual({fields[0]: tuple(int(value) for value in fields[1:6]) for fields in text_rows}, {
            row.rule_id: (row.current, row.stale, row.open, row.awaiting_merge, row.held)
            for row in repository_counts
        })
        for crate, expected in (
            ("crates/alpha", {
                read: style_ledger.RuleCounts(read, "C", 1, 1, 0, 0, 1, "file"),
                partial: style_ledger.RuleCounts(partial, "B", 2, 1, 1, 0, 1, "file"),
                process: by_rule[process],
            }),
            ("crates/beta", {
                read: style_ledger.RuleCounts(read, "C", 0, 0, 1, 1, 0, "file"),
                partial: style_ledger.RuleCounts(partial, "B", 2, 0, 2, 0, 0, "file"),
                process: by_rule[process],
            }),
        ):
            with self.subTest(crate=crate):
                with mock.patch.object(ledger, "_coverage", wraps=cast(object, getattr(ledger, "_coverage"))) as coverage:
                    scoped = ledger.rule_counts(style_ledger.CrateCoverage(crate))
                    coverage.assert_called_once_with(None, crate)
                self.assertEqual({row.rule_id: row for row in scoped}, expected)

        finding = self.hold_finding(read, 1)
        ledger.file_held(finding, self.root / "proposal.md")
        ledger.handoff_add(pending_tip)
        with mock.patch.object(ledger, "_coverage", side_effect=AssertionError("summary_of rescanned cells")):
            summary = ledger.summary_of(repository_counts)
        self.assertEqual(summary, ledger.summary())
        self.assertEqual((summary.rules_done, summary.rules_total, summary.stale, summary.proposals), (0, 2, 2, 1))
        self.assertAlmostEqual(summary.cells_current_pct, 100 * 5 / 12)
        self.assertEqual(summary.unclassified_rules, 1)
        self.assertIsInstance(summary.waiting, style_ledger.PendingHandoffs)

    def test_status_crate_counts_answer_for_each_crate(self) -> None:
        read = self.rule("read")
        self.set_tip(self.initial_tip)
        for path in self.sources[:2]:
            self.record(read, path, self.initial_tip)

        output = self.cli("status", "--crate", "crates/alpha").stdout

        self.assertEqual(output,
                         "rule\tcurrent\tstale\topen\tawaiting merge\theld\tdone\n"
                         + "global:rust/read.md\t2\t0\t0\t0\t0\ttrue\n")
        beta = self.cli("status", "--crate", "crates/beta").stdout
        self.assertIn(read + "\t0\t0\t2\t0\t0\tfalse\n", beta)
        whole = self.cli("status", "--rule", read).stdout
        self.assertIn(read + "\t2\t0\t2\t0\t0\tfalse\n", whole)

    def test_status_cli_converts_omitted_empty_and_named_crates_to_coverage_scopes(self) -> None:
        read = self.rule("read")
        _ = self.git("mv", "crates/alpha", "alpha")
        self.write("Cargo.toml", '[workspace]\nmembers = ["alpha", "crates/beta"]\nresolver = "2"\n')
        tip = self.commit("Move alpha crate to the workspace root")
        self.set_tip(tip)
        self.record(read, "alpha/src/lib.rs", tip)
        header = "rule\tcurrent\tstale\topen\tawaiting merge\theld\tdone\n"
        whole = header + "global:rust/read.md\t1\t0\t3\t0\t0\tfalse\n"
        selected = header + "global:rust/read.md\t1\t0\t1\t0\t0\tfalse\n"
        for arguments, scope, expected in (
            ([], style_ledger.WholeRepository(), whole),
            (["--crate", ""], style_ledger.WholeRepository(), whole),
            (["--crate", "alpha"], style_ledger.CrateCoverage("alpha"), selected),
        ):
            with self.subTest(arguments=arguments):
                output = io.StringIO()
                with (
                    mock.patch.object(sys, "argv", ["style_ledger.py", "status", "--repo", str(self.repo), *arguments]),
                    mock.patch.object(style_ledger.Ledger, "status", autospec=True,
                                      side_effect=style_ledger.Ledger.status) as status,
                    redirect_stdout(output),
                ):
                    style_ledger.main()
                status.assert_called_once_with(mock.ANY, None, scope, False)
                self.assertEqual(output.getvalue(), expected)

    def test_status_uncovered_selector_prints_only_component_counts_and_parent_done(self) -> None:
        partial = self.rule(
            "partial", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
            + "  kind: regex\n  pattern: value\n  surface: partial\n  uncovered: other sites\n",
        )
        self.set_tip(self.initial_tip)
        _ = self.hold_finding(partial + "#uncovered", 1)
        for path in self.sources:
            self.record(partial + "#uncovered", path, self.initial_tip,
                        "held" if path == self.sources[0] else "clean")

        output = self.cli("status", "--rule", partial + "#uncovered").stdout

        self.assertEqual(output,
                         "rule\tcurrent\tstale\topen\tawaiting merge\theld\tdone\n"
                         + "global:rust/partial.md\t4\t0\t0\t0\t1\tfalse\n")
        self.assertEqual(self.cli("status", "--rule", partial).stdout,
                         "rule\tcurrent\tstale\topen\tawaiting merge\theld\tdone\n"
                         + "global:rust/partial.md\t4\t0\t4\t0\t1\tfalse\n")

    def test_zero_site_partial_rule_requires_uncovered_cells_and_counts_only_its_parent(self) -> None:
        rule_id = self.rule(
            "partial", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
            + "  kind: regex\n  pattern: absent_marker\n  surface: partial\n  uncovered: other sites\n",
        )
        uncovered = rule_id + "#uncovered"
        self.set_tip(self.initial_tip)
        ledger = self.ledger()

        self.assertEqual(ledger.listed_sites(rule_id), ())
        self.assertEqual(self.states(uncovered), dict.fromkeys(self.sources, "open"))
        self.assertEqual({cell.rule for cell in ledger.cells()}, {uncovered})
        self.assertEqual({cell.tier for cell in ledger.cells()}, {"C"})
        self.assertEqual({cell.family for cell in ledger.cells()}, {"names"})
        progress, = ledger.rule_counts(style_ledger.WholeRepository())
        self.assertEqual((progress.rule_id, progress.current, progress.total, progress.complete),
                         (rule_id, 0, 4, False))

        for path in self.sources:
            self.record(uncovered, path, self.initial_tip)

        progress, = ledger.rule_counts(style_ledger.WholeRepository())
        self.assertEqual((progress.rule_id, progress.current, progress.total, progress.complete),
                         (rule_id, 4, 4, True))
        row = next(line.split("\t") for line in self.cli("status").stdout.splitlines()
                   if line.startswith(rule_id + "\t"))
        self.assertEqual((row[1], row[-1]), ("4", "true"))
        self.assertNotIn(uncovered + "\t", self.cli("status").stdout)

    def test_partial_listed_rule_is_done_only_after_both_components_are_current(self) -> None:
        rule_id = self.rule(
            "partial", "tier: B\nfamily: types\ninput_scope: file\ncandidates:\n"
            + "  kind: regex\n  pattern: value\n  surface: partial\n  uncovered: other sites\n",
        )
        uncovered = rule_id + "#uncovered"
        self.set_tip(self.initial_tip)
        for path in self.sources:
            self.record(uncovered, path, self.initial_tip)
        ledger = self.ledger()
        progress, = ledger.rule_counts(style_ledger.WholeRepository())
        self.assertEqual((progress.current, progress.total, progress.complete), (4, 8, False))

        for path in self.sources:
            self.record(rule_id, path, self.initial_tip)

        progress, = ledger.rule_counts(style_ledger.WholeRepository())
        self.assertEqual((progress.rule_id, progress.current, progress.total, progress.complete),
                         (rule_id, 8, 8, True))
        rule_path = self.rule_dir / "partial.md"
        _ = rule_path.write_text(rule_path.read_text() + "Another requirement\n")
        self.assertEqual({cell.state for cell in ledger.cells()}, {"stale"})

    def test_partial_structure_rule_keeps_file_cells_without_uncovered_pseudo_rule(self) -> None:
        rule_id = self.rule(
            "structure", "tier: D\nfamily: modules\ncandidates:\n  kind: regex\n"
            + "  pattern: value\n  surface: partial\n  uncovered: crate structure\n",
        )
        self.set_tip(self.initial_tip)
        ledger = self.ledger()

        self.assertEqual({site.path for site in ledger.listed_sites(rule_id)}, set(self.sources))
        self.assertEqual({(cell.rule, cell.path, cell.tier) for cell in ledger.cells()}, {
            (rule_id, path, "D") for path in self.sources
        })
        for path in self.sources:
            self.record(rule_id, path, self.initial_tip)
        progress, = ledger.rule_counts(style_ledger.WholeRepository())
        self.assertEqual((progress.rule_id, progress.current, progress.total, progress.complete),
                         (rule_id, 4, 4, True))

    def test_pre_filter_lists_matching_rust_lines_and_accepts_a_file_judgment(self) -> None:
        rule_id = self.rule("words", "tier: B\nfamily: names\ninput_scope: file\npre_filter: '\\bbanned\\b'\n")
        self.write(self.sources[0], "// banned name\npub fn banned() {}\n// unbanned\n")
        tip = self.commit("Add forbidden word hits")
        self.set_tip(tip)
        ledger = self.ledger()

        self.assertEqual([(site.rule, site.path, site.crate, site.line, site.text)
                          for site in ledger.listed_sites(rule_id)], [
            (rule_id, self.sources[0], "crates/alpha", 1, "// banned name"),
            (rule_id, self.sources[0], "crates/alpha", 2, "pub fn banned() {}"),
        ])
        self.assertEqual(self.states(rule_id), {self.sources[0]: "open"})
        self.record(rule_id, self.sources[0], tip)
        self.assertEqual(self.states(rule_id), {self.sources[0]: "current"})
        progress, = ledger.rule_counts(style_ledger.WholeRepository())
        self.assertTrue(progress.complete)

    def test_shell_sites_are_rule_specific_file_cells_even_for_crate_scoped_rules(self) -> None:
        rule_id = self.rule(
            "nextest", "tier: B\nfamily: values\ninput_scope: crate\ncandidates:\n"
            + "  kind: regex\n  pattern: cargo test\n  globs: ['*.sh']\n  surface: whole\n",
        )
        read_rule = self.rule("read")
        script = "crates/alpha/check.sh"
        self.write(script, "#!/bin/sh\ncargo test\ncargo test --workspace\n")
        tip = self.commit("Add test script")
        self.set_tip(tip)
        ledger = self.ledger()

        self.assertEqual([(site.path, site.crate, site.line) for site in ledger.listed_sites(rule_id)], [
            (script, "crates/alpha", 2), (script, "crates/alpha", 3),
        ])
        self.assertEqual(self.states(rule_id), {script: "open"})
        self.assertEqual(set(self.states(read_rule)), set(self.sources))
        self.record(rule_id, script, tip)
        self.assertEqual(self.states(rule_id), {script: "current"})

        self.write(self.sources[0], "pub fn unrelated_change() {}\n")
        self.set_tip(self.commit("Change source in script crate"))
        self.assertEqual(self.states(rule_id), {script: "current"})
        self.write(script, "#!/bin/sh\ncargo test --all-features\n")
        self.set_tip(self.commit("Change listed script"))
        self.assertEqual(self.states(rule_id), {script: "stale"})

    def test_site_export_uses_synced_objects_and_excludes_untracked_vendor_and_ignored_paths(self) -> None:
        rule_id = self.rule(
            "scripts", "tier: B\nfamily: values\ncandidates:\n  kind: regex\n"
            + "  pattern: cargo test\n  globs: ['*.sh']\n  surface: whole\n",
        )
        self.write("check.sh", "cargo test\n")
        self.write("vendor/check.sh", "cargo test\n")
        self.write("crates/alpha/vendor/check.sh", "cargo test\n")
        self.write("ignored/check.sh", "cargo test\n")
        self.write("rustfmt.toml", 'ignore = ["ignored"]\n')
        tip = self.commit("Add tracked scripts and exclusions")
        self.write("check.sh", "cargo nextest run\n")
        self.write("untracked.sh", "cargo test\n")
        self.set_tip(tip)

        self.assertEqual([(site.path, site.line, site.text) for site in self.ledger().listed_sites(rule_id)],
                         [("check.sh", 1, "cargo test")])
        self.assertEqual(self.states(rule_id), {"check.sh": "open"})

    def test_listed_sites_ignore_archive_attributes_and_preserve_committed_text(self) -> None:
        listed = self.rule(
            "attributes", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
            + "  kind: regex\n  pattern: attribute_marker\n  surface: whole\n",
        )
        words = self.rule("words", "tier: B\nfamily: names\npre_filter: attribute_marker\n")
        ignored, substituted = self.sources[:2]
        ignored_text = "// attribute_marker in an export-ignored file"
        substituted_text = "// attribute_marker $Format:%H$"
        self.write(ignored, ignored_text + "\n")
        self.write(substituted, substituted_text + "\n")
        self.write(".gitattributes", f"{ignored} export-ignore\n{substituted} export-subst\n")
        self.set_tip(self.commit("Add archive attributes to tracked sources"))

        status = cast(LedgerStatus, json.loads(self.cli("status", "--json").stdout))

        self.assertEqual({(cell["rule"], cell["path"], cell["state"]) for cell in status["cells"]}, {
            (rule_id, path, "open") for rule_id in (listed, words) for path in (ignored, substituted)
        })
        ledger = self.ledger()
        for rule_id in (listed, words):
            with self.subTest(rule=rule_id):
                self.assertEqual([(site.path, site.line, site.text) for site in ledger.listed_sites(rule_id)], [
                    (ignored, 1, ignored_text), (substituted, 1, substituted_text),
                ])

    def test_member_listed_and_uncovered_components_stay_inside_member_reach(self) -> None:
        local_dir = self.repo / "docs/alpha/style"
        local_dir.mkdir(parents=True)
        _ = (local_dir / "local.md").write_text(
            "---\ntier: B\nfamily: names\ninput_scope: file\ncandidates:\n  kind: regex\n"
            + "  pattern: value\n  surface: partial\n  uncovered: other names\n---\n# Local\n"
        )
        rule_id = "local:docs/alpha/style/local.md"
        self.set_tip(self.initial_tip)
        ledger = self.ledger()

        self.assertEqual({site.path for site in ledger.listed_sites(rule_id)}, set(self.sources[:2]))
        self.assertEqual({(cell.rule, cell.path) for cell in ledger.cells()}, {
            (component, path) for component in (rule_id, rule_id + "#uncovered") for path in self.sources[:2]
        })
        self.assertEqual(ledger.listed_sites(rule_id, crate="crates/beta"), ())
        for component in (rule_id, rule_id + "#uncovered"):
            with self.subTest(component=component):
                refusal = self.cli(
                    "record", "--rule", component, "--path", self.sources[2], "--commit", self.initial_tip,
                    "--rule-blob", self.blob(rule_id), "--verdict", "clean", "--ticket", "27001",
                    "--worker", "test-worker", success=False,
                )
                self.assertEqual(refusal.returncode, 2)
                self.assertIn(component, refusal.stderr)

    def test_summary_excludes_legacy_process_and_pseudo_rules_and_counts_both_components(self) -> None:
        partial = self.rule(
            "partial", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
            + "  kind: regex\n  pattern: value\n  surface: partial\n  uncovered: other names\n",
        )
        _ = self.rule("legacy", "mechanism: llm\n")
        _ = self.rule("process", "tier: E\n")
        self.set_tip(self.initial_tip)
        for path in self.sources:
            self.record(partial + "#uncovered", path, self.initial_tip)
        report = self.summary_report()
        self.assertEqual((report["rules_done"], report["rules_total"], report["unclassified_rules"]), (0, 1, 1))
        self.assertEqual(report["cells_current_pct"], 50.0)
        for path in self.sources:
            self.record(partial, path, self.initial_tip)
        report = self.summary_report()
        self.assertEqual((report["rules_done"], report["rules_total"], report["cells_current_pct"]), (1, 1, 100.0))
        rule_path = self.rule_dir / "partial.md"
        _ = rule_path.write_text(rule_path.read_text() + "More requirements\n")
        report = self.summary_report()
        self.assertEqual((report["rules_done"], report["stale"], report["cells_current_pct"]), (0, 8, 0.0))

    def test_summary_matches_rule_progress_with_only_one_partial_component_done(self) -> None:
        partial = self.rule(
            "partial", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
            + "  kind: regex\n  pattern: value\n  surface: partial\n  uncovered: other names\n",
        )
        read_rule = self.rule("read")
        lint_rule = self.rule("lint", "tier: A\nmechanism: clippy\n")
        structure = self.rule("structure", "tier: D\nfamily: modules\n")
        legacy = self.rule("legacy", "mechanism: llm\n")
        process = self.rule("process", "tier: E\n")
        self.set_tip(self.initial_tip)
        self.lint(self.initial_tip, "clippy", True, {})
        for path in self.sources:
            self.record(read_rule, path, self.initial_tip)
            self.record(partial, path, self.initial_tip)
        ledger = self.ledger()
        progress = {row.rule_id: row for row in ledger.rule_counts(style_ledger.WholeRepository())}
        self.assertTrue(progress[lint_rule].complete)
        self.assertTrue(progress[read_rule].complete)
        self.assertFalse(progress[partial].complete)
        self.assertFalse(progress[structure].complete)
        self.assertIn(process, progress)
        self.assertNotIn(legacy, progress)
        counted = [row for row in progress.values() if row.tier in ("A", "B", "C", "D")]

        with mock.patch.object(ledger, "_coverage", wraps=cast(object, getattr(ledger, "_coverage"))) as coverage:
            summary = ledger.summary()
            coverage.assert_called_once_with(None, None)

        self.assertEqual(summary.rules_done, sum(row.complete for row in counted))
        self.assertEqual(summary.rules_total, len(counted))
        self.assertEqual(summary.unclassified_rules, 1)

    def test_summary_all_legacy_is_zero_of_zero_with_no_pending_handoffs(self) -> None:
        _ = self.rule("legacy", "mechanism: llm\n")
        _ = self.rule("old-tool", "mechanism: clippy\n")
        self.set_tip(self.initial_tip)
        report = self.summary_report()
        self.assertEqual(set(report), {
            "rules_done", "rules_total", "unclassified_rules", "cells_current_pct", "stale", "proposals",
            "waiting_to_merge_back", "oldest_waiting", "synced_at", "synced_tip",
        })
        self.assertEqual((report["rules_done"], report["rules_total"], report["unclassified_rules"]), (0, 0, 2))
        self.assertEqual((report["waiting_to_merge_back"], report["oldest_waiting"]), (0, None))
        self.assertIsInstance(self.ledger().summary().waiting, style_ledger.NoPendingHandoffs)
        self.assertEqual(self.cli("handoff", "pending").stdout.strip(), "no pending hand-offs")

    def test_summary_counts_unsent_handoffs_from_creation_and_keeps_oldest_after_send(self) -> None:
        self.set_tip(self.initial_tip)
        _ = self.git("branch", "style/main")
        _ = self.cli("reconcile", "--branch-point", "main", "--style-branch", "style/main")
        _ = self.cli("handoff", "add", "--checkpoint", self.initial_tip)
        with closing(sqlite3.connect(self.root / "state/sample/ledger.sqlite")) as connection:
            created = cast(list[tuple[str]], connection.execute("SELECT created_at FROM handoffs").fetchall())[0][0]
        report = self.summary_report()
        self.assertEqual((report["waiting_to_merge_back"], report["oldest_waiting"]), (1, created))
        _ = self.git("commit", "--allow-empty", "-q", "-m", "Another checkpoint")
        second = self.git("rev-parse", "HEAD")
        _ = self.cli("handoff", "add", "--checkpoint", second)
        _ = self.cli("handoff", "send", "--checkpoint", self.initial_tip, "--to", "parent")
        report = self.summary_report()
        self.assertEqual((report["waiting_to_merge_back"], report["oldest_waiting"]), (2, created))
        waiting = self.ledger().summary().waiting
        self.assertIsInstance(waiting, style_ledger.PendingHandoffs)
        if isinstance(waiting, style_ledger.PendingHandoffs):
            self.assertEqual((waiting.count, waiting.oldest_pending_since), (2, datetime.fromisoformat(created)))

    def test_synced_time_survives_reopen_and_repeat_set_tip_advances_it(self) -> None:
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        first = ledger.synced_at()
        self.assertEqual(first.utcoffset(), timezone.utc.utcoffset(first))
        self.assertEqual(self.ledger().synced_at(), first)
        self.assertEqual(datetime.fromisoformat(self.summary_report()["synced_at"]), first)

        self.set_tip(self.initial_tip)

        self.assertGreater(ledger.synced_at(), first)
        self.assertEqual(self.summary_report()["synced_tip"], self.initial_tip)

    def test_version_three_migration_keeps_judgments_sites_and_style_branch_and_dates_sync(self) -> None:
        read_rule = self.rule("read")
        listed = self.rule(
            "listed", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
            + "  kind: regex\n  pattern: value\n  surface: whole\n",
        )
        state_file = self.root / "state/sample/ledger.sqlite"
        state_file.parent.mkdir(parents=True)
        with closing(sqlite3.connect(state_file)) as connection:
            for version in (1, 2, 3):
                _ = connection.executescript(style_ledger.MIGRATIONS[version])
            _ = connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (3)")
            _ = connection.execute("INSERT INTO sync VALUES (1,?,?)", (self.initial_tip, "refs/heads/style/main"))
            _ = connection.execute(
                'INSERT INTO judgments(rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,verdict_detail,ticket,worker,recorded_at) '
                + 'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (read_rule, self.blob(read_rule), "file", self.git("rev-parse", f"{self.initial_tip}:{self.sources[0]}"),
                 self.sources[0], self.initial_tip, "held", "reviewed", "old-ticket", "worker", "2026-10-16T00:00:00+00:00"),
            )
            _ = connection.execute("INSERT INTO listed_rules VALUES (?,?,?)", (listed, self.blob(listed), self.initial_tip))
            _ = connection.execute("INSERT INTO listed_sites VALUES (?,?,?,?,?,?)", (
                listed, self.blob(listed), self.initial_tip, self.sources[0], 1, "pub fn value() -> u32 { 1 }",
            ))
            connection.commit()
        before = datetime.now(timezone.utc)

        ledger = self.ledger()

        self.assertEqual(self.states(read_rule)[self.sources[0]], "current")
        self.assertEqual([(site.path, site.line, site.text) for site in ledger.listed_sites(listed)], [
            (self.sources[0], 1, "pub fn value() -> u32 { 1 }"),
        ])
        self.assertLessEqual(before.replace(microsecond=0), ledger.synced_at())
        self.assertLessEqual(ledger.synced_at(), datetime.now(timezone.utc))
        self.assertEqual(self.ledger().synced_at(), ledger.synced_at())
        with closing(sqlite3.connect(state_file)) as connection:
            versions = cast(list[tuple[int]], connection.execute("SELECT version FROM schema_version").fetchall())
            sync = cast(list[tuple[str, str]], connection.execute("SELECT tip,style_branch FROM sync").fetchall())
        self.assertEqual(versions, [(max(style_ledger.MIGRATIONS),)])
        self.assertEqual(sync, [(self.initial_tip, "refs/heads/style/main")])

        self.write("README.md", "Advance the migrated listed view\n")
        changed_tip = self.commit("Advance listed inputs")
        with self.ledger() as refreshed:
            refreshed.set_tip(changed_tip)
            self.assertEqual({site.path for site in refreshed.listed_sites(listed)}, set(self.sources))
        with self.ledger() as refreshed, mock.patch.object(
            candidate_generators, "enumerate_candidates", side_effect=AssertionError("unchanged generator")
        ):
            self.assertEqual({site.path for site in refreshed.listed_sites(listed)}, set(self.sources))

    def test_rust_files_exposes_the_synced_universe_even_with_only_crate_rules(self) -> None:
        _ = self.rule("structure", "tier: D\nfamily: modules\n")
        self.write("crates/alpha/src/ignored/hidden.rs", "pub fn ignored() {}\n")
        self.write("rustfmt.toml", 'ignore = ["crates/alpha/src/ignored"]\n')
        self.write("tools/root.rs", "pub fn root() {}\n")
        tip = self.commit("Add ignored and root Rust files")
        self.set_tip(tip)
        self.write("crates/alpha/src/untracked.rs", "pub fn untracked() {}\n")
        self.write("rustfmt.toml", 'ignore = ["crates/beta"]\n')
        ledger = self.ledger()

        self.assertEqual(ledger.rust_files("crates/alpha"), self.sources[:2])
        self.assertEqual(ledger.rust_files("crates/beta"), self.sources[2:])
        self.assertEqual(ledger.rust_files("."), ("tools/root.rs",))
        self.assertEqual(ledger.rust_files("missing"), ())

    def test_version_four_migration_preserves_work_and_reports_missing_historical_pin_text(self) -> None:
        rule = self.rule("read")
        blob = self.blob(rule)
        database = self.root / "state/sample/ledger.sqlite"
        database.parent.mkdir(parents=True)
        now = "2026-10-16T10:00:00+00:00"
        with closing(sqlite3.connect(database)) as connection:
            for version in (1, 2, 3, 4):
                _ = connection.executescript(style_ledger.MIGRATIONS[version])
            _ = connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (4)")
            _ = connection.execute("INSERT INTO sync VALUES (1,?,?,?)", (self.initial_tip, "refs/heads/main", now))
            _ = connection.execute(
                "INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?,?,'queued','','',?,?)",
                ("1001", style_unit_id("read"), "read", "names", "", "crates/alpha", json.dumps(list(self.sources[:2])), "[]",
                 json.dumps([rule]), json.dumps({rule: blob}), now, now),
            )
            _ = connection.execute("INSERT INTO handoffs VALUES (?,'sent','','parent',?,?)", (self.initial_tip, now, now))
            _ = connection.execute(
                'INSERT INTO judgments(rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,verdict_detail,ticket,worker,recorded_at) '
                + 'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (rule, blob, "file", self.git("rev-parse", f"{self.initial_tip}:{self.sources[0]}"), self.sources[0],
                 self.initial_tip, "clean", "", "1001", "worker", now),
            )
            connection.commit()

        ledger = self.ledger()

        self.assertEqual([ticket["id"] for ticket in ledger.queued_tickets(ticket_owner_id("read"))], ["1001"])
        self.assertEqual(ledger.queued_tickets(ticket_owner_id("read"))[0]["base"], "")
        self.assertEqual(ledger.next_ticket_id(), "1002")
        self.assertEqual([(handoff["checkpoint"], handoff["state"]) for handoff in ledger.pending_handoffs()], [(self.initial_tip, "sent")])
        self.assertEqual(self.states(rule)[self.sources[0]], "current")
        with self.assertRaisesRegex(style_ledger.LedgerError, f"1001: no pinned text for {blob}"):
            _ = ledger.pinned_rule_texts("1001")
        ledger.ticket_add("1002", ticket_owner_id("read"), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        self.assertEqual(ledger.pinned_rule_texts("1001"), ledger.pinned_rule_texts("1002"))
        with closing(sqlite3.connect(database)) as connection:
            versions = cast(list[tuple[int]], connection.execute("SELECT version FROM schema_version").fetchall())
        self.assertEqual(versions, [(max(style_ledger.MIGRATIONS),)])


    def test_workspace_checkpoint_shares_only_recorded_matching_ticket_proofs_across_reopen(self) -> None:
        source = "fn f() {\n    let old = input;\n    consume(old);\n    let second = input;\n    consume(second);\n}\n"
        ledger, issue, base = self.binding_ticket(source, ((2, "old", "fresh"),))
        path = self.sources[0]
        rule = self.rule("prefer-type-named-fields-and-bindings")
        with legacy_overlapping_tickets():
            judging = self.judging_ticket(ledger, rule, path)
        second = ledger.hold(rule, path, 4, source.splitlines()[3], "rename", "second", "next", self.blob(rule), judging)
        other_issue = self.root / "second.md"
        ledger.file_held(second.finding_id, other_issue)
        ledger.ticket_drop(judging)
        # Workspace tickets retain separate decisions and finding ownership.
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET crate='.' WHERE id='1'")
        ledger.ticket_add("10001", ticket_owner_id("names-second"), "proposal", "names", ".", [path], [rule],
                          proposal=str(other_issue), finding_ids=(second.finding_id,))
        with legacy_overlapping_tickets():
            ledger.ticket_assign("10001", "main")
        self.assertEqual(ledger.ticket_base("10001"), base)
        self.write(path, source.replace("old", "fresh").replace("second", "next"))
        checkpoint = self.commit("Two separately approved binding renames")
        ledger.set_tip(checkpoint, "main")
        ledger.ticket_checkpoint("1", checkpoint)
        with self.assertRaises(style_ledger.LedgerError):
            ledger.bulk_share_checkpoint(("1", "10001"))
        ledger.ticket_checkpoint("10001", checkpoint)
        first, = ledger.proposal_findings(issue)
        self.assertNotIsInstance(ledger.applied_check(first, checkpoint), AppliedInCode)
        for column, changed in (("base", self.initial_tip), ("branch", "refs/heads/unrelated"),
                                ("checkpoint", base), ("rules", "[]"), ("crate", "crates/alpha"),
                                ("kind", "read"), ("family", "values")):
            with self.subTest(column=column), closing(sqlite3.connect(ledger.database)) as connection:
                previous = cast(tuple[str], connection.execute(f"SELECT {column} FROM tickets WHERE id='10001'").fetchone())[0]
                with connection:
                    _ = connection.execute(f"UPDATE tickets SET {column}=? WHERE id='10001'", (changed,))
                with self.assertRaises(style_ledger.LedgerError):
                    ledger.bulk_share_checkpoint(("1", "10001"))
                with connection:
                    _ = connection.execute(f"UPDATE tickets SET {column}=? WHERE id='10001'", (previous,))
        ledger.bulk_share_checkpoint(("1", "10001"))
        ledger.bulk_share_checkpoint(("10001", "1"))  # Idempotent; also clears an earlier incomplete proof.
        self.assertIsInstance(ledger.applied_check(first, checkpoint), AppliedInCode)
        self.assertNotIsInstance(ledger.applied_check(first, base), AppliedInCode)
        # A fresh process reads the group; merging the first ticket must not hide its proof from the second.
        reopened = self.ledger()
        self.assertEqual(reopened.ticket_merge("1"), ())
        self.assertEqual(reopened.ticket_merge("10001"), ())
        self.assertTrue(all(isinstance(f.state, style_ledger.Built)
                            for f in reopened.named_held((first.finding_id, second.finding_id))))

BERTH_CLAIMS = {
    label: f"01900a1b-0000-7000-8000-{number:012x}"
    for number, label in enumerate((
        "director", "foreign", "left-unmapped", "live-ticket", "merged-ticket", "no-ticket", "phase-1583",
        "phase-1589", "post-merge", "previous-claim", "saved-phase", "settled", "shared", "unlinked-phase",
    ), start=1)
}


@final
class MergedBerthReservationTests(StylePlanFixture):
    def assign_ticket(self, ticket: str, path: str, *, unit: str = "names",
                      batch: style_ledger.BatchOwner | style_ledger.UnbatchedTicket = style_ledger.UNBATCHED_TICKET) -> str:
        rule = self.rule(f"berth-claim-{ticket}")
        with self.ledger() as ledger:
            ledger.ticket_add(ticket, ticket_owner_id(unit), "read", unit, "crates/alpha", [path], [rule], batch_owner=batch)
            ledger.ticket_assign(ticket, f"demo-style-{unit}")
            _ = ledger.ticket_base(ticket)
        return rule

    def style_director(self) -> staff.StaffRow:
        with self.ledger() as ledger:
            owner = ledger.unit_row(ticket_owner_id("names"))
        path = staff.record_path()
        document = cast(dict[str, object], json.loads(path.read_text()))
        rows = cast(list[dict[str, object]], document["rows"])
        next(row for row in rows if row["id"] == owner.id)["unit_type"] = "style"
        _ = path.write_text(json.dumps(document))
        return owner

    def director_edit(self, owner: staff.StaffRow, path: str, reservation: str, *,
                      mapped: bool = True) -> subprocess.CompletedProcess[str]:
        reservation = BERTH_CLAIMS[reservation]
        berth = self.repo / ".git" / phase_reservation.LEDGER_DIRECTORY
        berth.mkdir(exist_ok=True)
        session_map = berth / phase_reservation.SESSION_MAP_FILE
        executable = self.root / "bin/cargo-berth"
        _ = executable.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
assert sys.argv[1:] == ['hook', 'pre-tool-use']
event = json.load(sys.stdin)
assert event['session_id'] == {str(owner.current_session)!r}
if {mapped!r}:
    Path({str(session_map)!r}).write_text(json.dumps({{'identities': {{
        event['session_id']: {{'reservation_id': {reservation!r}, 'coordination_run_id': 'run'}}
    }}}}))
print(' {{ "systemMessage": "Native hook message" }} ')
""")
        executable.chmod(0o755)
        hook = Path(__file__).resolve().parents[1] / "berth/install/hooks/berth_pre_edit.sh"
        event = {"session_id": owner.current_session, "cwd": str(self.unit), "tool_name": "Edit",
                 "tool_input": {"file_path": str(self.unit / path)}}
        # Seed the legacy mapping through the native hook.
        old_staff = self.root / "legacy-hook-staff.json"
        _ = old_staff.write_text(json.dumps({"schema": 2, "rows": []}))
        return subprocess.run([str(hook)], input=json.dumps(event), capture_output=True, text=True,
                              cwd=self.unit, env={**os.environ, "STAFF_FILE": str(old_staff)}, check=False,
                              timeout=TEST_HANG_GUARD_SECS)

    def phase_edit(self, owner: staff.StaffRow, ticket: str, reservation: str, path: str, *, phase_id: str = "7") -> Path:
        reservation = BERTH_CLAIMS[reservation]
        (self.repo / ".git" / phase_reservation.LEDGER_DIRECTORY).mkdir(exist_ok=True)
        run = self.root / ("ticket-run-" + ticket)
        directory = phase_reservation.phase_directory(run, phase_id)
        _ = phase_reservation.enroll(directory, phase_id, "board_ready")
        name = work_name.legacy_work_name(owner.current_session, phase_id)
        _ = (directory / work_name.WORK_NAME_FILE).write_text(name)
        _ = (run / recorder_state.STATE_FILENAME).write_text(json.dumps({
            "owner_staff_id": owner.id, "open_phases": [{"id": phase_id, "title": ticket, "status": "active"}]}))
        head = self.git("rev-parse", "HEAD", cwd=self.unit)
        answer = {"status": "clear", "payload": {"data": {"acquisition": {
            "reservation_id": reservation, "coordination_run_id": "run", "phase_start_head": head}}}}
        executable = self.root / "bin/cargo-berth"
        _ = executable.write_text(f"""#!{sys.executable}
import os, sys
assert sys.argv[1:] == ['check', {path!r}, '--json']
assert os.environ['CARGO_BERTH_SESSION_ID'] == {name!r}
print({json.dumps(answer)!r})
""")
        executable.chmod(0o755)
        phase = phase_reservation.OpenPhase(phase_id, directory, phase_reservation.KnownPhaseWorktree(self.unit))
        result = phase_reservation.check_phase_edit(self.unit, [path], owner.current_session, phase, [phase])
        self.assertEqual(result.status, phase_reservation.CLEAR)
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)
        return directory

    def checkpoint_ticket(self, ticket: str, path: str, rule: str, directory: Path | None = None,
                          *, worktree: Path | None = None) -> None:
        worktree = worktree or self.unit
        _ = (worktree / path).write_text(f"pub fn checkpoint_{ticket}() {{}}\n")
        _ = self.git("add", "--", path, cwd=worktree)
        _ = self.git("commit", "-qm", f"Checkpoint ticket {ticket}", cwd=worktree)
        self.tip = self.git("rev-parse", "HEAD", cwd=worktree)
        self.record(rule, path, self.tip, ticket=ticket)
        with self.ledger() as ledger:
            if directory is not None:
                phase_reservation.committed(directory, self.tip, ticket, worktree)
                ledger.ticket_checkpoint(ticket, self.tip, str(directory.parent.parent), directory.name)
            else:
                ledger.ticket_checkpoint(ticket, self.tip)
            _ = self.git("merge", "-q", "--ff-only", self.tip, cwd=self.style)
            ledger.set_tip(self.tip, "style/main")

    def fake_berth_release(self, settled: str = "", retry: str = "", *, directors: tuple[str, ...] = (),
                           retry_attempts: int = 1, foreign_root: Path | None = None, shared: bool = False) -> Path:
        settled, retry = (BERTH_CLAIMS[label] if label else "" for label in (settled, retry))
        directors = tuple(BERTH_CLAIMS[label] for label in directors)
        calls = self.root / "berth-release-calls"
        ledger = self.repo / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir(exist_ok=True)
        (ledger / phase_reservation.JOURNAL_FILE).touch()
        executable = self.root / "bin/cargo-berth"
        snapshot = {
            "target": "refs/heads/style/main",
            "holder": {"worktree_root": str(self.unit), "branch": "refs/heads/demo-style-names"},
            "lifecycle": "active", "edit_blocking_status": "blocking", "source": {"kind": "plan_shrink"},
            "scopes": list(self.sources[:2]),
            "merge_extent": {"status": "not_derived", "protection": [{"kind": "file", "path": self.sources[0]}]},
        }
        foreign = {**snapshot, "reservation_id": BERTH_CLAIMS["foreign"],
                   "holder": {"worktree_root": str(foreign_root or self.style), "branch": "refs/heads/style/main"}}
        _ = executable.write_text(f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path
log = Path({str(calls)!r})
previous = log.read_text().splitlines() if log.exists() else []
def released(reservation):
    attempts = {retry_attempts!r} if reservation == {retry!r} else 0
    return previous.count(reservation) > attempts
if sys.argv[1:] == ['board', '--json']:
    entries = [{foreign!r}]
    for reservation in {directors!r}:
        if not released(reservation):
            status = 'outstanding' if reservation in previous else 'active'
            entries.append({{**{snapshot!r}, 'reservation_id': reservation, 'lifecycle': status}})
    sections = {{name: {{'journal_position': {{}}, 'entries': []}} for name in (
        'ready_now', 'waiting', 'unresolved_overlaps', 'unconstrained_reservations', 'resolved')}}
    sections['ready_now']['entries'] = entries
    print(json.dumps({{'output_contract_version': 6, 'verb': 'board', 'status': 'board_ready',
                      'payload': {{'kind': 'board', 'data': {{'targets': [], **sections}}}}}}))
elif sys.argv[1] == 'board':
    assert Path.cwd() in (Path({str(self.repo)!r}), Path({str(self.unit)!r}))
    flag, reservation, output = sys.argv[2:]
    assert (flag, output) == ('--reservation', '--json')
    status = 'released_without_checkpoint' if reservation == {settled!r} else (
        'released_after_checkpoint' if released(reservation) else 'active')
    tip = subprocess.check_output(['git', '-C', {str(self.unit)!r}, 'rev-parse', 'HEAD'], text=True).strip()
    print(json.dumps({{'payload': {{'data': {{'lifecycle': {{'status': status, 'protected_tip': tip}}}}}}}}))
else:
    assert Path.cwd() == Path({str(self.unit)!r})
    if '--keep-work' in sys.argv:
        verb, output, keep, why, reason, separator, reservation = sys.argv[1:]
        assert (verb, output, keep, why, separator) == ('release', '--json', '--keep-work', '--why', '--')
        assert reason.strip()
    elif {shared!r}:
        print(json.dumps({{'message': 'Cannot prove a separate checkpoint. Shared unlanded commit.'}}))
        sys.exit(5)
    elif len(sys.argv) == 4:
        verb, reservation, output = sys.argv[1:]
        assert (verb, output) == ('release', '--json')
    else:
        verb, *args, reservation = sys.argv[1:]
        assert (verb, args) == ('release', ['--json', '--'])
    with log.open('a') as file:
        file.write(reservation + '\\n')
    with log.with_suffix('.names').open('a') as file:
        file.write(json.dumps([reservation, os.environ.get('CARGO_BERTH_SESSION_ID')]) + '\\n')
    if reservation == {retry!r} and previous.count(reservation) < {retry_attempts!r}:
        print(json.dumps({{'status': 'outstanding', 'message': 'waiting for integration'}}))
        sys.exit(0)
    if reservation == {settled!r}:
        print(json.dumps({{'status': 'already_released'}}))
        sys.exit(2)
    print(json.dumps({{'status': 'released' if '--keep-work' in sys.argv else 'integrated', 'reservations': [reservation]}}))
""")
        executable.chmod(0o755)
        return calls

    def merge_ticket(self, ticket: str) -> None:
        with mock.patch.object(sys, "argv", ["style_ledger.py", "ticket", "merge", "--repo", str(self.repo), "--id", ticket]), redirect_stdout(io.StringIO()):
            style_ledger.main()

    def released(self, calls: Path) -> list[str]:
        labels = {claim: label for label, claim in BERTH_CLAIMS.items()}
        return [labels.get(claim, claim) for claim in calls.read_text().splitlines()] if calls.exists() else []

    def test_ticket_drop_closes_the_phase_and_retries_only_its_claim(self) -> None:
        self.check_ticket_drop()

    def test_ticket_drop_recovers_a_claim_missing_from_the_ledger(self) -> None:
        with mock.patch.object(style_ledger, "record_phase_berth_claim"):
            self.check_ticket_drop()

    def prepare_drop(self, batch: style_ledger.BatchOwner | style_ledger.UnbatchedTicket = style_ledger.UNBATCHED_TICKET
                     ) -> tuple[Path, Path, Path]:
        self.sync()
        owner = self.style_director()
        path = self.sources[0]
        _ = self.assign_ticket("1583", path, batch=batch)
        directory = self.phase_edit(owner, "1583", "phase-1583", path)
        run = directory.parent.parent
        record = staff.record_path()
        document = cast(dict[str, object], json.loads(record.read_text()))
        rows = cast(list[dict[str, object]], document["rows"])
        next(row for row in rows if row["id"] == owner.id)["run"] = str(run)
        _ = record.write_text(json.dumps(document))
        history = self.root / "history"
        events = history / "runs" / (run.name + ".jsonl")
        events.parent.mkdir(parents=True)
        _ = (run / recorder_state.STATE_FILENAME).write_text(json.dumps({
            "owner_staff_id": owner.id, "run_id": run.name, "history_file": str(events),
            "open_phases": [{"id": "7", "title": "1583", "instance_id": "instance", "status": "active"}]}))
        calls = self.fake_berth_release(retry="phase-1583", directors=("director", "phase-1583"))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, UNIT_HISTORY_DIR=str(history),
                                                            STALL_WATCH_STATE_DIR=str(self.root / "watch"))))
        return directory, events, calls

    def test_ticket_drop_keeps_shared_work_on_the_branch(self) -> None:
        directory, _, _ = self.prepare_drop()
        calls = self.fake_berth_release(shared=True)
        with self.ledger() as ledger:
            ledger.ticket_drop("1583")
        self.assertEqual(self.released(calls), ["phase-1583"])
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def close_claim_phase(self, directory: Path, command: str, *args: str) -> str:
        result = subprocess.run(["scripts/lib/py", "scripts/direct/progress_history.py", command,
                                 "--session-dir", str(directory.parent.parent), *args],
                                capture_output=True, text=True, check=True)
        return result.stderr

    def test_direct_drop_keeps_shared_work(self) -> None:
        directory, _, _ = self.prepare_drop()
        calls = self.fake_berth_release(shared=True)
        _ = self.close_claim_phase(directory, "drop-phase", "--phase-id", "7", "--reason", "Stop work")
        self.assertEqual(self.released(calls), ["phase-1583"])
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_direct_drop_retries_a_refused_release_once(self) -> None:
        directory, events, calls = self.prepare_drop()
        args = ("drop-phase", "--phase-id", "7", "--reason", "Stop work")
        errors = self.close_claim_phase(directory, *args)
        self.assertEqual(len(errors.splitlines()), 1, errors)
        self.assertIn(BERTH_CLAIMS["phase-1583"], errors)
        self.assertIn("waiting for integration", errors)
        self.assertTrue((directory / phase_reservation.STATE_FILE).exists())
        _ = self.close_claim_phase(directory, *args)
        self.assertEqual(events.read_text().count('"phase_dropped"'), 1)
        self.assertEqual(self.released(calls), ["phase-1583", "phase-1583"])
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_stopped_run_keeps_shared_work(self) -> None:
        directory, _, _ = self.prepare_drop()
        calls = self.fake_berth_release(shared=True)
        _ = self.close_claim_phase(directory, "finish-run", "--status", "stopped")
        self.assertEqual(self.released(calls), ["phase-1583"])
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_completed_phase_reports_held_claim(self) -> None:
        directory, _, calls = self.prepare_drop()
        errors = self.close_claim_phase(directory, "finish-phase", "--phase-id", "7", "--status", "completed")
        self.assertEqual(len(errors.splitlines()), 1, errors)
        self.assertIn(BERTH_CLAIMS["phase-1583"], errors)
        self.assertIn("checkpoint", errors)
        self.assertEqual(self.released(calls), [])
        self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)

    def test_stopped_phase_keeps_shared_work_on_the_branch(self) -> None:
        directory, _, _ = self.prepare_drop()
        name = work_name.read_work_name(directory)
        calls = self.fake_berth_release(shared=True)
        _ = self.close_claim_phase(directory, "finish-phase", "--phase-id", "7", "--status", "stopped")
        self.assertEqual(self.released(calls), ["phase-1583"])
        self.assertEqual(calls.with_suffix(".names").read_text().splitlines(),
                         [json.dumps([BERTH_CLAIMS["phase-1583"], name])])
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_stopped_phase_reports_a_refused_release(self) -> None:
        directory, _, calls = self.prepare_drop()
        errors = self.close_claim_phase(directory, "finish-phase", "--phase-id", "7", "--status", "stopped")
        self.assertEqual(len(errors.splitlines()), 1, errors)
        self.assertIn(BERTH_CLAIMS["phase-1583"], errors)
        self.assertIn("waiting for integration", errors)
        self.assertEqual(self.released(calls), ["phase-1583"])
        self.assertTrue((directory / phase_reservation.STATE_FILE).exists())

    def test_drop_recovers_a_closed_checkpoint_without_a_claim_row(self) -> None:
        with mock.patch.object(style_ledger, "record_phase_berth_claim"):
            directory, _, calls = self.prepare_drop()
        self.checkpoint_ticket("1583", self.sources[0], "global:rust/berth-claim-1583.md", directory)
        errors = self.close_claim_phase(directory, "finish-phase", "--phase-id", "7", "--status", "completed")
        self.assertEqual(len(errors.splitlines()), 1, errors)
        self.assertIn(BERTH_CLAIMS["phase-1583"], errors)
        self.assertIn("pending", errors)
        self.assertEqual(self.released(calls), [])
        with self.ledger() as ledger, self.assertRaisesRegex(style_ledger.LedgerError, "waiting for integration"):
            ledger.ticket_drop("1583")
        self.assertTrue((directory / phase_reservation.STATE_FILE).exists())
        with self.ledger() as ledger, closing(sqlite3.connect(ledger.database)) as connection:
            query = "SELECT ticket FROM pending_ticket_drops"
            self.assertEqual(connection.execute(query).fetchall(), [("1583",)])
            ledger.ticket_drop("1583")
            self.assertEqual(connection.execute(query).fetchall(), [])
            ledger.ticket_drop("1583")
        self.assertEqual(self.released(calls), ["phase-1583", "phase-1583"])
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_retry_clears_the_ticket_reference_after_phase_state_deletion(self) -> None:
        directory, _, _ = self.prepare_drop()
        _ = self.fake_berth_release()
        self.checkpoint_ticket("1583", self.sources[0], "global:rust/berth-claim-1583.md", directory)
        with self.ledger() as ledger, closing(sqlite3.connect(ledger.database)) as connection:
            _ = connection.execute("CREATE TRIGGER interrupt_release BEFORE UPDATE OF released ON ticket_berth_claims "
                                   + "BEGIN SELECT RAISE(ABORT,'interrupted'); END")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted"):
                ledger.ticket_drop("1583")
            self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
            _ = connection.execute("DROP TRIGGER interrupt_release")
        with self.ledger() as ledger, closing(sqlite3.connect(ledger.database)) as connection:
            ledger.ticket_drop("1583")
            self.assertEqual(connection.execute("SELECT ticket FROM pending_ticket_drops").fetchall(), [])
            query = "SELECT reservation_session_dir,reservation_phase FROM tickets WHERE id='1583'"
            self.assertEqual(connection.execute(query).fetchone(), ("", ""))

    def test_old_recorder_state_does_not_block_another_unit(self) -> None:
        directory, _, calls = self.prepare_drop()
        snapshot = directory.parent.parent / recorder_state.STATE_FILENAME
        current = snapshot.read_text()
        _ = snapshot.write_text('{"phase_last_percent": 50}')
        with self.ledger() as ledger, self.assertRaises(recorder_state.OldRecorderState):
            ledger.ticket_drop("1583")
        _ = self.modules_unit()
        _ = self.assign_ticket("1589", self.sources[1], unit="modules")
        rule = self.rule_dir / "berth-claim-1589.md"
        _ = rule.write_text(rule.read_text() + "Changed body.\n")
        definitions = {item.rule_id: item for item in rules.load_rules(self.repo)}
        errors = io.StringIO()
        with self.ledger() as ledger, closing(sqlite3.connect(ledger.database)) as connection, redirect_stderr(errors):
            _ = ledger.withdraw_superseded(definitions)
            self.assertIn("old shape", errors.getvalue())
            self.assertEqual(ledger.ticket_get("1589")["state"], "dropped")
            query = "SELECT ticket FROM pending_ticket_drops"
            self.assertEqual(connection.execute(query).fetchall(), [("1583",)])
            self.assertEqual(self.released(calls), [])
            _ = snapshot.write_text(current)
            _ = self.fake_berth_release()
            _ = ledger.withdraw_superseded(definitions)
            self.assertEqual(connection.execute(query).fetchall(), [])
            self.assertEqual(self.released(calls), ["phase-1583"])

    def test_pending_drop_does_not_block_another_unit(self) -> None:
        _ = self.prepare_drop()
        calls = self.fake_berth_release(retry="phase-1583", retry_attempts=2)
        with self.ledger() as ledger, self.assertRaisesRegex(style_ledger.LedgerError, "waiting for integration"):
            ledger.ticket_drop("1583")
        _ = self.modules_unit()
        _ = self.assign_ticket("1589", self.sources[1], unit="modules")
        rule = self.rule_dir / "berth-claim-1589.md"
        _ = rule.write_text(rule.read_text() + "Changed body.\n")
        definitions = {item.rule_id: item for item in rules.load_rules(self.repo)}
        errors = io.StringIO()
        with self.ledger() as ledger, closing(sqlite3.connect(ledger.database)) as connection, redirect_stderr(errors):
            _ = ledger.withdraw_superseded(definitions)
            self.assertIn("waiting for integration", errors.getvalue())
            self.assertEqual(ledger.ticket_get("1589")["state"], "dropped")
            query = "SELECT ticket FROM pending_ticket_drops"
            self.assertEqual(connection.execute(query).fetchall(), [("1583",)])
            _ = ledger.withdraw_superseded(definitions)
            self.assertEqual(connection.execute(query).fetchall(), [])
        self.assertEqual(self.released(calls), ["phase-1583"] * 3)

    def test_batch_recovery_retries_release_after_drop(self) -> None:
        batch = style_ledger.BatchOwner("test-batch")
        directory, _, calls = self.prepare_drop(batch)
        with self.ledger() as ledger, self.assertRaisesRegex(style_ledger.LedgerError, "waiting for integration"):
            ledger.ticket_drop_batch("1583", batch)
        with self.ledger() as ledger:
            ledger.ticket_drop_batch("1583", batch)
        self.assertEqual(self.released(calls), ["phase-1583", "phase-1583"])
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_rule_cancellation_retries_release_after_drop(self) -> None:
        directory, _, calls = self.prepare_drop()
        rule = self.rule_dir / "berth-claim-1583.md"
        _ = rule.write_text(rule.read_text() + "Changed body.\n")
        definitions = {item.rule_id: item for item in rules.load_rules(self.repo)}
        errors = io.StringIO()
        with self.ledger() as ledger, redirect_stderr(errors):
            _ = ledger.withdraw_superseded(definitions)
        self.assertIn("waiting for integration", errors.getvalue())
        with self.ledger() as ledger:
            _ = ledger.withdraw_superseded(definitions)
        self.assertEqual(self.released(calls), ["phase-1583", "phase-1583"])
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_drop_retries_after_phase_finished(self) -> None:
        _, events, _ = self.prepare_drop()
        calls = self.fake_berth_release()
        execute = subprocess.run

        def interrupt(command: list[str], **_kwargs: object) -> object:
            if "drop-phase" in command:
                script = """
from unittest.mock import patch
from scripts.direct import progress_history
with patch.object(progress_history, "_finished_phase", side_effect=SystemExit("interrupted")):
    progress_history.main()
"""
                return execute([command[0], "-c", script, *command[2:]], capture_output=True, text=True)
            return cast(object, mock.DEFAULT)

        with self.ledger() as ledger, mock.patch.object(subprocess, "run", wraps=execute, side_effect=interrupt):
            with self.assertRaisesRegex(style_ledger.LedgerError, "interrupted"):
                ledger.ticket_drop("1583")
        self.assertIn('"phase_finished"', events.read_text())
        self.assertEqual(self.released(calls), [])
        with self.ledger() as ledger:
            ledger.ticket_drop("1583")
        self.assertEqual(events.read_text().count('"phase_dropped"'), 1)
        self.assertEqual(self.released(calls), ["phase-1583"])

    def test_drop_releases_a_claim_without_a_work_row(self) -> None:
        self.sync()
        _ = self.assign_ticket("1583", self.sources[0])
        calls = self.fake_berth_release()
        with self.ledger() as ledger:
            ledger.record_berth_claim("1583", BERTH_CLAIMS["previous-claim"], self.unit)
            ledger.ticket_drop("1583")
            ledger.ticket_drop("1583")
        self.assertEqual(self.released(calls), ["previous-claim"])

    def check_ticket_drop(self) -> None:
        directory, events, calls = self.prepare_drop()
        run = directory.parent.parent
        with self.ledger() as ledger:
            with self.assertRaisesRegex(style_ledger.LedgerError, "waiting for integration"):
                ledger.ticket_drop("1583")
            self.assertEqual(ledger.ticket_get("1583")["state"], "dropped")
            self.assertEqual(recorder_state.read_open_phases(run), [])
            self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.ACTIVE)
            ledger.ticket_drop("1583")
            ledger.ticket_drop("1583")
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        self.assertEqual(self.released(calls), ["phase-1583", "phase-1583"])
        self.assertEqual(events.read_text().count('"phase_dropped"'), 1)

    def test_ticket_merge_releases_phase_and_director_claims(self) -> None:
        self.sync()
        owner = self.style_director()
        ledger = self.ledger()
        _ = self.enterContext(mock.patch.object(berth_board, "read_board", side_effect=read_berth_board))
        for ticket, path, claims in (("1583", self.sources[0], ("director", "phase-1583")),
                                     ("1589", self.sources[1], ("phase-1589",))):
            rule = self.assign_ticket(ticket, path)
            if len(claims) == 2:
                result = self.director_edit(owner, path, claims[0])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, ' { "systemMessage": "Native hook message" } \n')
                self.assertEqual(result.stderr, "")
            directory = self.phase_edit(owner, ticket, claims[-1], path)
            journal = self.fake_berth_release(directors=("director",))
            self.checkpoint_ticket(ticket, path, rule, directory)
            self.merge_ticket(ticket)
            self.assertEqual(ledger.ticket_get(ticket)["state"], "merged")
            self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        self.assertEqual(self.released(journal), ["phase-1583", "director", "phase-1589"])
        self.assertEqual(ledger.release_merged_reservations(), ())

    def test_director_hook_records_no_claim_without_an_assignment(self) -> None:
        self.sync()
        owner = self.style_director()
        result = self.director_edit(owner, self.sources[0], "no-ticket")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        with self.ledger() as ledger, closing(sqlite3.connect(ledger.database)) as connection:
            stored = connection.execute("SELECT 1 FROM sqlite_schema WHERE name='ticket_berth_claims'").fetchall()
        self.assertEqual(stored, [])

    def test_failed_phase_claim_record_does_not_hide_the_saved_phase_reference(self) -> None:
        self.sync()
        owner = self.style_director()
        path = self.sources[0]
        rule = self.assign_ticket("1583", path)
        with self.ledger() as ledger:
            ledger.record_berth_claim("1583", BERTH_CLAIMS["previous-claim"], self.unit)
            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                _ = connection.execute("CREATE TRIGGER broken_claim_record BEFORE INSERT ON ticket_berth_claims "
                                       + "BEGIN SELECT RAISE(ABORT,'test disk is full'); END")
        errors = io.StringIO()
        with mock.patch.object(sys, "stderr", errors):
            directory = self.phase_edit(owner, "1583", "saved-phase", path)
        self.assertIn("test disk is full", errors.getvalue())
        log = self.repo / ".git" / phase_reservation.LEDGER_DIRECTORY / "style-claim-errors.log"
        self.assertIn("test disk is full", log.read_text())

        calls = self.fake_berth_release(directors=("director",))
        self.checkpoint_ticket("1583", path, rule, directory)
        with (mock.patch.object(berth_board, "read_board", side_effect=read_berth_board),
              mock.patch.dict(os.environ, {work_name.SESSION_ENVIRONMENT: "another-work"})):
            self.merge_ticket("1583")
        self.assertEqual(self.released(calls), ["previous-claim", "saved-phase", "director"])
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())
        names = [cast(list[str | None], json.loads(line)) for line in calls.with_suffix(".names").read_text().splitlines()]
        self.assertIn([BERTH_CLAIMS["saved-phase"], work_name.read_work_name(directory)], names)

    def test_each_saved_claim_releases_under_its_own_work_name(self) -> None:
        self.sync()
        path = self.sources[0]
        rule = self.assign_ticket("1583", path)
        owner = self.style_director()
        _ = self.phase_edit(owner, "1583", "previous-claim", path, phase_id="6")
        directory = self.phase_edit(owner, "1583", "phase-1583", path)
        names = [work_name.legacy_work_name(owner.current_session, phase) for phase in ("7", "6")]
        calls = self.fake_berth_release(directors=("phase-1583", "previous-claim"))
        self.checkpoint_ticket("1583", path, rule, directory)
        with mock.patch.dict(os.environ, {work_name.SESSION_ENVIRONMENT: "another-work"}):
            self.merge_ticket("1583")
        self.assertEqual(self.released(calls), ["phase-1583", "previous-claim"])
        self.assertEqual(calls.with_suffix(".names").read_text().splitlines(),
                         [json.dumps([BERTH_CLAIMS[label], name])
                          for label, name in zip(("phase-1583", "previous-claim"), names, strict=True)])
        self.assertFalse((directory / phase_reservation.STATE_FILE).exists())

    def test_first_merge_preserves_a_director_claim_that_two_tickets_share(self) -> None:
        self.sync()
        owner = self.style_director()
        first, second = self.sources[:2]
        first_rule = self.assign_ticket("1583", first)
        result = self.director_edit(owner, first, "shared")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.checkpoint_ticket("1583", first, first_rule)
        second_rule = self.assign_ticket("1589", second)
        result = self.director_edit(owner, second, "shared")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.fake_berth_release(directors=("shared",))
        with mock.patch.object(berth_board, "read_board", side_effect=read_berth_board) as board:
            self.merge_ticket("1583")
            self.assertEqual(self.released(calls), [])
            board.assert_not_called()
            self.checkpoint_ticket("1589", second, second_rule)
            self.merge_ticket("1589")
        self.assertEqual(self.released(calls), ["shared"])

    def test_idle_holder_releases_an_unmapped_claim(self) -> None:
        self.sync()
        owner = self.style_director()
        path = self.sources[0]
        rule = self.assign_ticket("1583", path)
        result = self.director_edit(owner, path, "left-unmapped", mapped=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(phase_reservation.session_reservation(self.unit, owner.current_session))
        calls = self.fake_berth_release(directors=("left-unmapped",))
        self.checkpoint_ticket("1583", path, rule)
        with mock.patch.object(berth_board, "read_board", side_effect=read_berth_board):
            self.merge_ticket("1583")
        self.assertEqual(self.released(calls), ["left-unmapped"])

    def test_merge_releases_the_recorded_holder_after_it_switches_branches(self) -> None:
        self.sync()
        owner = self.style_director()
        path = self.sources[0]
        rule = self.assign_ticket("1583", path)
        result = self.director_edit(owner, path, "left-unmapped", mapped=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.fake_berth_release(directors=("left-unmapped",))
        self.checkpoint_ticket("1583", path, rule)
        _ = self.git("checkout", "-qb", "other-branch", cwd=self.unit)
        with (mock.patch.object(berth_board, "read_board", side_effect=read_berth_board),
              mock.patch.object(style_ledger.Ledger, "_legacy_berth_worktree", side_effect=AssertionError("read staff"))):
            self.merge_ticket("1583")
        self.assertEqual(self.released(calls), ["left-unmapped"])

    def test_merge_reports_lookup_failures_as_pending(self) -> None:
        self.sync()
        calls = self.fake_berth_release(directors=("director",))
        path = self.sources[0]
        rule = self.assign_ticket("1583", path)
        self.checkpoint_ticket("1583", path, rule)
        with self.ledger() as ledger:
            with mock.patch.object(ledger, "_holder_has_live_ticket",
                                   side_effect=sqlite3.OperationalError("holder records are unreadable")):
                with self.assertRaisesRegex(sqlite3.OperationalError, "holder records are unreadable"):
                    _ = ledger.ticket_merge("1583")
            self.assertEqual(ledger.ticket_get("1583")["state"], "checkpointed")
            failures = (
                (mock.patch.object(berth_board, "read_board",
                                   return_value=berth_board.BoardUnavailable("board is unreadable")), "board is unreadable"),
                (mock.patch.object(ledger, "git_common_directory",
                                   side_effect=style_ledger.GitReadFailed(("git", "rev-parse"), 1, "Git is unreadable")),
                 "git rev-parse failed (exit 1)"),
            )
            for ticket, (failure, reason) in zip(("1583", "1589"), failures, strict=True):
                if ticket != "1583":
                    rule = self.assign_ticket(ticket, path)
                    self.checkpoint_ticket(ticket, path, rule)
                with self.subTest(reason=reason), failure:
                    result = ledger.ticket_merge(ticket)
                    assert isinstance(result, style_ledger.MergedWithPendingHolderRelease), result
                    self.assertIn(reason, result.line)
                    self.assertEqual(ledger.ticket_get(ticket)["state"], "merged")
            with mock.patch.object(berth_board, "read_board", side_effect=AssertionError("read the holder board")):
                self.assertEqual(ledger.retry_merged_berth_releases(), ())
            self.assertEqual(self.released(calls), [])
        rule = self.assign_ticket("1603", path)
        self.checkpoint_ticket("1603", path, rule)
        with mock.patch.object(berth_board, "read_board", side_effect=read_berth_board):
            self.merge_ticket("1603")
        self.assertEqual(self.released(calls), ["director"])

    def test_saved_holder_release_yields_to_a_new_assignment(self) -> None:
        self.sync()
        first, second = self.sources[:2]
        rule = self.assign_ticket("1583", first)
        self.checkpoint_ticket("1583", first, rule)
        calls = self.fake_berth_release(retry="shared", directors=("shared",))
        with self.ledger() as ledger:
            with mock.patch.object(berth_board, "read_board", side_effect=read_berth_board):
                self.assertEqual(ledger.ticket_merge("1583"), ())
            self.assertRegex("\n".join(ledger.retry_merged_berth_releases()), "waiting for integration")
            _ = self.assign_ticket("1589", second)
            self.assertEqual(ledger.release_merged_reservations(), ())
            self.assertEqual(self.released(calls), ["shared"])
            self.assertEqual(ledger.ticket_get("1589")["state"], "assigned")
            with closing(sqlite3.connect(ledger.database)) as connection:
                self.assertEqual(connection.execute("SELECT reservation FROM ticket_berth_releases").fetchall(), [])

    def test_merge_reports_a_pending_phase_without_a_claim_id(self) -> None:
        self.sync()
        path = self.sources[0]
        rule = self.assign_ticket("1583", path)
        directory = self.phase_edit(self.style_director(), "1583", "phase-1583", path)
        calls = self.fake_berth_release(directors=("phase-1583",))
        self.checkpoint_ticket("1583", path, rule, directory)
        state = phase_reservation.read_state(directory)
        pending = cast(dict[str, object], state[phase_reservation.PENDING_FIELD])
        del pending["reservation_id"]
        _ = (directory / phase_reservation.STATE_FILE).write_text(json.dumps(state))
        with self.ledger() as ledger, mock.patch.object(berth_board, "read_board", side_effect=read_berth_board):
            result = ledger.ticket_merge("1583")
            self.assertIsInstance(result, style_ledger.HeldReservationRelease)
            assert isinstance(result, style_ledger.HeldReservationRelease)
            self.assertTrue(result.still_held)
            self.assertIn("the pending phase record has no reservation_id", result.line)
            self.assertEqual(ledger.ticket_get("1583")["state"], "checkpointed")
            self.assertEqual(ledger.release_merged_reservations(), ())
        self.assertEqual(self.released(calls), [])

    def test_merge_validates_all_required_fields_in_a_pending_phase_record(self) -> None:
        self.sync()
        path = self.sources[0]
        rule = self.assign_ticket("1583", path)
        directory = self.phase_edit(self.style_director(), "1583", "phase-1583", path)
        calls = self.fake_berth_release(directors=("phase-1583",))
        self.checkpoint_ticket("1583", path, rule, directory)
        state = phase_reservation.read_state(directory)
        field = phase_reservation.PENDING_FIELD
        pending = cast(dict[str, object], state[field])
        with self.ledger() as ledger:
            for key in ("kind", field, "reservation_id", "coordination_run_id", "phase", "phase_start_head",
                        "checkpoint_commit", phase_reservation.HELD_FOR_TICKET, phase_reservation.WORKTREE):
                for missing in (True, False):
                    with self.subTest(key=key, missing=missing):
                        record = {**state, field: dict(pending)}
                        fields = record if key in ("kind", field) else cast(dict[str, object], record[field])
                        if missing:
                            del fields[key]
                        else:
                            fields[key] = 123
                        _ = (directory / phase_reservation.STATE_FILE).write_text(json.dumps(record))
                        result = ledger.ticket_merge("1583")
                        self.assertIsInstance(result, style_ledger.HeldReservationRelease)
                        assert isinstance(result, style_ledger.HeldReservationRelease)
                        self.assertTrue(result.still_held)
                        self.assertIn(key, result.line)
                        self.assertEqual(ledger.ticket_get("1583")["state"], "checkpointed")
                        with self.assertRaisesRegex(phase_reservation.StateRefused, key):
                            _ = phase_reservation.release_held(directory, "1583", self.tip)
            self.assertEqual(ledger.release_merged_reservations(), ())
            self.assertEqual(self.released(calls), [])
        _ = (directory / phase_reservation.STATE_FILE).write_text(json.dumps(state))
        with mock.patch.object(berth_board, "read_board", side_effect=read_berth_board):
            self.merge_ticket("1583")
        self.assertEqual(self.released(calls), ["phase-1583"])

    def test_invalid_phase_record_does_not_block_another_worktree(self) -> None:
        self.sync()
        first, second = self.sources[:2]
        rule = self.assign_ticket("1583", first)
        directory = self.phase_edit(self.style_director(), "1583", "phase-1583", first)
        calls = self.fake_berth_release(directors=("phase-1583",))
        self.checkpoint_ticket("1583", first, rule, directory)
        _ = (directory / phase_reservation.STATE_FILE).write_text("{")
        _ = self.modules_unit()
        modules = self.root / "modules"
        _ = self.git("merge", "-q", "--ff-only", "style/main", cwd=modules)
        rule = self.assign_ticket("1589", second, unit="modules")
        self.checkpoint_ticket("1589", second, rule, worktree=modules)
        with self.ledger() as ledger, mock.patch.object(berth_board, "read_board", side_effect=read_berth_board) as board:
            changes = ledger.reconcile("main", "style/main")
            board.assert_called_once_with(self.repo)
            self.assertTrue(any(line.startswith("ticket 1583: berth holder release stays pending:") for line in changes))
            self.assertIn("ticket 1589: checkpointed -> merged", changes)
            self.assertEqual(ledger.ticket_get("1583")["state"], "checkpointed")
            self.assertEqual(ledger.ticket_get("1589")["state"], "merged")
        self.assertEqual(self.released(calls), [])

    def checkpoint_phase_in_names_worktree(self, *, attach_record: bool = True) -> Path:
        self.sync()
        first, second = self.sources[:2]
        _ = self.modules_unit()
        modules = self.root / "modules"
        rule = self.assign_ticket("1583", first, unit="modules")
        self.checkpoint_ticket("1583", first, rule, worktree=modules)
        directory = phase_reservation.phase_directory(self.root / "ticket-run-1583", "7")
        _ = phase_reservation.enroll(directory, "7", "board_ready")
        self.assertTrue(phase_reservation.record_active(
            directory, phase_reservation.Acquisition(BERTH_CLAIMS["phase-1583"], "run", self.tip)))
        phase_reservation.committed(directory, self.tip, "1583", self.unit)
        if attach_record:
            with self.ledger() as ledger:
                ledger.ticket_checkpoint("1583", self.tip, str(directory.parent.parent), directory.name)
                with closing(sqlite3.connect(ledger.database)) as connection:
                    table = cast(tuple[int] | None, connection.execute(
                        "SELECT 1 FROM sqlite_schema WHERE name='ticket_berth_claims'").fetchone())
                self.assertIsNone(table)
        _ = self.git("merge", "-q", "--ff-only", "style/main", cwd=self.unit)
        rule = self.assign_ticket("1589", second)
        self.checkpoint_ticket("1589", second, rule)
        return directory

    def test_holder_release_keeps_a_live_phase_claim_in_another_worktree(self) -> None:
        directory = self.checkpoint_phase_in_names_worktree()
        calls = self.fake_berth_release(directors=("phase-1583", "director"))
        with self.ledger() as ledger, mock.patch.object(berth_board, "read_board", side_effect=read_berth_board):
            self.merge_ticket("1589")
            self.assertEqual(ledger.ticket_get("1589")["state"], "merged")
            self.assertEqual(ledger.ticket_get("1583")["state"], "checkpointed")
            self.assertEqual(phase_reservation.saved_ticket_claim(directory, "1583"), BERTH_CLAIMS["phase-1583"])
        self.assertEqual(self.released(calls), ["director"])

    def test_holder_release_preserves_a_claim_during_checkpoint_publication(self) -> None:
        self.sync()
        first, second = self.sources[:2]
        _ = self.modules_unit()
        modules = self.root / "modules"
        rule = self.assign_ticket("1583", first, unit="modules")
        parent = self.git("rev-parse", "HEAD", cwd=modules)
        _ = (modules / first).write_text("pub fn checkpoint_1583() {}\n")
        _ = self.git("add", "--", first, cwd=modules)
        _ = self.git("commit", "-qm", "Prepare ticket 1583", cwd=modules)
        candidate = self.git("rev-parse", "HEAD", cwd=modules)
        self.record(rule, first, candidate, ticket="1583")
        session = self.root / "ticket-run-1583"
        directory = phase_reservation.phase_directory(session, "7")
        _ = phase_reservation.enroll(directory, "7", "board_ready")
        self.assertTrue(phase_reservation.record_active(
            directory, phase_reservation.Acquisition(BERTH_CLAIMS["phase-1583"], "run", parent)))
        calls = self.fake_berth_release(directors=("phase-1583", "director"))
        with self.ledger() as ledger, mock.patch.object(berth_board, "read_board", side_effect=read_berth_board):
            ticket = ledger.ticket_get("1583")
            publication = style_ledger.PendingPublication(
                "1583", ticket["branch"], parent, candidate, (first,), str(session), "7")
            ledger.prepare_publication("1583", publication, ticket, ledger.open_ticket_reservation(ticket))
            self.assertEqual(phase_reservation.saved_ticket_claim(directory, "1583", publishing=True), BERTH_CLAIMS["phase-1583"])
            phase_reservation.committed(directory, candidate, "1583", self.unit)
            rule = self.assign_ticket("1589", second)
            self.checkpoint_ticket("1589", second, rule)
            self.merge_ticket("1589")
            self.assertEqual(ledger.ticket_get("1583")["state"], "assigned")
            self.assertEqual(ledger.pending_publication(ticket["branch"]), publication)
            self.assertEqual(ledger.ticket_get("1589")["state"], "merged")
            self.assertEqual(phase_reservation.saved_ticket_claim(directory, "1583"), BERTH_CLAIMS["phase-1583"])
        self.assertEqual(self.released(calls), ["director"])

    def test_unreadable_live_phase_record_defers_holder_releases_without_blocking_merge(self) -> None:
        directory = self.checkpoint_phase_in_names_worktree()
        _ = (directory / phase_reservation.STATE_FILE).write_text("{")
        calls = self.fake_berth_release(directors=("phase-1583", "director"))
        with self.ledger() as ledger, mock.patch.object(berth_board, "read_board", side_effect=read_berth_board):
            changes = ledger.reconcile("main", "style/main")
            self.assertIn("ticket 1589: checkpointed -> merged", changes)
            self.assertTrue(any(line.startswith("ticket 1589: holder releases stay pending: ticket 1583:") for line in changes))
            self.assertEqual(ledger.ticket_get("1589")["state"], "merged")
            self.assertEqual(ledger.ticket_get("1583")["state"], "checkpointed")
            self.assertTrue(any(release.still_held and "ticket 1583:" in release.line
                                for release in ledger.release_merged_reservations()))
        self.assertEqual(self.released(calls), [])

    def test_holder_candidates_survive_merge_and_retry_after_a_peer_record_is_repaired(self) -> None:
        directory = self.checkpoint_phase_in_names_worktree()
        path = directory / phase_reservation.STATE_FILE
        original = path.read_text()
        _ = path.write_text("{")
        calls = self.fake_berth_release(retry="director", directors=("phase-1583", "director"))
        with mock.patch.object(berth_board, "read_board", side_effect=read_berth_board):
            errors = io.StringIO()
            with redirect_stderr(errors):
                self.merge_ticket("1589")
            self.assertIn("holder releases stay pending", errors.getvalue())
        self.assertEqual(self.released(calls), [])
        _ = self.fake_berth_release(retry="director", directors=("phase-1583", "director", "post-merge"))
        with mock.patch.object(berth_board, "read_board", side_effect=AssertionError("read the holder board")):
            with self.ledger() as ledger:
                self.assertEqual(ledger.ticket_get("1589")["state"], "merged")
                self.assertRegex("\n".join(ledger.retry_merged_berth_releases()), "ticket 1583:")
            _ = path.write_text(original)
            errors = io.StringIO()
            with redirect_stderr(errors):
                self.merge_ticket("1589")
            self.assertIn(f"reservation {BERTH_CLAIMS['director']} stays held: waiting for integration", errors.getvalue())
            self.assertEqual(self.released(calls), ["director"])
            with style_ledger.refill_lock(self.repo), self.ledger() as ledger:
                self.assertEqual(ledger.release_merged_reservations(), ())
                self.assertEqual(ledger.ticket_get("1583")["state"], "checkpointed")
        self.assertEqual(self.released(calls), ["director", "director"])
        self.assertEqual(phase_reservation.saved_ticket_claim(directory, "1583"), BERTH_CLAIMS["phase-1583"])

    def test_deep_phase_record_defers_merge_and_holder_retry(self) -> None:
        directory = self.checkpoint_phase_in_names_worktree()
        nested_record = "[" * 10_000 + "]" * 10_000
        _ = (directory / phase_reservation.STATE_FILE).write_text(nested_record)
        calls = self.fake_berth_release(directors=("phase-1583", "director"))

        def decode(value: str) -> object:
            if value == nested_record:
                raise RecursionError("phase record nesting exceeds the decoder limit")
            return cast(object, json.loads(value))

        decoder = mock.Mock(wraps=json, loads=decode)
        with (self.ledger() as ledger,
              mock.patch.object(berth_board, "read_board", side_effect=read_berth_board),
              mock.patch.object(phase_reservation, "json", decoder)):
            with self.assertRaisesRegex(phase_reservation.StateRefused, "phase reservation record is unreadable"):
                _ = phase_reservation.release_held(directory, "1583", self.tip)
            changes = ledger.reconcile("main", "style/main")
            self.assertIn("ticket 1589: checkpointed -> merged", changes)
            self.assertTrue(any(line.startswith("ticket 1583: berth holder release stays pending:") for line in changes))
            self.assertEqual(ledger.ticket_get("1583")["state"], "checkpointed")
            self.assertRegex("\n".join(ledger.retry_merged_berth_releases()), "ticket 1583:.*phase reservation record is unreadable")
        self.assertEqual(self.released(calls), [])

    def test_saved_holder_release_rechecks_a_new_phase_reference(self) -> None:
        directory = self.checkpoint_phase_in_names_worktree(attach_record=False)
        calls = self.fake_berth_release(directors=("phase-1583",))
        with self.ledger() as ledger, mock.patch.object(berth_board, "read_board", side_effect=read_berth_board):
            self.assertEqual(ledger.ticket_merge("1589"), ())
            with closing(sqlite3.connect(ledger.database)) as connection:
                saved = cast(list[tuple[str]], connection.execute("SELECT reservation FROM ticket_berth_releases").fetchall())
            self.assertEqual(saved, [(BERTH_CLAIMS["phase-1583"],)])
            checkpoint = ledger.ticket_get("1583")["checkpoint"]
            ledger.ticket_checkpoint("1583", checkpoint, str(directory.parent.parent), directory.name)
            output = io.StringIO()
            with (mock.patch.object(sys, "argv", ["style_ledger.py", "ticket", "merge", "--repo", str(self.repo), "--id", "1589"]),
                  redirect_stdout(output)):
                style_ledger.main()
                style_ledger.main()
            self.assertEqual(output.getvalue().count(f"only a phase can release reservation {BERTH_CLAIMS['phase-1583']}"), 1)
        self.assertEqual(self.released(calls), [])

    def test_holder_retry_preserves_a_merged_tickets_phase_after_phase_release_refuses(self) -> None:
        directory = self.checkpoint_phase_in_names_worktree()
        path = self.sources[2]
        types = self.root / "types"
        _ = self.git("worktree", "add", "-q", "-b", "demo-style-types", str(types), "style/main")
        rule = self.rule("berth-claim-1590")
        with self.ledger() as ledger:
            ledger.ticket_add("1590", ticket_owner_id("types"), "read", "types", "crates/beta", [path], [rule])
            ledger.ticket_assign("1590", "demo-style-types")
            _ = ledger.ticket_base("1590")
        self.checkpoint_ticket("1590", path, rule, worktree=types)
        run = self.root / "ticket-run-1590"
        peer = phase_reservation.phase_directory(run, "7")
        _ = phase_reservation.enroll(peer, "7", "board_ready")
        peer_record = peer / phase_reservation.STATE_FILE
        original = peer_record.read_text()
        _ = peer_record.write_text("{")
        calls = self.fake_berth_release(directors=("phase-1583", "director", "unlinked-phase"))
        with self.ledger() as ledger, mock.patch.object(berth_board, "read_board", side_effect=read_berth_board):
            ledger.ticket_checkpoint("1590", self.tip, str(run), "7")
            self.assertIsInstance(ledger.ticket_merge("1589"), style_ledger.MergedWithPendingHolderRelease)
            with closing(sqlite3.connect(ledger.database)) as connection:
                candidates = cast(list[tuple[str]], connection.execute(
                    "SELECT reservation FROM ticket_berth_releases ORDER BY reservation").fetchall())
            self.assertEqual(candidates, [(BERTH_CLAIMS[label],) for label in ("director", "phase-1583", "unlinked-phase")])
            self.assertEqual(ledger.ticket_merge("1583"), ())
            self.assertEqual(ledger.ticket_get("1583")["state"], "merged")
            releases = ledger.release_merged_reservations("1583")
            self.assertTrue(any(release.still_held and "not checkpoint" in release.line for release in releases))
            self.assertEqual(self.released(calls), [])

        _ = peer_record.write_text(original)
        runs = self.root / "runs"
        active = phase_reservation.phase_directory(runs / "another-run", "7")
        _ = phase_reservation.enroll(active, "7", "board_ready")
        _ = (active / phase_reservation.WORKTREE_FILE).write_text(str(self.unit) + "\n")
        self.assertTrue(phase_reservation.record_active(
            active, phase_reservation.Acquisition(BERTH_CLAIMS["unlinked-phase"], "run", self.tip)))
        with (self.ledger() as ledger,
              mock.patch.object(unit_runs, "run_roots", return_value=(runs,)),
              mock.patch.object(berth_board, "read_board", side_effect=AssertionError("read the holder board"))):
            releases = ledger.release_merged_reservations()
            self.assertTrue(any(release.still_held and "not checkpoint" in release.line for release in releases))
            self.assertEqual(self.released(calls), ["director"])
            self.assertEqual(phase_reservation.saved_ticket_claim(directory, "1583"), BERTH_CLAIMS["phase-1583"])
            self.assertEqual(phase_reservation.read_state(active)["kind"], phase_reservation.ACTIVE)

    def test_holder_release_stays_pending_when_a_run_root_is_unreadable(self) -> None:
        self.sync()
        path = self.sources[0]
        rule = self.assign_ticket("1583", path)
        self.checkpoint_ticket("1583", path, rule)
        runs = self.root / "runs"
        directory = phase_reservation.phase_directory(runs / "unlinked", "7")
        _ = phase_reservation.enroll(directory, "7", "board_ready")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.unit))
        self.assertTrue(phase_reservation.record_active(
            directory, phase_reservation.Acquisition(BERTH_CLAIMS["unlinked-phase"], "run", self.tip)))
        calls = self.fake_berth_release(directors=("unlinked-phase", "director"))
        iterdir = Path.iterdir

        def read_directory(folder: Path) -> Iterator[Path]:
            if folder == runs:
                raise PermissionError(f"cannot read {folder}")
            return iterdir(folder)

        with (self.ledger() as ledger,
              mock.patch.object(unit_runs, "run_roots", return_value=(runs,)),
              mock.patch.object(berth_board, "read_board", side_effect=read_berth_board)):
            with mock.patch.object(Path, "iterdir", read_directory):
                self.assertIsInstance(ledger.ticket_merge("1583"), style_ledger.MergedWithPendingHolderRelease)
                self.assertRegex("\n".join(ledger.retry_merged_berth_releases()), "cannot read.*runs")
                self.assertEqual(self.released(calls), [])
            self.assertEqual(ledger.retry_merged_berth_releases(), ())
            self.assertEqual(self.released(calls), ["director"])

    def test_holder_release_stays_pending_for_bad_or_conflicting_phase_fields(self) -> None:
        original = self.checkpoint_phase_in_names_worktree(attach_record=False)
        runs = self.root / "runs"
        runs.mkdir()
        run = original.parent.parent.rename(runs / "unlinked")
        directory = phase_reservation.phase_directory(run, "7")
        state = phase_reservation.read_state(directory)
        pending = cast(dict[str, object], state[phase_reservation.PENDING_FIELD])
        record = directory / phase_reservation.STATE_FILE
        override = directory / phase_reservation.WORKTREE_FILE
        _ = override.write_text(str(self.root / "modules"))
        _ = record.write_text(json.dumps({**state, phase_reservation.PENDING_FIELD: {**pending, "checkpoint_commit": 1}}))
        calls = self.fake_berth_release(directors=("phase-1583", "director"))
        with (self.ledger() as ledger,
              mock.patch.object(unit_runs, "run_roots", return_value=(runs,)),
              mock.patch.object(berth_board, "read_board", side_effect=read_berth_board)):
            self.assertIsInstance(ledger.ticket_merge("1589"), style_ledger.MergedWithPendingHolderRelease)
            self.assertRegex("\n".join(ledger.retry_merged_berth_releases()), "invalid checkpoint_commit")
            _ = record.write_text(json.dumps(state))
            self.assertRegex("\n".join(ledger.retry_merged_berth_releases()), "but the checkout names")
            _ = record.write_text(json.dumps({**state, phase_reservation.PENDING_FIELD:
                                            {**pending, phase_reservation.WORKTREE: str(self.root / "modules")}}))
            self.assertRegex("\n".join(ledger.retry_merged_berth_releases()), f"disagree about the holder of {BERTH_CLAIMS['phase-1583']}")
            self.assertEqual(self.released(calls), [])
            _ = record.write_text(json.dumps(state))
            _ = override.write_text(str(self.unit))
            self.assertEqual(ledger.retry_merged_berth_releases(), ())
            self.assertEqual(self.released(calls), ["director"])

    def test_holder_retry_keeps_the_claim_when_a_legacy_record_moves(self) -> None:
        self.sync()
        path = self.sources[0]
        rule = self.assign_ticket("1583", path)
        self.checkpoint_ticket("1583", path, rule)
        calls = self.fake_berth_release(directors=("unlinked-phase",))
        runs = self.root / "runs"
        run = runs / "unlinked"
        run.mkdir(parents=True)
        directory = phase_reservation.phase_directory(run, "7")
        legacy = run / phase_reservation.STATE_FILE
        target = directory / phase_reservation.STATE_FILE
        read_text = Path.read_text

        def read_after_move(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            if path == legacy:
                directory.mkdir(parents=True)
                _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.unit))
                _ = legacy.rename(target)
            return read_text(path, encoding, errors)

        with (self.ledger() as ledger, mock.patch.object(unit_runs, "run_roots", return_value=(runs,)),
              mock.patch.object(berth_board, "read_board", side_effect=read_berth_board)):
            self.assertEqual(ledger.ticket_merge("1583"), ())
            _ = phase_reservation.enroll(run, "7", "board_ready")
            self.assertTrue(phase_reservation.record_active(
                run, phase_reservation.Acquisition(BERTH_CLAIMS["unlinked-phase"], "run", self.tip)))
            with mock.patch.object(Path, "read_text", read_after_move):
                self.assertRegex("\n".join(ledger.retry_merged_berth_releases()), "phase directory list changed")
            self.assertTrue(target.is_file())
            self.assertEqual(self.released(calls), [])
            self.assertEqual(ledger.retry_merged_berth_releases(), ())
            self.assertEqual(self.released(calls), [])

    def test_holder_release_stays_pending_for_invalid_claim_ids(self) -> None:
        self.sync()
        _ = self.modules_unit()
        first, second = self.sources[:2]
        _ = self.assign_ticket("1583", first, unit="modules")
        rule = self.assign_ticket("1589", second)
        self.checkpoint_ticket("1589", second, rule)
        calls = self.fake_berth_release(directors=("director", "live-ticket"))
        claim = BERTH_CLAIMS["live-ticket"]
        with (self.ledger() as ledger, closing(sqlite3.connect(ledger.database)) as connection,
              mock.patch.object(berth_board, "read_board", side_effect=read_berth_board)):
            ledger.record_berth_claim("1583", claim, self.unit)
            queries: list[str] = []
            db = cast(sqlite3.Connection, getattr(ledger, "_connection"))
            db.set_trace_callback(queries.append)
            for value in (claim.encode(), "", "unrelated", "01900a1b-0000-4000-8000-000000000001",
                          "01900a1b-0000-7000-0000-000000000001"):
                with self.subTest(value=value):
                    with connection:
                        _ = connection.execute("UPDATE ticket_berth_claims SET reservation=? WHERE ticket='1583'", (value,))
                    if isinstance(value, bytes):
                        self.assertIsInstance(ledger.ticket_merge("1589"), style_ledger.MergedWithPendingHolderRelease)
                    queries.clear()
                    errors = "\n".join(ledger.retry_merged_berth_releases())
                    self.assertIn(f"saved ticket claim: invalid Berth claim ID {value!r}", errors)
                    rust = style_config.ticket_source() is style_config.ReaderSource.RUST
                    self.assertEqual(any("decide-claim-exact" in sql for sql in queries), rust)
                    self.assertEqual(self.released(calls), [])
            db.set_trace_callback(None)
            self.assertEqual(ledger.ticket_get("1583")["state"], "assigned")
            with connection:
                _ = connection.execute("UPDATE ticket_berth_claims SET reservation=? WHERE ticket='1583'", (claim,))
            self.assertEqual(ledger.retry_merged_berth_releases(), ())
            self.assertEqual(self.released(calls), ["director"])

    def merge_with_removed_phase_checkout(self, *, released: bool,
                                          missing_staff_checkout: bool = False) -> tuple[Path, Path, Path, str]:
        self.sync()
        source = self.sources[0]
        rule = self.assign_ticket("2020", source)
        self.checkpoint_ticket("2020", source, rule)
        owner = self.style_director()
        run = self.root / "runs" / "own"
        directory = phase_reservation.phase_directory(run, "berth-2783f")
        _ = phase_reservation.enroll(directory, directory.name, "board_ready")
        _ = (run / unit_runs.STATE_FILE).write_text(json.dumps({unit_runs.OWNER_FIELD: owner.id}))
        _ = staff.set_run(owner.id, staff.OpenRun(run))
        if missing_staff_checkout:
            missing = staff.PresentWorktree(staff.worktree_machine(owner), self.root / "missing-staff-checkout")
            _ = staff.set_worktree(owner.id, missing, expected=owner.worktree)
        checkout = self.root / "removed-checkout"
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(checkout))
        self.assertTrue(phase_reservation.record_active(
            directory, phase_reservation.Acquisition(BERTH_CLAIMS["unlinked-phase"], "own-run", self.tip)))
        calls = self.fake_berth_release(settled="unlinked-phase" if released else "", directors=("director",))
        errors = io.StringIO()
        with (mock.patch.object(unit_runs, "run_roots", return_value=(run.parent,)),
              mock.patch.object(berth_board, "read_board", side_effect=read_berth_board), redirect_stderr(errors)):
            self.merge_ticket("2020")
        with self.ledger() as ledger:
            self.assertEqual(ledger.ticket_get("2020")["state"], "merged")
        return directory / phase_reservation.STATE_FILE, checkout, calls, errors.getvalue()

    def test_merge_skips_a_removed_own_checkout_after_berth_release(self) -> None:
        record, checkout, calls, errors = self.merge_with_removed_phase_checkout(released=True)
        skipped = f"style_ledger: skipped missing holder checkout {str(checkout)!r} from record {str(record)!r}"
        self.assertEqual(errors.splitlines().count(skipped), 1, errors)
        self.assertEqual(self.released(calls), ["director"])

    def test_merge_checks_a_released_claim_when_the_staff_checkout_is_missing(self) -> None:
        _, _, calls, errors = self.merge_with_removed_phase_checkout(released=True, missing_staff_checkout=True)
        self.assertEqual(self.released(calls), ["director"], errors)

    def test_merge_defers_holder_release_for_a_removed_own_checkout_with_an_active_claim(self) -> None:
        record, checkout, calls, errors = self.merge_with_removed_phase_checkout(released=False)
        self.assertIn("holder releases stay pending", errors)
        self.assertIn(str(record), errors)
        self.assertIn(str(checkout), errors)
        self.assertEqual(self.released(calls), [])

    def test_stale_holder_in_another_run_does_not_stop_merge_or_refill(self) -> None:
        self.sync()
        first, second = self.sources[:2]
        rule = self.assign_ticket("1583", first)
        self.checkpoint_ticket("1583", first, rule)
        calls = self.fake_berth_release(retry="director", directors=("director", "shared"), retry_attempts=2)
        runs = self.root / "runs"
        directory = phase_reservation.phase_directory(runs / "peer", "12")
        checkout = self.root / "removed-checkout"
        record = directory / phase_reservation.STATE_FILE
        _ = phase_reservation.enroll(directory, "12", "board_ready")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(checkout))
        self.assertTrue(phase_reservation.record_active(
            directory, phase_reservation.Acquisition(BERTH_CLAIMS["unlinked-phase"], "peer-run", self.tip)))
        skipped = f"style_ledger: skipped missing holder checkout {str(checkout)!r} from record {str(record)!r}"
        errors = io.StringIO()
        with self.ledger() as ledger, mock.patch.object(unit_runs, "run_roots", return_value=(runs,)):
            with mock.patch.object(berth_board, "read_board", side_effect=read_berth_board), redirect_stderr(errors):
                self.merge_ticket("1583")
            self.assertEqual(errors.getvalue().splitlines().count(skipped), 1)
            self.assertIn("waiting for integration", errors.getvalue())
            self.assertEqual(ledger.ticket_get("1583")["state"], "merged")
            self.assertEqual(self.released(calls), ["director", "shared"])

            ledger.ticket_add("1589", ticket_owner_id("names"), "read", "names", "crates/alpha", [second], [rule])
            with mock.patch.object(berth_board, "read_board", return_value=self.board(first)):
                code, output, refill_errors = self.run_next()
            self.assertEqual(code, 0, output + refill_errors)
            self.assertIn(skipped, refill_errors.splitlines())
            self.assertIn("waiting for integration", refill_errors)
            self.assertEqual(ledger.ticket_get("1589")["state"], "assigned")
            self.assertEqual(self.released(calls), ["director", "shared", "director"])
            with closing(sqlite3.connect(ledger.database)) as connection:
                self.assertEqual(connection.execute("SELECT reservation FROM ticket_berth_releases").fetchall(),
                                 [(BERTH_CLAIMS["director"],)])
        self.assertTrue(record.is_file())

    def test_holder_run_with_a_retired_owner_does_not_stop_the_release(self) -> None:
        self.sync()
        path = self.sources[0]
        rule = self.assign_ticket("1583", path)
        self.checkpoint_ticket("1583", path, rule)
        calls = self.fake_berth_release(directors=("director",))
        runs = self.root / "runs"
        run = runs / "retired"
        directory = phase_reservation.phase_directory(run, "4")
        record = directory / phase_reservation.STATE_FILE
        _ = phase_reservation.enroll(directory, "4", "board_ready")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.unit))
        self.assertTrue(phase_reservation.record_active(
            directory, phase_reservation.Acquisition(BERTH_CLAIMS["unlinked-phase"], "retired-run", self.tip)))
        retired = "fc0ab8f8-54e4-4c8e-9eed-89b6be9766d0"
        _ = (run / unit_runs.STATE_FILE).write_text(json.dumps({unit_runs.OWNER_FIELD: retired}))
        skipped = (f"style_ledger: skipped holder run {str(run.resolve())!r} with no staff owner {retired} "
                   f"from record {str(record)!r}")
        errors = io.StringIO()
        with (self.ledger() as ledger, mock.patch.object(unit_runs, "run_roots", return_value=(runs,)),
              mock.patch.object(berth_board, "read_board", side_effect=read_berth_board), redirect_stderr(errors)):
            self.merge_ticket("1583")
            self.assertEqual(ledger.ticket_get("1583")["state"], "merged")
        self.assertEqual(errors.getvalue().splitlines().count(skipped), 1, errors.getvalue())
        self.assertEqual(self.released(calls), ["director"])

    def test_removed_checkout_on_the_board_does_not_stop_the_release(self) -> None:
        self.sync()
        path = self.sources[0]
        rule = self.assign_ticket("1583", path)
        self.checkpoint_ticket("1583", path, rule)
        removed = self.root / "removed-checkout"
        calls = self.fake_berth_release(directors=("director",), foreign_root=removed)
        skipped = f"style_ledger: skipped missing holder checkout {str(removed)!r} from Berth claim {BERTH_CLAIMS['foreign']}"
        runs = self.root / "runs"
        runs.mkdir()
        errors = io.StringIO()
        with (self.ledger() as ledger, mock.patch.object(unit_runs, "run_roots", return_value=(runs,)),
              mock.patch.object(berth_board, "read_board", side_effect=read_berth_board), redirect_stderr(errors)):
            self.merge_ticket("1583")
            self.assertEqual(ledger.ticket_get("1583")["state"], "merged")
        self.assertEqual(errors.getvalue().splitlines().count(skipped), 1)
        self.assertEqual(self.released(calls), ["director"])

    def test_missing_peer_checkout_defers_release_and_allows_independent_merge(self) -> None:
        self.sync()
        _ = self.modules_unit()
        first, second = self.sources[:2]
        _ = self.assign_ticket("1583", first, unit="modules")
        rule = self.assign_ticket("1589", second)
        self.checkpoint_ticket("1589", second, rule)
        calls = self.fake_berth_release(directors=("director",))
        modules = self.root / "modules"
        moved = modules.rename(self.root / "moved-modules")
        with self.ledger() as ledger:
            with mock.patch.object(berth_board, "read_board", side_effect=read_berth_board):
                self.assertIsInstance(ledger.ticket_merge("1589"), style_ledger.MergedWithPendingHolderRelease)
            self.assertEqual(ledger.ticket_get("1589")["state"], "merged")
            self.assertEqual(ledger.ticket_get("1583")["state"], "assigned")
            with mock.patch.object(berth_board, "read_board", side_effect=AssertionError("read the holder board")):
                self.assertRegex("\n".join(ledger.retry_merged_berth_releases()), "peer .*modules")
                self.assertEqual(self.released(calls), [])
                _ = moved.rename(modules)
                self.assertEqual(ledger.retry_merged_berth_releases(), ())
                self.assertEqual(self.released(calls), ["director"])

    def test_reconcile_continues_after_a_pending_release(self) -> None:
        self.sync()
        first, second = self.sources[:2]
        rule = self.assign_ticket("1583", first)
        self.checkpoint_ticket("1583", first, rule)
        _ = self.modules_unit()
        modules = self.root / "modules"
        _ = self.git("merge", "-q", "--ff-only", "style/main", cwd=modules)
        rule = self.assign_ticket("1589", second, unit="modules")
        self.checkpoint_ticket("1589", second, rule, worktree=modules)
        with self.ledger() as ledger:
            first_id, second_id = sorted(("1583", "1589"), key=lambda id: ledger.ticket_get(id)["unit"])
            pending = f"ticket {first_id}: berth holder release stays pending"
            merge = ledger.ticket_merge

            def merge_ticket(id: str) -> style_ledger.TicketMergeResult:
                return style_ledger.HeldReservationRelease(pending, True) if id == first_id else merge(id)

            with mock.patch.object(ledger, "ticket_merge", side_effect=merge_ticket):
                changes = ledger.reconcile("main", "style/main")
            self.assertEqual(changes, (pending, f"ticket {second_id}: checkpointed -> merged"))
            self.assertEqual(ledger.ticket_get(first_id)["state"], "checkpointed")
            self.assertEqual(ledger.ticket_get(second_id)["state"], "merged")

    def test_release_does_not_use_a_live_tickets_claim_on_an_overlapping_path(self) -> None:
        self.sync()
        calls = self.fake_berth_release()
        path = self.sources[0]
        rule = self.assign_ticket("1583", path)
        with self.ledger() as ledger:
            ledger.record_berth_claim("1583", BERTH_CLAIMS["merged-ticket"], self.unit)
            self.checkpoint_ticket("1583", path, rule)
            _ = ledger.ticket_merge("1583")
            _ = self.assign_ticket("1589", path)
            ledger.record_berth_claim("1589", BERTH_CLAIMS["live-ticket"], self.unit)
            with self.assertRaisesRegex(style_ledger.LedgerError, "already belongs to ticket 1583"):
                ledger.record_berth_claim("1589", BERTH_CLAIMS["merged-ticket"], self.unit)
            self.assertEqual(ledger.retry_merged_berth_releases(), ())
            self.assertEqual(self.released(calls), ["merged-ticket"])
            self.assertEqual(ledger.ticket_get("1589")["state"], "assigned")

    def test_retry_accepts_a_claim_berth_already_settled(self) -> None:
        self.sync()
        calls = self.fake_berth_release(settled="settled")
        path = self.sources[0]
        rule = self.assign_ticket("1583", path)
        with self.ledger() as ledger:
            ledger.record_berth_claim("1583", BERTH_CLAIMS["settled"], self.unit)
            self.checkpoint_ticket("1583", path, rule)
            _ = ledger.ticket_merge("1583")
            self.assertEqual(ledger.retry_merged_berth_releases(), ())
            self.assertEqual(ledger.release_merged_reservations(), ())
            self.assertEqual(self.released(calls), ["settled"])

    def test_refill_assigns_queued_ticket_after_releasing_a_merged_claim(self) -> None:
        self.sync()
        journal = self.fake_berth_release(retry="phase-1589")
        path = self.sources[0]
        rule = self.assign_ticket("1589", path)
        ledger = self.ledger()
        holder = ledger.unit_row(ticket_owner_id("names"))
        ledger.record_berth_claim("1589", BERTH_CLAIMS["phase-1589"], self.unit)
        self.checkpoint_ticket("1589", path, rule)
        _ = ledger.ticket_merge("1589")
        self.assertRegex("\n".join(ledger.retry_merged_berth_releases()), "waiting for integration")
        rule = self.rule("queued-after-merge")
        ledger.ticket_add("1603", str(holder.id), "read", "names", "crates/alpha", [path], [rule])

        def board(_repo: Path) -> berth_board.Board:
            return self.board() if len(self.released(journal)) == 2 else self.board(path)

        with mock.patch.object(berth_board, "read_board", side_effect=board):
            code, output, errors = self.run_next()
        self.assertEqual(code, 0, output + errors)
        self.assertEqual(self.released(journal), ["phase-1589", "phase-1589"])
        self.assertEqual(ledger.ticket_get("1603")["state"], "assigned")

    def test_refill_retries_an_idle_holder_before_selection(self) -> None:
        self.sync()
        calls = self.fake_berth_release(retry="director", directors=("director",))
        path = self.sources[0]
        rule = self.assign_ticket("1583", path)
        self.checkpoint_ticket("1583", path, rule)
        with mock.patch.object(berth_board, "read_board", side_effect=read_berth_board):
            errors = io.StringIO()
            with redirect_stderr(errors):
                self.merge_ticket("1583")
            self.assertIn("waiting for integration", errors.getvalue())
        self.assertEqual(self.released(calls), ["director"])
        _ = self.fake_berth_release(retry="director", directors=("director", "post-merge"))
        with self.ledger() as ledger:
            self.assertEqual(ledger.ticket_get("1583")["state"], "merged")
            with closing(sqlite3.connect(ledger.database)) as connection:
                self.assertEqual(connection.execute(
                    "SELECT ticket,reservation,worktree FROM ticket_berth_releases").fetchall(),
                    [("1583", BERTH_CLAIMS["director"], str(self.unit))])

            ledger.ticket_add("1589", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])

            def board(repo: Path) -> berth_board.Board | berth_board.BoardUnavailable:
                return self.board() if self.released(calls) == ["director", "director"] else read_berth_board(repo)

            with mock.patch.object(berth_board, "read_board", side_effect=board):
                code, output, errors = self.run_next()
            self.assertEqual(code, 0, output + errors)
            self.assertEqual(self.released(calls), ["director", "director"])
            self.assertEqual(ledger.ticket_get("1589")["state"], "assigned")
            with mock.patch.object(berth_board, "read_board", side_effect=AssertionError("read the holder board")):
                self.merge_ticket("1583")
            self.assertEqual(self.released(calls), ["director", "director"])


if __name__ == "__main__":
    _ = unittest.main()
