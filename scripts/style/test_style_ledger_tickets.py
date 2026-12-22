"""Ledger tickets behavior, using independent copied repositories."""

from __future__ import annotations

from scripts.agents import remote

from scripts.style.ledger_test_support import TICKET_OPERATIONS
from scripts.style.ledger_test_support import has_ticket_extension as _has_ticket_extension, python_coverage_fact as _python_coverage_fact
from scripts.style.ledger_test_support import MOVED_FILE, PARENT, PARENT_FILE, TWIN, TWIN_FILE
from scripts.style.ledger_test_support import add_saved_reservation_path, legacy_overlapping_tickets
from scripts.style.ledger_test_support import DEFAULT_STYLE_ASSIGNMENTS, merged_not_built, ticket_owner_id, write_style_units

import ast
import unittest
import uuid
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Sequence
from pathlib import Path
from contextlib import closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from dataclasses import replace
from typing import cast, final
from unittest import mock
from scripts.style import _rule_request, approved_renames, rules
from scripts.style import refill_cells, refill_facts, refill_findings, refill_inputs
from scripts.style import style_config
from scripts.style import style_ledger
from scripts.style import style_reader, style_sync
from scripts.style import style_plan
from scripts.style import mechanical_classes
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.style import coverage_report
from scripts.style import style_proposals, style_next_adapter
from scripts.style import unit_files
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, isolated_staff_file


from scripts.style.ledger_test_support import (remove_finding_anchor_schema, remove_generation_schema, LedgerTestCase, LedgerStatus, style_unit_id)


_UNPROVED = frozenset("""
berth-claims-index
berth-claims-table
berth-clear-phase
berth-drops-table
berth-finish-phase
berth-pending-phase
berth-release-claim
berth-releases-table
berth-save-release
berth-save-work
berth-save-worktree
berth-work-table
berth-worktrees-table
decide-checkpoint/arrived
decide-checkpoint/base
decide-checkpoint/binding_start
decide-checkpoint/latest
decide-checkpoint/missing
decide-checkpoint/probe
decide-checkpoint/publication
decide-checkpoint/removals
decide-checkpoint/require
decide-claim-branch
decide-claim-current
decide-claim-drop
decide-claim-drop-checkpoint
decide-claim-drop-id
decide-claim-drop-open
decide-claim-drop-phases
decide-claim-drop-queue
decide-claim-drop-recover
decide-claim-drop-release
decide-claim-drop-runs
decide-claim-dropped
decide-claim-exact
decide-claim-exclusions
decide-claim-holder
decide-claim-holders
decide-claim-id
decide-claim-live
decide-claim-merged
decide-claim-owner
decide-claim-phase
decide-claim-reference
decide-claim-release-board
decide-claim-release-clear
decide-claim-release-confirmed
decide-claim-release-current
decide-claim-release-exact
decide-claim-release-exclusions
decide-claim-release-folder
decide-claim-release-group
decide-claim-release-match
decide-claim-release-next
decide-claim-release-path
decide-claim-release-peer
decide-claim-release-reference
decide-claim-release-retry
decide-claim-release-root
decide-claim-release-save
decide-claim-release-ticket
decide-claim-release-worktree
decide-claim-repository
decide-claim-sessions
decide-claim-staff-tree
decide-claim-work
decide-coverage/tools
decide-finding-actor
decide-finding-anchor/candidates
decide-finding-anchor/judgment
decide-finding-anchor/proof
decide-finding-cell
decide-finding-current
decide-finding-destination
decide-finding-file
decide-finding-indices/open
decide-finding-indices/state
decide-finding-inputs
decide-finding-later
decide-finding-links
decide-finding-list/open
decide-finding-list/reservation
decide-finding-list/state
decide-finding-live
decide-finding-moves
decide-finding-newest
decide-finding-open-build
decide-finding-restore-check
decide-finding-retained
decide-finding-row
decide-finding-waive
decide-follow-cache
decide-follow-candidates
decide-follow-proof
decide-follow-publication
decide-follow-reservations
decide-follow-reuse
decide-handoff/branch
decide-handoff/merge
decide-handoff/plan/candidates
decide-handoff/plan/first_merge
decide-handoff/plan/open
decide-handoff/plan/order
decide-handoff/plan/reconcile
decide-handoff/proposal
decide-handoff/release
decide-handoff/sync
decide-handoff/unsynced
decide-history/ancestor
decide-history/carry
decide-history/gaps
decide-history/merge_branch
decide-history/progress
decide-history/restamp
decide-listed-sites
decide-listing
decide-merge-pending
decide-pin
decide-pipeline-base
decide-pipeline-batch
decide-pipeline-cleanup
decide-pipeline-drop
decide-pipeline-merge
decide-pipeline-merged
decide-pipeline-pairs
decide-pipeline-release
decide-plan/classify
decide-plan/population
decide-proof-rows/binding_renames
decide-proof-rows/build/checkpoint
decide-proof-rows/build/superseding
decide-proof-rows/bulk_release
decide-proof-rows/rename_proofs
decide-proof-rows/ticket_refuse
decide-record-begin
decide-record-cell
decide-record-components
decide-record-conflicts
decide-record-correctable
decide-record-deletion-scope
decide-record-draft
decide-record-generation
decide-record-inputs
decide-record-latest-held
decide-record-listed
decide-record-listing
decide-record-lock
decide-record-paths
decide-record-pins
decide-record-proposal
decide-record-proposal-cells
decide-record-rules
decide-record-site-paths
decide-record-source
decide-reservation-approved
decide-reservation-at-tip
decide-reservation-authorize
decide-reservation-base
decide-reservation-commits
decide-reservation-finding-paths
decide-reservation-findings
decide-reservation-open
decide-reservation-overlap
decide-reservation-plan/update
decide-reservation-publication
decide-reservation-widened-plan
decide-revision
decide-rule-changes
decide-rule-checkout
decide-rule-code
decide-rule-inputs
decide-rule-missing
decide-rule-pin
decide-rule-schema
decide-rule-scope
decide-rule-select
decide-rule-state
decide-rule-survivors
decide-rule-tree-crate
decide-rule-tree-files
decide-rule-tree-ignore
decide-rule-tree-ignored
decide-rule-tree-inputs
decide-rule-tree-members
decide-rule-tree-owner
decide-rule-tree-owners
decide-rule-unclassified
decide-search-follow
decide-search-identity
decide-search-maintain
decide-search-paths
decide-search-references
decide-search-roots
decide-shared/unit_report
decide-staff-bulk
decide-staff-current
decide-staff-kind
decide-staff-location
decide-staff-owners
decide-staff-ownership
decide-staff-reference
decide-staff-sources
decide-staff-target
decide-style-branch
decide-texts
decide-withdrawal-pins
decide-withdrawal/checked
handoff/branch_point
lookup-cell
lookup-cells
lookup-fact
lookup-footprint-dependencies
lookup-footprint-edges
lookup-footprint-follow-outcome
lookup-footprint-objects
lookup-footprint-paths
lookup-footprint-valid
lookup-input
lookup-partition
lookup-partitions
lookup-sources
lookup-traits
lookup-tree
lookup-versions
recover
release-berth
save-ancestor
save-cell
save-domain
save-fact
save-history
save-input
save-membership
save-removal
save-traits
save-tree
save-versions
schema
""".split())


def _tags(node: ast.expr) -> set[str]:
    if isinstance(node, ast.IfExp):
        return _tags(node.body) | _tags(node.orelse)
    if isinstance(node, ast.Dict) and node.keys and node.keys[0] is not None:
        return _tags(node.keys[0])
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    return set()


def _call_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return call.func.id if isinstance(call.func, ast.Name) else ""


def _writer_actions() -> set[str]:
    """Read the tags at the call sites that supply the SQL arguments."""
    root = Path(__file__).parent
    actions: set[str] = set()
    # Rust returns one of these names to the ancestor callback in style_ledger.
    actions.update(("save-ancestor", "save-removal"))
    # The Rust proof supplies these effect tags in the batch that Python sends to the writer.
    actions.update(("build-change/built", "build-change/unbuilt", "build-change/refile", "build-change/confirm"))
    selectors = {
        "_plan_read": ("decide-plan", 0), "_ticket_list": ("decide-shared", 0),
        "_shared_read": ("decide-shared", 0), "_history": ("decide-history", 1),
        "_write_handoff": ("handoff", 0), "_handoff_plan": ("decide-handoff/plan", 0),
        "_rust_build": ("decide-build-inputs", 0), "_rust_marks": ("decide-finding-marks", 1),
        "_anchor_read": ("decide-finding-anchor", 2), "_proof_read": ("decide-proof-rows", 0),
        "_rust_release": ("decide-proof-rows", 1), "_write_build_change": ("build-change", 1),
    }
    for path in [*root.glob("*.py"), root.parent / "production/style_units.py", root.parent / "direct/move_to_unit_folder.py"]:
        if path.name.startswith("test_") or "test_support" in path.name:
            continue
        tree = ast.parse(path.read_text())
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or not call.args:
                continue
            name = _call_name(call)
            args = call.args
            first = _tags(args[0])
            if name == "_selection_check":
                actions.update("decide-follow-" + tag for tag in first)
            if name in ("_request", "request", "rust", "footprint_writer", "write", "_execute"):
                actions.update(tag for tag in first if tag.startswith(("lookup-", "save-")))
            if (name == "write" and path.name in ("style_ledger.py", "style_units.py", "style_plan.py")
                    and ast.unparse(call.func) in ("writer.write", "self._ticket_writer.write")):
                actions.update(first - {"decide-plan", "decide-shared"})
                if "decide-shared" in first and isinstance(args[1], ast.Tuple):
                    actions.update("decide-shared/" + tag for tag in _tags(args[1].elts[0]))
            if path.name == "style_reader.py" and name == "_execute":
                actions.update(first)
            if path.name == "refill_findings.py" and name == "rust" and isinstance(args[0], ast.Name):
                for item in ast.walk(tree):
                    if isinstance(item, ast.Assign) and args[0].id in [ast.unparse(t) for t in item.targets]:
                        actions.update(_tags(item.value))
            if name == "_plan_read" or (path.name == "style_ledger.py" and name in selectors):
                action, index = selectors[name]
                for tag in _tags(args[index]):
                    if name == "_proof_read" and tag in ("build_proof", "build"):
                        continue
                    actions.add(f"{action}/{tag}")
                    if name == "_rust_build":
                        actions.add(f"decide-proof-rows/build/{tag}")
                if name == "_proof_read":
                    for key in call.keywords:
                        if key.arg == "decision":
                            actions.update("decide-proof-rows/build/" + tag for tag in _tags(key.value))
            if path.name != "style_ledger.py":
                continue
            if name == "_read_reservation":
                for tag in _tags(args[1]):
                    actions.update((f"decide-reservation-plan/{tag}", f"decide-reservation-finish/{tag}"))
            if name in ("_apply_rust_ticket", "_ensure_rust_ticket", "_write_rust_ticket", "_write_row"):
                actions.update(first - {"handoff", "build-change"})
            elif name == "_rust_ticket_edit":
                actions.update(_tags(args[1]))
            elif name == "_ticket_decision":
                actions.update("decide-" + tag for tag in first)
            elif name == "_decision":
                for tag in _tags(args[1]):
                    action = "decide-" + tag
                    if action not in TICKET_OPERATIONS:
                        actions.add(action)
                    elif tag not in ("history", "proof-rows", "finding-anchor", "finding-marks"):
                        for op in _tags(args[-1]):
                            if (tag, op) != ("handoff", "plan"):
                                actions.add(f"{action}/{op}")
        if path.name == "style_ledger.py":
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.IfExp) and "open" in _tags(node.value):
                    if "state" in _tags(node.value):
                        actions.update("decide-finding-list/" + tag for tag in _tags(node.value))
                        actions.update("decide-finding-indices/" + tag for tag in _tags(node.value) - {"all"})
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
                    if any(isinstance(t, ast.Name) and t.id == "change" for t in node.targets):
                        if "update" in _tags(node.value):
                            actions.update(("decide-reservation-plan/update", "decide-reservation-finish/update"))
                        actions.update("decide-handoff/" + tag for tag in _tags(node.value) & {"send", "reroute"})
                    if "structure" in _tags(node.value):
                        actions.add("decide-finding-list/structure")
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and "json_object('reservation'," in node.value:
                    actions.add("decide-finding-list/reservation")
    return actions


def _named_proofs() -> set[str]:
    named: set[str] = set()
    for path in Path(__file__).parent.glob("test_*.py"):
        text = path.read_text()
        if "compare_ticket_writers" not in text:
            continue
        for call in ast.walk(ast.parse(text)):
            if isinstance(call, ast.Call) and _call_name(call) == "compare_ticket_writers":
                if not any(key.arg == "proves" for key in call.keywords):
                    raise AssertionError(f"{path}:{call.lineno} needs named actions")
                for key in call.keywords:
                    if key.arg == "proves":
                        if not isinstance(key.value, ast.Tuple):
                            raise AssertionError(f"{path}:{call.lineno} needs a tuple of action names")
                        for item in key.value.elts:
                            if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
                                raise AssertionError(f"{path}:{call.lineno} needs literal action names")
                            named.add(item.value)
    return named


class TicketActionTests(unittest.TestCase):
    def test_ticket_action_inventory(self) -> None:
        actions = _writer_actions()
        named = _named_proofs()
        self.assertFalse(named & _UNPROVED, sorted(named & _UNPROVED))
        self.assertSetEqual(actions, named | _UNPROVED)


@final
class StyleLedgerTicketsTests(LedgerTestCase):
    def _use_reader_protocol(self) -> None:
        # The fixture changes numeric settings. The reader uses the repository protocol.
        _ = self.enterContext(mock.patch.object(style_config, "reader_protocol", return_value=1))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_comparison_rejects_false_proofs(self) -> None:
        from scripts.style import style_next_adapter

        self._use_reader_protocol()
        seed = self.ledger()
        owner = cast(Callable[..., str], getattr(style_ledger, "_inventory_owner"))
        selection = cast(Callable[..., object], getattr(style_next_adapter, "_selection_check"))
        # Fill both writer caches before the comparison starts.
        _ = owner(("crates/alpha",), self.sources[0])
        _ = selection("candidates", [])
        compare = self.compare_ticket_writers
        for fault, reason in (("python only", "Rust called no ticket action"),
                              ("inventory leak", "Python called ticket actions.*decide-rule-tree-owner"),
                              ("selection leak", "Python called ticket actions.*decide-follow-candidates"),
                              ("empty read", "A read-only comparison needs a result"),
                              ("missing call", "Missing ticket actions"),
                              ("wrong value", "wrong value"),
                              ("wrong row", "wrong row"),
                              ("wrong refusal", "wrong refusal")):
            with self.subTest(fault=fault):
                def exercise(copy: style_ledger.Ledger) -> object:
                    if fault == "python only":
                        return ()
                    waits = copy.sync_waits()
                    if fault == "empty read":
                        return None
                    rust = style_config.ticket_source() is style_config.ReaderSource.RUST
                    if not rust and fault == "inventory leak":
                        _ = owner(("crates/alpha",), f"crates/alpha/{self.root.name}.rs")
                    if not rust and fault == "selection leak":
                        _ = selection("candidates", [])
                    if fault == "wrong row" and rust:
                        with closing(sqlite3.connect(copy.database)) as db, db:
                            _ = db.execute("CREATE TABLE comparison(value TEXT)")
                            _ = db.execute("INSERT INTO comparison VALUES ('wrong row')")
                    if fault == "wrong refusal":
                        raise style_ledger.LedgerError(fault if rust else "expected refusal")
                    return fault if rust and fault == "wrong value" else waits

                name = "decide-shared/issues" if fault == "missing call" else "decide-shared/waits"
                with self.assertRaisesRegex(AssertionError, reason):
                    compare(seed, (), exercise, proves=(name,), read_only=True)

    def test_ticket_writer_missing_extension(self) -> None:
        binary = self.root / "cargo-style"
        binary.touch()
        with (mock.patch.dict(os.environ, STYLE_READER_BINARY=str(binary)),
              closing(sqlite3.connect(":memory:")) as db,
              self.assertRaisesRegex(sqlite3.OperationalError, "libcargo_style_ticket")):
            _ = style_reader.TicketWriter(db)

    def test_ticket_writer_old_extension(self) -> None:
        db = cast(sqlite3.Connection, mock.create_autospec(sqlite3.Connection, instance=True))
        execute = cast(mock.Mock, db.execute)
        execute.return_value = mock.Mock(fetchone=mock.Mock(return_value=(0, "a" * 64)))
        with (mock.patch.object(style_reader, "reader_binary", return_value=self.root / "cargo-style"),
              self.assertRaisesRegex(style_reader.ReaderError, "does not support ticket protocol 1")):
            _ = style_reader.TicketWriter(db, migrate=True)
        execute.assert_called_once()

    def _ticket_program(self, protocol: int) -> Path:
        self._use_reader_protocol()
        binary = self.root / "cargo-style"
        _ = binary.write_text("#!/bin/sh\nif [ \"$1\" = --version ]; then echo 'cargo-style 99.0.0 protocol 1'\n"
                              + f"else echo '{protocol} {'a' * 64}'; fi\n")
        binary.chmod(0o700)
        self.enterContext(mock.patch.dict(os.environ, STYLE_READER_BINARY=str(binary)))
        self.addCleanup(style_reader.reset_reader_cache)
        return binary

    def test_ticket_writer_old_program(self) -> None:
        binary = self._ticket_program(0)
        with self.assertRaises(style_reader.ReaderError) as error:
            with style_reader.TicketWriter.command_reader():
                self.fail("the old program started")
        self.assertEqual(str(error.exception), f"{binary.resolve()} does not support ticket protocol 1")

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_different_builds(self) -> None:
        self._use_reader_protocol()
        suffix = ".dylib" if sys.platform == "darwin" else ".so"
        extension = Path(os.environ["STYLE_READER_BINARY"]).resolve().with_name("libcargo_style_ticket" + suffix)
        program = Path(os.environ["STYLE_READER_BINARY"])
        for field, value, reason in (("build", "a" * 64, "different builds"),
                                     ("ticket", 0, "protocol mismatch"), ("protocol", 0, "protocol mismatch"),
                                     ("minimum", [999, 0, 0], "older than")):
            with self.subTest(field=field):
                requirements: dict[str, object] = {"protocol": 1, "ticket": 1, "minimum": [0, 0, 0], "build": "a" * 64}
                requirements[field] = value
                request = json.dumps({"operation": "checked_read", "requirements": requirements, "request": {"operation": "invalid"}})
                result = subprocess.run([program, "ticket", "checkpoint", "--repo", self.repo, "--ledger", self.root / "absent"],
                                        input=request, text=True, capture_output=True, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn(reason, result.stderr)
                self.assertFalse((self.root / "absent").exists())
                with (_rule_request.session(), self.assertRaisesRegex(style_reader.ReaderError, reason),
                      _rule_request.session((program, requirements))):
                    self.fail("the plain session accepted incompatible requirements")

        with closing(sqlite3.connect(":memory:")) as db:
            _ = style_reader.TicketWriter(db)
            build, = cast(tuple[str], db.execute("SELECT style_ticket_protocol('version')").fetchone())
        checked: dict[str, object] = {"protocol": 1, "ticket": 1, "minimum": [0, 0, 0], "build": build}

        def catalog() -> dict[str, object]:
            return _rule_request.read("rule_catalog", global_root=str(self.rule_dir), names=["missing"])

        expected = catalog()
        with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("reader restarted")):
            for _ in range(2):
                with _rule_request.session((program.resolve(), checked)):
                    self.assertEqual(catalog(), expected)
                self.assertEqual(catalog(), expected)

        binary = self._ticket_program(1)
        binary.with_name(extension.name).symlink_to(extension)
        with closing(sqlite3.connect(":memory:")) as db, mock.patch.object(subprocess, "run") as start:
            _ = style_reader.TicketWriter(db)
            start.assert_not_called()
        with self.assertRaisesRegex(style_reader.ReaderError, "different builds"):
            _ = style_reader.reader_binary(use="ticket")
        style_reader.reset_reader_cache()
        _ = style_reader.reader_binary(use="ticket")
        with closing(sqlite3.connect(":memory:")) as db, self.assertRaisesRegex(style_reader.ReaderError, "different builds"):
            _ = style_reader.TicketWriter(db)

    @contextmanager
    def _proof_change(self, copy: style_ledger.Ledger, sql: str, *values: str) -> Generator[None]:
        """Python starts its own transaction. Give Rust the same change before commit."""
        db = cast(sqlite3.Connection, getattr(copy, "_connection"))
        if style_config.ticket_source() is style_config.ReaderSource.RUST:
            with copy.selection_write():
                self.assertEqual(db.execute(sql, values).rowcount, 1)
                yield
                self.assertTrue(db.in_transaction)
        else:
            with db:
                self.assertEqual(db.execute(sql, values).rowcount, 1)
            yield

    def _check_coverage_rollback(self, ledger: style_ledger.Ledger, operation: Callable[[], object]) -> None:
        def read() -> None:
            with ledger.selection_write(), ledger.selection_effect():
                _ = operation()

        self._check_writer_rollback(ledger, "INSERT ON refill_cells", read)

    def _check_writer_rollback(self, ledger: style_ledger.Ledger, event: str, operation: Callable[[], object]) -> None:
        with closing(sqlite3.connect(ledger.database)) as db:
            _ = db.execute(f"CREATE TRIGGER fail_write BEFORE {event} BEGIN SELECT RAISE(ABORT,'fixture failure'); END")
            before = tuple(db.iterdump())
            with self.assertRaisesRegex((sqlite3.Error, style_ledger.LedgerError), "fixture failure"):
                _ = operation()
            self.assertEqual(tuple(db.iterdump()), before)
            _ = db.execute("DROP TRIGGER fail_write")

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_creation(self) -> None:
        owner = str(self.fixed_style_units()[0].id)
        rule = self.rule("creation")
        seed = self.ledger()
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            replies.append([])
            def add(identity: str, reason: str = "", *extra: str) -> None:
                before = self.ledger_contents(copy)
                result = self.cli("ticket", "add", "--id", identity, "--unit", owner, "--kind", "read",
                                  "--family", "names", "--crate", ".", "--files", json.dumps([self.sources[0]]),
                                  "--rules", json.dumps([rule]), *extra, success=not reason)
                self.assertEqual(result.returncode, 2 if reason else 0, result.stderr)
                self.assertIn(reason, result.stderr)
                if reason:
                    self.assertEqual(self.ledger_contents(copy), before)
                replies[-1].append((result.returncode, result.stdout, result.stderr))

            with mock.patch.object(style_ledger, "ledger_location", return_value=style_ledger.LedgerLocation(self.repo, copy.database)):
                self._check_writer_rollback(copy, "UPDATE ON ticket_counter", copy.next_ticket_id)
                self.assertEqual(copy.next_ticket_id(), "1")
                self._check_writer_rollback(copy, "INSERT ON tickets",
                    lambda: copy.ticket_add("1", owner, "read", "names", ".", [self.sources[0]], [rule]))
                add("1")
                with mock.patch.object(copy, "ticket_add"), self.assertRaisesRegex(style_next_adapter.StaleSelection, "pinned"):
                    style_next_adapter.add_ticket(copy, {
                        "id": "1", "unit": owner, "kind": "read", "family": "names", "crate": ".",
                        "files": [self.sources[0]], "rules": [rule], "rule": "", "sites": [], "cells": [],
                        "rule_blobs": {rule: "0" * 40}})
                add("1")
                add("1", "different fields", "--family", "other")
                add("1", "different proposal decisions", "--proposal", "new")
                add("01", "positive decimal")
                for args, refusal in ((("--kind", "listed"), "listed ticket requires"),
                                      (("--rules", "[]"), "ticket must cover"),
                                      (("--files", '["../bad.rs"]'), "path must be relative"),
                                      (("--rule", rule), "rule is for listed tickets only")):
                    add("2", refusal, *args)
                add("2", "proposal findings", "--proposal", "new")
                add("2", "requires filed findings", "--kind", "proposal")
                add("2", "unknown held finding missing", "--kind", "proposal", "--finding-ids", '["missing"]')
                with closing(sqlite3.connect(copy.database)) as db, db:
                    _ = db.execute("UPDATE tickets SET id='old-id'")
                add("2", "legacy ticket ids")
                with self.assertRaisesRegex(style_ledger.LedgerError, "legacy ticket ids"):
                    _ = copy.next_ticket_id()
            return replies[-1]

        self.compare_ticket_writers(seed, ("reserve-id", "reserve-id", "add", "add", "reserve-id"), exercise,
                                    proves=("decide-add", "reserve-id", "add"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_combined_creation(self) -> None:
        rule, issue, ids = self.decision_findings()
        seed = self.ledger()
        seed.set_tip(self.initial_tip, "main")
        other = self.root / "other.md"
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE held_findings SET proposal=? WHERE finding_id=?", (str(other), ids[1]))
        replies: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            def add(crate: str = "crates/alpha", family: str = "names") -> None:
                copy.ticket_add("1", ticket_owner_id("names"), "proposal", family, crate, list(self.sources[:2]),
                                [rule], proposal=str(issue), proposals=(other,), finding_ids=ids)

            for crate, family in (("crates", "names"), ("crates/alpha", "types")):
                before = self.ledger_contents(copy)
                with self.assertRaisesRegex(style_ledger.LedgerError, "1: combined decisions must share one family and crate"):
                    add(crate, family)
                self.assertEqual(self.ledger_contents(copy), before)
            self._check_writer_rollback(copy, "INSERT ON tickets", add)
            add()
            add()
            ticket = copy.ticket_get("1")
            self.assertEqual(copy.proposal_tickets(), (ticket,))
            self.assertEqual(copy.unjudged_ticket_cells("1", self.initial_tip, lambda path: True), ())
            self.assertEqual(copy.proposal_cells("1"), tuple(style_ledger.ProposalCell(rule, name) for name in self.sources[:2]))
            self.assertEqual(copy.ticket_proposals("1"), tuple(sorted((issue, other))))
            self.assertEqual(copy.ticket_origin("1"), style_ledger.ApprovedProposal(
                issue, ticket["unit"], tuple(ticket["finding_ids"]), (), ticket["base"], (other,)))
            self.assertEqual(copy.merged_proposal_ticket_ids(other), ())
            replies.append(self._held_output(copy))
            self.assertEqual(replies[-1][0], 0)
            return ticket, replies[-1]

        self.compare_ticket_writers(seed, ("add", "add"), exercise,
                                    proves=("add", "decide-add-scope", "decide-shared/issues", "decide-shared/merged",
                                            "decide-shared/proposals", "decide-shared/origin"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_sequence(self) -> None:
        self._ticket_writer_sequence(reopen=False)

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_switch(self) -> None:
        self._ticket_writer_sequence(reopen=True)

    def _ticket_writer_sequence(self, *, reopen: bool) -> None:
        rule = self.rule("sequence")
        blob = self.blob(rule)
        paths = list(self.sources[:2])
        issue = self.root / "decision.md"
        for path in paths:
            self.write(path, "pub enum Outcome { Old }\n")
        start = self.commit("Declare the original variants")
        for path in paths:
            self.write(path, "pub enum Outcome { New }\n")
        checkpoint = self.commit("Apply the approved changes")
        _ = self.git("branch", "review", start)
        seed = self.ledger()
        seed.set_tip(start, "main")
        snapshots: list[tuple[str, ...]] = []

        stages: list[list[tuple[str, ...]]] = []
        replies: list[list[object]] = []
        ids: list[str] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            rows: list[tuple[str, ...]] = []
            stages.append(rows)

            def observe() -> None:
                rows.append(tuple(sorted(self.ledger_contents(copy))))

            # Give both trigger sets the same sequence of revision values.
            connection = cast(sqlite3.Connection, getattr(copy, "_connection"))
            revisions = iter(range(1, 10000))
            connection.create_function("random", 0, lambda: next(revisions))
            copy.ticket_add("1", ticket_owner_id("judge"), "read", "names", "crates/alpha", paths, [rule])
            observe()
            judge = ticket_owner_id("judge")
            queued = copy.ticket_get("1")
            self.assertEqual(copy.queued_tickets(judge), (queued,))
            self.assertEqual(copy.open_tickets(include_queued=True), (queued,))
            self.assertEqual(copy.open_tickets(), ())
            self.assertEqual(copy.ticket_origin("1"), style_ledger.SelectedByCoverage(queued["base"]))
            self.assertIsInstance(copy.last_issued_ticket_kind(judge), style_ledger.NoIssuedTicket)
            _ = self.git("switch", "review")
            copy.ticket_assign("1", "review")
            observe()
            with copy.selection_write():
                assigned = copy.ticket_get("1")
                self.assertEqual(copy.ticket_open(judge), (assigned,))
                self.assertEqual(copy.open_tickets(), (assigned,))
                self.assertEqual(copy.assigned_ticket_ids(judge), ("1",))
                self.assertEqual(copy.open_ticket_files(judge), frozenset(paths))
                self.assertEqual(copy.last_issued_ticket_kind(judge), "read")
            self.assertEqual(copy.ticket_base("1"), start)
            observe()
            ids.clear()
            for path in paths:
                held = copy.hold(rule, path, 1, "required change", "rename", "Outcome::Old", "Outcome::New", blob, "1")
                observe()
                copy.record(rule, path, start, blob, "held", ticket="1", worker="judge",
                            input_scope=style_ledger.DeclaredInputScope.RULE)
                observe()
                copy.file_held(held.finding_id, issue)
                observe()
                ids.append(held.finding_id)
            if reopen:
                replies.append([queued, assigned, tuple(ids)])
                return tuple(rows)
            copy.ticket_checkpoint("1", start)
            observe()
            self.assertEqual(copy.ticket_open(judge), (copy.ticket_get("1"),))
            self.assertEqual(copy.assigned_ticket_ids(judge), ())
            self.assertEqual(copy.open_ticket_files(judge), frozenset(paths))
            self.assertEqual(copy.ticket_merge("1"), ())
            observe()
            copy.ticket_add("2", ticket_owner_id("names"), "proposal", "names", "crates/alpha", paths, [rule],
                            proposal=str(issue), finding_ids=tuple(ids))
            observe()
            _ = self.git("switch", "main")
            copy.ticket_assign("2", "main")
            observe()
            copy.set_tip(checkpoint, "main")
            observe()
            copy.ticket_checkpoint("2", checkpoint)
            observe()
            self.assertEqual(copy.ticket_merge("2"), ())
            observe()
            self.assertEqual(copy.merged_proposal_ticket_ids(issue), ("2",))
            self.assertEqual(copy.proposal_tickets(), (copy.ticket_get("2"),))
            self.assertEqual(copy.open_ticket_files(ticket_owner_id("names")), frozenset())
            with self.assertRaisesRegex(style_ledger.LedgerError, "unknown ticket missing"):
                _ = copy.ticket_origin("missing")
            self.assertTrue(all(isinstance(row.state, style_ledger.Built) for row in copy.named_held(ids)))
            copy.handoff_add(checkpoint)
            observe()
            copy.handoff_send(checkpoint, "receiver")
            observe()
            duplicate = style_ledger.BareDuplicate(ids[1], ids[0], issue)
            copy.withdraw_duplicates((duplicate,))
            observe()
            self.assertIsInstance(copy.named_held((ids[1],))[0].state, style_ledger.Withdrawn)
            snapshots.append(tuple(sorted(row for row in self.ledger_contents(copy) if row.startswith("INSERT INTO"))))
            copy.withdraw_duplicates((duplicate,))
            observe()
            self.assertEqual(tuple(sorted(row for row in self.ledger_contents(copy) if row.startswith("INSERT INTO"))),
                             snapshots[-1])
            return tuple(rows)

        def finish(copy: style_ledger.Ledger) -> object:
            def command(*args: str) -> None:
                result = self.cli("ticket", *args)
                replies[-1].append((result.returncode, result.stdout, result.stderr))

            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                command("checkpoint", "--id", "1", "--commit", start)
                command("merge", "--id", "1")
                command("add", "--id", "2", "--unit", ticket_owner_id("names"), "--kind", "proposal",
                        "--family", "names", "--crate", "crates/alpha", "--files", json.dumps(paths),
                        "--rules", json.dumps([rule]), "--proposal", str(issue), "--finding-ids", json.dumps(ids))
                widened = copy.ticket_widen("2", ("crates/alpha/src/extra.rs",), "move", "worker", frozenset[str])
                self.assertEqual(len(widened), 1)
                replies[-1].append(widened)
                command("drop", "--id", "2")
            replies[-1].append(copy.decline_findings(ids[:1], "Keep", style_ledger.WaiveByPerson("ana")))
            self.assertEqual(copy.ticket_get("1")["state"], "merged")
            self.assertEqual(copy.ticket_get("2")["state"], "dropped")
            self.assertIsInstance(copy.named_held(ids[:1])[0].state, style_ledger.Waived)
            return tuple(replies[-1])

        assign = ("add", "berth-worktrees-table", "berth-save-worktree", "assign")
        actions = assign + ("base", "reservation") + ("hold", "generation", "record", "file-held") * 2
        if reopen:
            remaining = ("checkpoint", "merge", "add", "widen", "drop", "waive-held")
            self.compare_ticket_writers(seed, actions, exercise, resume=(remaining, finish),
                                        proves=("add", "assign", "base", "hold", "record", "file-held",
                                                "decide-shared/queued", "decide-shared/open", "decide-shared/assigned",
                                                "decide-shared/files", "decide-shared/unit_open", "decide-shared/last_issued"))
            self.assertEqual(len(replies), 4)
            for reply in replies[1:]:
                self.assertEqual(reply, replies[0])
            return
        actions += ("checkpoint", "merge") + assign + ("set-tip", "checkpoint", "merge", "handoff", "handoff", "duplicate")
        self.compare_ticket_writers(seed, actions, exercise,
                                    proves=("add", "assign", "checkpoint", "merge", "duplicate", "handoff/add",
                                            "handoff/send"))
        self.assertEqual(snapshots[0], snapshots[1])
        self.assertEqual(stages[0], stages[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_drop_retry(self) -> None:
        rule = self.rule("release")
        seed = self.ledger()
        seed.set_tip(self.initial_tip)
        seed.ticket_add("1", ticket_owner_id("read"), "read", "names", "crates/alpha", [self.sources[0]], [rule])
        seed.ticket_assign("1", "main")
        seed.record_berth_claim("1", "01900000-0000-7000-8000-000000000001", self.repo)

        def exercise(copy: style_ledger.Ledger, *, changed_owner: bool = False) -> object:
            with mock.patch.object(copy, "_release_berth_claim", side_effect=[
                style_ledger.HeldReservationRelease("busy", True), style_ledger.HeldReservationRelease("released", False)
            ]) as release:
                with self.assertRaisesRegex(style_ledger.LedgerError, "busy"):
                    copy.ticket_drop("1")
                with closing(sqlite3.connect(copy.database)) as db:
                    self.assertEqual(db.execute("SELECT ticket FROM pending_ticket_drops").fetchall(), [("1",)])
                    self.assertEqual(db.execute("SELECT released FROM ticket_berth_claims").fetchall(), [(0,)])
                    if changed_owner:
                        with db:
                            _ = db.execute("UPDATE pending_ticket_drops SET phase_run=?,phase='retry'", (str(self.root),))
                        with (mock.patch("scripts.direct.recorder_state.read_state", return_value={"owner_staff_id": "other"}),
                              self.assertRaisesRegex(style_ledger.LedgerError, "cannot confirm the owner of phase retry")):
                            copy.ticket_drop("1")
                        with db:
                            _ = db.execute("UPDATE pending_ticket_drops SET phase_run='',phase=''")
                    copy.ticket_drop("1")
                    self.assertEqual(db.execute("SELECT ticket FROM pending_ticket_drops").fetchall(), [])
                    self.assertEqual(db.execute("SELECT released FROM ticket_berth_claims").fetchall(), [(1,)])
                self.assertEqual(release.call_count, 2)
            return copy.ticket_get("1")

        def interrupt(copy: style_ledger.Ledger) -> object:
            with mock.patch.object(copy, "_release_berth_claim", side_effect=InterruptedError("stop before release")):
                with self.assertRaisesRegex(InterruptedError, "stop before release"):
                    copy.ticket_drop("1")
            with closing(sqlite3.connect(copy.database)) as db:
                self.assertEqual(db.execute("SELECT state FROM tickets WHERE id='1'").fetchone(), ("dropped",))
                self.assertEqual(db.execute("SELECT ticket FROM pending_ticket_drops").fetchall(), [("1",)])
                self.assertEqual(db.execute("SELECT released FROM ticket_berth_claims").fetchall(), [(0,)])
            with mock.patch.object(copy, "_release_berth_claim",
                                   return_value=style_ledger.HeldReservationRelease("released", False)) as release:
                copy.ticket_drop("1")
                release.assert_called_once()
            with closing(sqlite3.connect(copy.database)) as db:
                self.assertEqual(db.execute("SELECT ticket FROM pending_ticket_drops").fetchall(), [])
                self.assertEqual(db.execute("SELECT released FROM ticket_berth_claims").fetchall(), [(1,)])
            return copy.ticket_get("1")

        queue = ("berth-drops-table", "berth-queue-drop")
        self.compare_ticket_writers(seed, ("drop",) + queue * 3 + ("berth-drop-claim", "berth-finish-drop"), interrupt,
                                    proves=("drop", "berth-queue-drop", "berth-finish-drop", "berth-drop-claim"))
        self.compare_ticket_writers(seed, ("drop",) + queue * 3 + ("berth-drop-claim", "berth-finish-drop"), exercise,
                                    proves=("drop", "berth-queue-drop", "berth-finish-drop", "berth-drop-claim"))
        self.compare_ticket_writers(seed, ("drop",) + queue * 4 + ("berth-drop-claim", "berth-finish-drop"),
                                    lambda copy: exercise(copy, changed_owner=True),
                                    proves=("drop", "berth-queue-drop", "berth-finish-drop", "berth-drop-claim"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_claims(self) -> None:
        rule = self.rule("claims")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip)
        ledger.ticket_add("1", ticket_owner_id("read"), "read", "names", "crates/alpha", [self.sources[0]], [rule])
        ledger.ticket_assign("1", "main")
        first = "01900000-0000-7000-8000-000000000001"
        second = "01900000-0000-7000-8000-000000000002"

        def exercise(copy: style_ledger.Ledger) -> object:
            _ = copy.ticket_base("1")
            with (mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)),
                  self.assertRaisesRegex(style_ledger.LedgerError, "ticket 1 belongs to another unit")):
                style_ledger.record_phase_berth_claim(self.repo, staff.StaffId(ticket_owner_id("modules")), "1", first, self.root)
            with (mock.patch.object(copy, "git_common_directory", side_effect=[self.repo / "other", self.repo]),
                  self.assertRaisesRegex(style_ledger.LedgerError, "claim needs a worktree in this repository")):
                copy.record_berth_claim("1", first, self.repo)
            for invalid in (first.replace("-7000-", "-4000-"), first.replace("-8000-", "-c000-"), first[:-1]):
                with self.assertRaisesRegex(ValueError, "invalid Berth claim ID"):
                    copy.record_berth_claim("1", invalid, self.repo)
            copy.record_berth_claim("1", first, self.repo)
            copy.record_berth_claim("1", first, self.repo)
            self._check_writer_rollback(copy, "INSERT ON ticket_berth_claims",
                                        lambda: copy.record_berth_claim("1", second, self.repo))
            copy.record_berth_claim("1", second, self.repo)
            with closing(sqlite3.connect(copy.database)) as db:
                self.assertEqual(db.execute(
                    "SELECT reservation,ticket,released FROM ticket_berth_claims ORDER BY reservation"
                ).fetchall(), [(first, "1", 0), (second, "1", 0)])
            return copy.ticket_get("1")

        tables = ("berth-claims-table", "berth-claims-index")
        insert = tables + ("berth-save-claim",)
        self.compare_ticket_writers(ledger, ("base", "reservation") + insert + tables + insert * 2, exercise,
                                    proves=("base", "reservation", "berth-save-claim", "decide-claim-save"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_split_deadline(self) -> None:
        seed = self.ledger()
        style_ledger.record_refill(self.repo, "names", "saved")
        split = style_ledger.RecordedSplit(3, 2, 1, 0, "2026-12-21T00:00:00+00:00")
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.tip_done(self.initial_tip)
            revision = copy.revision()
            measured = style_plan.MeasuredSplit(copy.database, split)
            replies.append([])
            for expiry in (60.0, 0.0, 0.0):
                before = self.ledger_contents(copy)
                clock = iter((0.0, 0.0, 0.0, expiry))
                deadline = style_ledger.SplitDeadline(60, 1, lambda: next(clock))
                output, errors = io.StringIO(), io.StringIO()
                with (mock.patch.object(style_plan, "split_time_limit", return_value=nullcontext(deadline)),
                      mock.patch.object(style_plan, "bounded_split_measurement", return_value=measured),
                      mock.patch.object(time, "monotonic", return_value=0.0),
                      redirect_stdout(output), redirect_stderr(errors)):
                    code = style_plan.main(["split", "--unit", "names", "--repo", str(self.repo)])
                replies[-1].append((code, output.getvalue(), errors.getvalue()))
                if expiry:
                    self.assertEqual(self.ledger_contents(copy), before)
                    self.assertEqual(replies[-1][-1], (1, "", "split names: time limit of 1 min reached\n"))
                else:
                    self.assertEqual(replies[-1][-1], (0, "names: 3/2/1/0 in 0.00 min\n", ""))

            self.assertEqual(copy.revision(), revision)
            with closing(sqlite3.connect(copy.database)) as db:
                self.assertEqual(db.execute(
                    "SELECT outcome,split_at,ready,changed,structure,other FROM refill_results WHERE unit='names'"
                ).fetchone(), ("saved", split.measured_at, 3, 2, 1, 0))
            return replies[-1]

        self.compare_ticket_writers(seed, ("tip-done",) + ("split",) * 3, exercise,
                                    proves=("split",))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_holder_retry(self) -> None:
        seed, _, _, _, _ = self.checkpointed_decision_ticket()
        claim = "01900000-0000-7000-8000-000000000001"
        replies: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            self._check_writer_rollback(copy, "UPDATE ON tickets", lambda: copy.ticket_merge("1"))
            self.assertEqual(copy.ticket_merge("1"), ())
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("CREATE TABLE ticket_berth_releases (reservation TEXT PRIMARY KEY, ticket TEXT, worktree TEXT)")
                _ = db.execute("INSERT INTO ticket_berth_releases VALUES (?, '1', ?)", (claim, str(self.repo.resolve())))
            with (mock.patch("scripts.direct.phase_reservation.phase_claim_holders",
                             return_value={claim: self.repo.resolve() / "different"}),
                  mock.patch.object(copy, "_release_berth_claim") as refused):
                self.assertEqual(copy.retry_merged_berth_releases(), (
                    f"ticket 1: holder releases stay pending: the holder release and phase or ticket record disagree about the holder of {claim}",
                ))
                refused.assert_not_called()
            with (mock.patch("scripts.direct.phase_reservation.holder_path", return_value=self.repo.resolve() / "moved"),
                  mock.patch.object(copy, "_release_berth_claim") as changed):
                self.assertEqual(copy.retry_merged_berth_releases(), (
                    f"ticket 1: berth holder release stays pending: {self.repo.resolve()}: the saved holder path changed",
                ))
                changed.assert_not_called()
            with (mock.patch("scripts.direct.phase_reservation.phase_claim_holders", return_value={}),
                  mock.patch("scripts.direct.phase_reservation.release_claim", side_effect=OSError("busy")),
                  mock.patch("scripts.direct.phase_reservation.lifecycle", return_value="outstanding")):
                self.assertEqual(copy.retry_merged_berth_releases(), (
                    f"ticket 1, holder {self.repo.resolve()}: reservation {claim} stays held: busy",
                ))
            with (mock.patch("scripts.direct.phase_reservation.phase_claim_holders", return_value={}),
                  mock.patch.object(copy, "_release_berth_claim", side_effect=[
                      style_ledger.HeldReservationRelease("busy", True),
                      style_ledger.HeldReservationRelease("released", False)]) as release):
                self.assertEqual(copy.retry_merged_berth_releases(), ("busy",))
                self.assertEqual(copy.retry_merged_berth_releases(), ())
                self.assertEqual(copy.retry_merged_berth_releases(), ())
                self.assertEqual(release.call_count, 2)
            replies.append(self._held_output(copy))
            self.assertEqual(replies[-1][0], 0)
            return replies[-1]

        def settled(copy: style_ledger.Ledger) -> object:
            self.assertEqual(copy.ticket_merge("1"), ())
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("CREATE TABLE ticket_berth_releases (reservation TEXT PRIMARY KEY, ticket TEXT, worktree TEXT)")
                _ = db.execute("INSERT INTO ticket_berth_releases VALUES (?, '1', ?)", (claim, str(self.repo.resolve())))
            with (mock.patch("scripts.direct.phase_reservation.phase_claim_holders", return_value={}),
                  mock.patch("scripts.direct.phase_reservation.release_claim", side_effect=OSError("lost reply")),
                  mock.patch("scripts.direct.phase_reservation.lifecycle", return_value="released_after_checkpoint")):
                self.assertEqual(copy.release_merged_reservations(), (style_ledger.HeldReservationRelease(
                    f"ticket 1, holder {self.repo.resolve()}: reservation {claim}: already released", False, holder_claim=True),))
                self.assertEqual(copy.release_merged_reservations(), ())
            return copy.ticket_get("1")

        self.compare_ticket_writers(seed, ("merge", "berth-finish-release"), settled,
                                    proves=("merge", "berth-finish-release"))
        self.compare_ticket_writers(seed, ("merge", "merge", "berth-finish-release"), exercise,
                                    proves=("merge", "berth-finish-release"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_empty_catalog(self) -> None:
        self._use_reader_protocol()
        self.set_tip(self.initial_tip)
        with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              closing(style_ledger.open_ledger(self.repo)) as ledger):
            with mock.patch.object(_rule_request, "read", wraps=_rule_request.read) as read:
                self.assertEqual(ledger.rule_counts(style_ledger.WholeRepository()), ())
                read.assert_not_called()
            rule = self.rule("added")
            counts, = ledger.rule_counts(style_ledger.WholeRepository())
            self.assertEqual(counts.rule_id, rule)
            with self.assertRaisesRegex(style_ledger.LedgerError, "unknown rule"):
                _ = tuple(ledger.cells(rule="missing"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_summary(self) -> None:
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        replies: list[style_ledger.StyleLedgerSummary] = []
        outputs: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            self._check_writer_rollback(copy, "INSERT ON handoffs", lambda: copy.handoff_add(self.initial_tip))
            copy.handoff_add(self.initial_tip)
            copy.handoff_add(self.initial_tip)
            replies.append(copy.summary())
            self.assertEqual(replies[-1], copy.summary())
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                result = self.cli("status")
                self.assertEqual(result.returncode, 0)
                outputs.append((result.returncode, result.stdout, result.stderr))
            return outputs[-1], replies[-1]

        self.compare_ticket_writers(ledger, ("handoff",) * 3, exercise,
                                    proves=("handoff/add", "decide-summary"))
        self.assertEqual(replies[0], replies[1])
        self.assertEqual(outputs[0], outputs[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_status(self) -> None:
        from scripts.production import style_units

        seed = self.ledger()
        style_ledger.record_refill(self.repo, "names", "saved")
        deadline = style_ledger.SplitDeadline(60, 1, lambda: 0.0)
        split = style_ledger.RecordedSplit(3, 2, 1, 0, "2026-12-20T00:00:00+00:00")

        def exercise(copy: style_ledger.Ledger) -> object:
            style_ledger.require_split_table(copy.database)
            state = self.root / "run-references" / copy.database.stem
            database = state / "old" / "ledger.sqlite"
            database.parent.mkdir(parents=True)
            run = self.root / "run_100%"
            with closing(sqlite3.connect(database)) as db, db:
                _ = db.executescript("""
                    CREATE TABLE tickets(id TEXT, reservation_session_dir TEXT);
                    CREATE TABLE ticket_publications(ticket TEXT, session_dir TEXT);
                    CREATE TABLE pending_ticket_drops(ticket TEXT, run TEXT, phase_run TEXT);
                    CREATE TABLE ticket_berth_claims(ticket TEXT, reservation TEXT, released INTEGER);
                    CREATE TABLE ticket_berth_claim_work(reservation TEXT, directory TEXT);
                """)
                _ = db.executemany("INSERT INTO tickets VALUES (?,?)", [("3", str(run)), ("4", f"{run}-other")])
                _ = db.execute("INSERT INTO ticket_publications VALUES ('1',?)", (str(run),))
                _ = db.execute("INSERT INTO pending_ticket_drops VALUES ('3','',?)", (str(run / "phase"),))
                _ = db.executemany("INSERT INTO ticket_berth_claims VALUES (?,?,?)", [("2", "open", 0), ("5", "done", 1)])
                _ = db.executemany("INSERT INTO ticket_berth_claim_work VALUES (?,?)",
                                   [(claim, str(run / "phase")) for claim in ("open", "done")])
            before = database.read_bytes()
            with self.assertRaisesRegex(style_ledger.LedgerError, "schema below 25"):
                style_ledger.require_split_table(database)
            with mock.patch.dict(os.environ, {"STYLE_LEDGER_STATE_DIR": str(state)}):
                self.assertEqual(style_ledger.tickets_naming_run(run), ["1", "2", "3"])
                self.assertEqual(style_ledger.tickets_naming_run(run / "phase"), ["2", "3"])
            self.assertEqual(database.read_bytes(), before)
            self.assertIsInstance(copy.tip_seen(self.initial_tip), style_ledger.UnseenTip)
            copy.tip_done(self.initial_tip, "own hand-off")
            copy.tip_done(self.initial_tip)
            self.assertEqual(copy.tip_seen(self.initial_tip), "own hand-off")

            def save() -> None:
                style_ledger.record_split_at(copy.database, "names", split, deadline=deadline)

            self._check_writer_rollback(copy, "UPDATE ON refill_results", save)
            save()
            save()
            with closing(sqlite3.connect(copy.database)) as db:
                self.assertEqual(db.execute(
                    "SELECT outcome,split_at,ready,changed,structure,other FROM refill_results WHERE unit='names'"
                ).fetchone(), ("saved", split.measured_at, 3, 2, 1, 0))
            return copy.tip_seen(self.initial_tip)

        self.compare_ticket_writers(seed, ("tip-done",) * 2 + ("split",) * 3, exercise,
                                    proves=("tip-done", "split", "decide-shared/seen", "decide-shared/run_references",
                                            "decide-shared/require_split_table"))

        legacy = self.root / "legacy-report.sqlite"
        with closing(sqlite3.connect(legacy)) as db, db:
            _ = db.executescript("""
                CREATE TABLE tickets(id TEXT,unit TEXT,kind TEXT,family TEXT,rule TEXT,crate TEXT,files TEXT,
                                     sites TEXT,rules TEXT,finding_ids TEXT,state TEXT,created_at TEXT,updated_at TEXT);
                CREATE TABLE held_findings(proposal TEXT,state TEXT,build_ticket TEXT,updated_at TEXT);
                CREATE TABLE rule_texts(blob TEXT,text BLOB);
                CREATE TABLE refill_results(unit TEXT,at TEXT,outcome TEXT,ready INTEGER,changed INTEGER,
                                            structure INTEGER,other INTEGER,split_at TEXT);
                INSERT INTO refill_results VALUES ('unit','','',3,2,1,0,'2026-12-20T00:00:00+00:00');
                INSERT INTO held_findings VALUES ('missing','built','1','2026-11-01T00:00:00+00:00');
                INSERT INTO held_findings VALUES ('missing','built','2','2026-11-01T00:00:00+00:00');
            """)
            _ = db.executemany("""INSERT INTO tickets VALUES (?, 'unit','read','names','','.','[]','[]','[]','[]',
                                                              ?, 'start','2026-12-20T00:00:00+00:00')""",
                               [("1", "merged"), ("3", "assigned"), ("2", "checkpointed")])
        before = legacy.read_bytes()
        reports: list[style_units.LedgerSnapshot] = []
        for source in (style_config.ReaderSource.PYTHON, style_config.ReaderSource.RUST):
            with mock.patch.object(style_config, "ticket_source", return_value=source):
                reports.append(style_units.read_snapshot(legacy, datetime.fromisoformat(split.measured_at), self.root, {}))
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(reports[1].tickets["unit"].id, "2")
        self.assertEqual(reports[1].splits["unit"], split)
        self.assertEqual(reports[1].counts["names"].recent, 1)
        self.assertEqual(legacy.read_bytes(), before)

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_decisions(self) -> None:
        seed = self.ledger()
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            replies.append([])
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                for tip in (self.initial_tip, "not-a-commit", self.initial_tip):
                    result = self.cli("set-tip", "--tip", tip, success=tip == self.initial_tip)
                    self.assertEqual(result.returncode, 0 if tip == self.initial_tip else 2)
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
            self._check_writer_rollback(copy, "UPDATE ON sync", lambda: copy.set_tip(self.initial_tip))
            self.assertFalse(copy.selection_version()[2])
            with copy.selection_write():
                self.assertTrue(copy.selection_version()[2])
                self.assertEqual(copy.selection_revision(), copy.revision())
            with self.assertRaises(style_ledger.LedgerError) as refusal, copy.git_operation("outer"), copy.git_operation("inner read"):
                raise self.git_read_failure()
            self.assertEqual(str(refusal.exception), "outer (read): git rev-parse failed (exit 128)")
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("DELETE FROM ledger_revision")
            with self.assertRaisesRegex(style_ledger.LedgerError, "ledger_revision: missing row 1"):
                _ = copy.selection_revision()
            with self.assertRaisesRegex(style_ledger.LedgerError, "the ledger has no revision"):
                _ = copy.revision()
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("INSERT INTO ledger_revision VALUES (1,1)")
            split = style_ledger.RecordedSplit(3, 2, 1, 0, "2026-12-20T00:00:00+00:00")
            for checks in range(4):
                clock = iter([0.0] * checks + [60.0])
                deadline = style_ledger.SplitDeadline(60, 1, lambda: next(clock))
                before = self.ledger_contents(copy)
                with self.assertRaisesRegex(style_ledger.SplitTimedOut, "time limit of 1 min reached"):
                    style_ledger.record_split_at(copy.database, "names", split, deadline=deadline)
                self.assertEqual(self.ledger_contents(copy), before)
            with closing(sqlite3.connect(copy.database)) as peer:
                _ = peer.execute("BEGIN IMMEDIATE")
                with self.assertRaisesRegex(style_ledger.SplitTimedOut, "time limit of 1 min reached"):
                    style_ledger.record_split_at(copy.database, "names", split,
                                                 deadline=style_ledger.SplitDeadline(0.001, 1, lambda: 0.0))
            return replies[-1]

        self.compare_ticket_writers(seed, ("set-tip",) * 3 + ("split",), exercise,
                                    proves=("set-tip", "decide-sync"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_sync_branch(self) -> None:
        seed = self.ledger()
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            replies.append([])
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                for branch in ("main", "main", "bad..branch"):
                    result = self.cli("set-tip", "--tip", "HEAD", "--style-branch", branch, success=branch == "main")
                    self.assertEqual(result.returncode, 0 if branch == "main" else 2)
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
            before = copy.revision()
            copy.ensure_synced_tip(self.initial_tip, "refs/heads/main")
            self.assertEqual(copy.revision(), before)
            self._check_writer_rollback(copy, "UPDATE ON sync", lambda: copy.set_tip("HEAD"))
            return replies[-1]

        self.compare_ticket_writers(seed, ("set-tip",) * 3, exercise,
                                    proves=("set-tip", "decide-sync"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_waits(self) -> None:
        first, _second = self.fixed_style_units()
        seed = self.ledger()
        seed.wait_for_sync(str(first.id))
        self.compare_ticket_writers(seed, (), lambda copy: copy.sync_waits(), read_only=True,
                                    proves=("decide-shared/waits",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_sync(self) -> None:
        first, _second = self.fixed_style_units()
        unit = str(first.id)
        ledger = self.ledger()
        tokens = tuple(uuid.uuid4() for _ in range(3))

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.set_tip(self.initial_tip, "main")
            before = copy.revision()
            copy.ensure_synced_tip(self.initial_tip, "main")
            self.assertEqual(copy.revision(), before)
            with mock.patch.object(style_ledger, "_now", return_value="2099-01-01T00:00:00+00:00"):
                copy.set_tip(self.initial_tip)
            self.assertEqual(copy.synced_at().year, 2099)
            self.assertNotEqual(copy.revision(), before)
            with mock.patch("scripts.style.style_ledger.uuid.uuid4", side_effect=tokens[:2]):
                copy.wait_for_sync(unit)
                wait, = copy.sync_waits()
                copy.wait_for_sync(unit)
            copy.acknowledge_sync_wait(replace(wait, token="stale"))
            self.assertEqual(copy.sync_waits(), (wait,))
            copy.acknowledge_sync_wait(wait)
            self.assertEqual(copy.sync_waits(), ())
            with mock.patch("scripts.style.style_ledger.uuid.uuid4", return_value=tokens[2]):
                copy.wait_for_sync(unit)
            copy.clear_sync_wait(unit)
            self.assertEqual(copy.sync_waits(), ())
            return wait

        self.compare_ticket_writers(ledger, ("set-tip", "set-tip", "wait-sync", "wait-sync",
                                             "ack-sync", "ack-sync", "wait-sync", "clear-sync"), exercise,
                                    proves=("set-tip", "wait-sync", "ack-sync", "clear-sync", "decide-shared/waits"))

        def wake(copy: style_ledger.Ledger) -> object:
            with mock.patch("scripts.style.style_ledger.uuid.uuid4", return_value=tokens[0]):
                copy.wait_for_sync(unit)
            wait, = copy.sync_waits()
            route = style_config.StyleShowrunnerRoute("main", "main", self.root, self.repo)
            config = style_config.StyleRepositoryConfig((style_config.StyleUnitAssignment(first.name, ()),), route)
            production = style_sync.ConfiguredStyleProduction("sample", config)
            director = style_sync.WaitingUnitDirector(first.name, "session:unit")
            with (mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)),
                  mock.patch.object(style_sync, "sync_productions", return_value=(production,)),
                  mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as send):
                for roster, reason in (((), "no live director"), ((director, director), "2 directors")):
                    output = io.StringIO()
                    with mock.patch.object(style_sync, "_waiting_directors", return_value=roster), redirect_stdout(output):
                        style_sync.wake_waiters(self.repo, "1")
                    self.assertIn(reason, output.getvalue())
                    self.assertEqual(copy.sync_waits(), (wait,))
                    send.assert_not_called()
                with mock.patch.object(style_sync, "_waiting_directors", return_value=(director,)):
                    style_sync.wake_waiters(self.repo, "1")
                    style_sync.wake_waiters(self.repo, "1")
                send.assert_called_once()
                self.assertEqual(copy.sync_waits(), ())
            return wait

        self.compare_ticket_writers(ledger, ("wait-sync", "ack-sync"), wake,
                                    proves=("wait-sync", "ack-sync"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_candidate_cli(self) -> None:
        seed, _, _ = self.removed_ticket()
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            replies.append([])
            for line, idea in ((0, "idea"), (1, "  "), (1, "two\nlines"), (1, "two\u2028lines"), (1, "\x1f")):
                with self.assertRaisesRegex(style_ledger.LedgerError, "candidate requires a positive line and one line of text"):
                    copy.record_candidate("missing", self.sources[0], line, idea)
            self._check_writer_rollback(copy, "INSERT ON rule_candidates",
                                        lambda: copy.record_candidate("1", self.sources[0], 1, "idea"))
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                for ticket, site, idea, code in (
                    ("missing", "src/a.rs:1", "idea", 2), ("1", "../a.rs:1", "idea", 2),
                    ("1", "/a.rs:1", "idea", 2), ("1", "src/a.rs:0", "idea", 2),
                    ("1", "src/a.rs:1", " ", 2), ("1", "src/a.rs:1", "two\nlines", 2),
                    ("1", "./src//a.rs:1", "idea", 0), ("1", "src/a.rs:1", "idea", 0),
                ):
                    before = self.ledger_contents(copy)
                    result = self.cli("candidate", "--ticket", ticket, "--site", site, "--idea", idea, success=not code)
                    self.assertEqual(result.returncode, code, result.stderr)
                    replies[-1].append((code, result.stdout, result.stderr))
                    if code:
                        self.assertEqual(self.ledger_contents(copy), before)
            self.assertEqual(len(copy.rule_candidates()), 1)
            return replies[-1]

        self.compare_ticket_writers(seed, ("candidate",) * 3, exercise,
                                    proves=("candidate", "decide-record-candidate"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_candidate_owner(self) -> None:
        seed, _, _ = self.removed_ticket()
        replies: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            self._check_writer_rollback(copy, "INSERT ON rule_candidates",
                                        lambda: copy.record_candidate("1", self.sources[0], 1, "idea"))
            with mock.patch.object(copy, "_candidate_snapshot", side_effect=AssertionError("candidate started a reader")):
                for path in (self.sources[0], "./" + self.sources[0]):
                    copy.record_candidate("1", path, 1, "idea")
            self.assertEqual(len(copy.rule_candidates()), 1)
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                result = self.cli("candidate", "--ticket", "missing", "--site", "a.rs:1", "--idea", "idea", success=False)
                self.assertEqual(result.returncode, 2)
                replies.append((result.returncode, result.stdout, result.stderr))
            self.assertEqual(copy.drop_candidates("idea"), 1)
            return replies[-1]

        self.compare_ticket_writers(seed, ("candidate",) * 3 + ("drop-candidates",), exercise,
                                    proves=("candidate", "drop-candidates"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_candidates(self) -> None:
        ledger, _, _ = self.removed_ticket()
        idea = "Check the name."

        def exercise(copy: style_ledger.Ledger) -> object:
            for _ in range(2):
                for path in self.sources[:2]:
                    copy.record_candidate("1", path, 1, idea)
            self.assertEqual(len(copy.rule_candidates()), 2)
            self._check_writer_rollback(copy, "DELETE ON rule_candidates", lambda: copy.drop_candidates(idea))
            self.assertEqual(copy.drop_candidates(idea), 2)
            with self.assertRaisesRegex(style_ledger.LedgerError, "no rule candidate"):
                _ = copy.drop_candidates(idea)
            copy.record_candidate("1", self.sources[0], 2, "Another idea.")
            return copy.rule_candidates()

        self.compare_ticket_writers(ledger, ("candidate",) * 4 + ("drop-candidates",) * 3 + ("candidate",), exercise,
                                    proves=("candidate", "drop-candidates"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_refill_facts(self) -> None:
        rule = self.rule("listed", "tier: B\nfamily: names\ninput_scope: file\npre_filter: value\n")
        seed = self.ledger()

        def exercise(copy: style_ledger.Ledger) -> object:
            def refresh() -> None:
                copy.set_tip(self.initial_tip, "main")

            self._check_writer_rollback(copy, "INSERT ON refill_candidates", refresh)
            refresh()
            sites = copy.listed_sites(rule)
            self.assertIn(self.sources[0], {site.path for site in sites})
            with closing(style_ledger.Ledger(self.repo, copy.database)) as reopened:
                reopened.set_tip(self.initial_tip, "main")
                self.assertEqual(reopened.listed_sites(rule), sites)
            return sites

        self.compare_ticket_writers(seed, ("listed-sites", "set-tip") * 2, exercise,
                                    proves=("listed-sites", "set-tip"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_footprints(self) -> None:
        seed, _, held = self.site_fixture(source="fn work() {}\n", line=1, before="work")
        finding = replace(held, before="crate::work", after="crate::task")
        tip = self.commit_tip(seed, {"docs/reference.md": "crate::work\n"})
        seed.finding_need(finding.finding_id, self.sources[2])
        results: list[tuple[str, ...]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.tip_done(tip)

            def read() -> tuple[str, ...]:
                edits = style_plan.EditedFiles(self.repo, copy, style_plan.NoUnitBranch())
                edits.prepare((finding,))
                return edits.of(finding)

            self._check_writer_rollback(copy, "INSERT ON refill_findings", read)
            def change_source() -> refill_findings.FindingFootprint:
                with closing(sqlite3.connect(copy.database)) as peer, peer:
                    _ = peer.execute("UPDATE refill_tables SET version=version+1 WHERE source_table='held_findings'")
                return refill_findings.FindingFootprint(("stale.rs",), ())

            for inputs in (("work",), ("task",)):
                proof = refill_findings.FindingFootprint((finding.path,), ())
                self.assertEqual(copy.finding_footprint(finding, "identity", inputs, lambda: proof), proof)
                self.assertEqual(copy.stored_finding_footprint(finding, "identity", inputs), proof)
                self.assertIsInstance(copy.stored_finding_footprint(finding, "identity", ()), refill_inputs.UnstoredFact)
            _ = copy.finding_footprint(finding, "race", (), change_source)
            self.assertIsInstance(copy.stored_finding_footprint(finding, "race", ()), refill_inputs.UnstoredFact)
            for kind, after, suffix in (("restructure", "Extract helpers into part.rs", "part.rs"),
                                        ("rename", "Rename a.rs to moved.rs", "moved.rs")):
                changed = replace(finding, kind=cast(style_ledger.FindingKind, kind), after=after)
                edits = style_plan.EditedFiles(self.repo, copy, style_plan.NoUnitBranch())
                self.assertIn(str(Path(finding.path).with_name(suffix)), edits.of(changed))
            results.extend((read(), read()))
            self.assertIn("docs/reference.md", results[-1])
            self.assertIn(self.sources[2], results[-1])
            self.assertEqual(results[-1], results[-2])
            return results[-2:]

        self.compare_ticket_writers(seed, ("tip-done",), exercise,
                                    proves=("lookup-footprint", "save-footprint"))
        self.assertEqual(results[:2], results[2:])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_cell_reads(self) -> None:
        self._use_reader_protocol()
        seed = self.ledger()
        results: list[list[tuple[refill_cells.CellState, str]]] = []
        for rust in (False, True):
            with closing(sqlite3.connect(self.root / f"cells-{rust}.sqlite")) as db:
                with closing(sqlite3.connect(seed.database)) as original:
                    original.backup(db)
                if rust:
                    _ = style_reader.TicketWriter(db)
                facts = refill_facts.RefillFacts(db, "store", "catalog", rust=rust)
                calls: list[str] = []
                db.set_trace_callback(calls.append)
                for _round in range(2):
                    cells = refill_cells.JudgmentCells(facts, "synced")
                    calls.clear()
                    results.append([cells.result(
                        "rule", f"{index}.rs", lambda _: "identity", lambda _: True,
                        lambda: ("open", ""), lambda: refill_cells.CellDependencies(()),
                        crate="alpha", family="names", tier="C") for index in range(32)])
                    self.assertEqual(sum("lookup-cells" in call for call in calls), int(rust))
                self.assertEqual(results[-1], results[-2])
                for transaction in (False, True):
                    if transaction:
                        _ = db.execute("BEGIN IMMEDIATE")
                    reader = refill_cells.JudgmentCells(facts, "synced")
                    calls.clear()
                    for _scan in range(2):
                        for index in range(32):
                            self.assertEqual(reader.result(
                                "rule", f"{index}.rs", lambda _: "identity", lambda _: True,
                                lambda: ("stale", ""), lambda: refill_cells.CellDependencies(()),
                                crate="alpha", family="names", tier="C"), ("open", ""))
                    reads = [sql for sql in calls if "FROM refill_cells" in sql]
                    self.assertEqual(len(reads), 1 if rust and not transaction else 64)
                    if transaction:
                        self.assertTrue(all("consumer_key=?" in sql or "consumer_key='" in sql for sql in reads))
                        db.rollback()
                observed = refill_cells.JudgmentCells(facts, "synced")

                def read() -> tuple[refill_cells.CellState, str]:
                    return observed.result("rule", "0.rs", lambda _: "identity", lambda _: True,
                                           lambda: ("open", ""), lambda: refill_cells.CellDependencies(()),
                                           crate="alpha", family="names", tier="C")

                self.assertEqual(read(), ("open", ""))
                with db:
                    _ = db.execute("UPDATE refill_cells SET verdict='held' WHERE path='0.rs'")
                self.assertEqual(read(), ("open", "held"))
                with closing(sqlite3.connect(self.root / f"cells-{rust}.sqlite")) as peer, peer:
                    _ = peer.execute("UPDATE refill_cells SET verdict='clean' WHERE path='0.rs'")
                self.assertEqual(read(), ("open", "clean"))
                _ = db.execute("BEGIN IMMEDIATE")
                _ = db.execute("UPDATE refill_cells SET dirty_version=1 WHERE path='0.rs'")
                self.assertEqual(read(), ("open", ""))
                _ = db.execute("SAVEPOINT nested")
                _ = db.execute("UPDATE refill_cells SET verdict='held' WHERE path IN ('0.rs','1.rs')")
                self.assertEqual(read(), ("open", "held"))
                _ = db.execute("ROLLBACK TO nested")
                self.assertEqual(observed.result(
                    "rule", "1.rs", lambda _: "identity", lambda _: True,
                    lambda: ("stale", ""), lambda: refill_cells.CellDependencies(()),
                    crate="alpha", family="names", tier="C"), ("open", ""))
                db.rollback()
                self.assertEqual(read(), ("open", "clean"))
        self.assertEqual(results[:2], results[2:])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_line_counts(self) -> None:
        paths = ("first.txt", "same.txt", "empty.txt", "third.txt")
        for path, text in zip(paths, ("a\r\nb\rc\u2028", "a\r\nb\rc\u2028", "", "z\x85x"), strict=True):
            self.write(path, text)
        _ = (self.repo / "bad.txt").write_bytes(b"valid\n\xff")
        tip = self.commit("Include duplicate blobs and invalid UTF-8")
        seed = self.ledger()
        failures: list[tuple[str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.tip_done(tip)
            with self.assertRaises(UnicodeDecodeError) as invalid:
                _ = copy.line_counts(tip, (*paths, "bad.txt"))
            self.assertEqual(invalid.exception.start, 6)

            def count() -> None:
                with copy.selection_write(), copy.selection_effect():
                    _ = copy.line_counts(tip, paths)

            self._check_writer_rollback(copy, "INSERT ON refill_objects", count)
            with mock.patch.object(_rule_request, "read", wraps=_rule_request.read) as request:
                for _ in range(2):
                    self.assertEqual(copy.line_counts(tip, paths), dict(zip(paths, (3, 3, 0, 2), strict=True)))
                calls = [call for call in request.call_args_list if call.args[0] == "line_counts"]
                self.assertEqual(len(calls), int(style_config.ticket_source() is style_config.ReaderSource.RUST))
            with self.assertRaises(style_ledger.GitReadFailed) as missing:
                _ = copy.line_counts(tip, ("missing.txt",))
            failures.append((str(invalid.exception), str(missing.exception)))
            return failures[-1]

        self.compare_ticket_writers(seed, ("tip-done",), exercise,
                                    proves=("lookup-counts", "save-counts"))
        self.assertEqual(failures[0], failures[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_refill_cells(self) -> None:
        rule = self.rule("refill")
        extra = "crates/alpha/src/café.rs"
        self.write(extra, "pub fn café() {}\n")
        added = self.commit("Add a source with a non-ASCII name")
        results: list[tuple[tuple[style_ledger.Cell, ...], dict[str, int]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.tip_done(tip)
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                def save() -> None:
                    style_ledger.record_refill(self.repo, "names", "ready")

                self._check_writer_rollback(copy, "INSERT ON refill_results", save)
                save()
                save()
            self._check_coverage_rollback(copy, lambda: tuple(copy.cells()))
            shared = tip == added and style_config.ticket_source() is style_config.ReaderSource.RUST
            with (_rule_request.session() if shared else nullcontext(),
                  mock.patch.object(_rule_request, "read", wraps=_rule_request.read) as request):
                for _ in range(2):
                    results.append((tuple(copy.cells()), copy.line_counts(tip, paths)))
                if shared:
                    self.assertIn("ticket_coverage", [call.args[0] for call in request.call_args_list])
            self.assertEqual(results[-2], results[-1])
            if style_config.ticket_source() is style_config.ReaderSource.RUST:
                self.assertFalse(any(map(_python_coverage_fact, self.ledger_contents(copy))))
            with copy.selection_write(), copy.selection_effect():
                self.assertEqual(tuple(copy.cells()), results[-1][0])
            with closing(sqlite3.connect(copy.database)) as db:
                for table in ("refill_cells", "refill_cell_ancestors", "refill_objects", "refill_results"):
                    self.assertIsNotNone(cast(tuple[int] | None, db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()))
            return results[-2:]

        for tip, paths in ((self.initial_tip, tuple(self.sources)), (added, (*self.sources, extra))):
            with self.subTest(tip=tip):
                self.set_tip(tip)
                self.record(rule, self.sources[0], tip)
                seed = self.ledger()
                results.clear()
                with (mock.patch.object(style_config, "refill_reader", side_effect=lambda: style_config.ticket_source())
                      if tip == added else nullcontext()):
                    self.compare_ticket_writers(seed, ("tip-done",) + ("save-result",) * 3, exercise, coverage=True,
                                                proves=("save-result",))
                self.assertEqual(results[:2], results[2:])
                if tip == added:
                    self.assertIn(extra, {cell.path for cell in results[-1][0]})
                    self.assertEqual(results[-1][1][extra], 1)

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_refresh(self) -> None:
        rule = self.rule("listed", "tier: B\nfamily: names\ninput_scope: file\npre_filter: value\n")
        seed = self.ledger()
        sites: list[tuple[style_ledger.ListedSite, ...]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            self._check_writer_rollback(copy, "INSERT ON listed_sites", lambda: copy.set_tip(self.initial_tip))
            copy.set_tip(self.initial_tip)
            first = copy.listed_sites(rule)
            self.assertIn(self.sources[0], {site.path for site in first})
            self.assertEqual(copy.listed_sites(rule), first)
            sites.append(first)
            return sites[-1]

        with mock.patch.object(style_config, "refill_membership", return_value=style_config.ReaderSource.RUST):
            self.compare_ticket_writers(seed, ("listed-sites", "listed-sites", "set-tip"), exercise,
                                        proves=("listed-sites", "set-tip", "save-partition"))
        self.assertEqual(sites[0], sites[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_membership(self) -> None:
        rule = self.rule("membership", "tier: B\nfamily: names\ninput_scope: file\npre_filter: value\n")
        seed = self.ledger()
        self.write(self.sources[0], "fn value() {}\n" * 2048)
        self.write("docs/readme.md", "Second tip\n")
        second = self.commit("Change the tip")
        differences: list[str] = []
        reply = {style_ledger.ListedSite(rule, self.sources[0], "crates/alpha", 77, "extra")}

        def exercise(copy: style_ledger.Ledger) -> object:
            log = copy.database.parent / style_ledger.MEMBERSHIP_DIFFERENCES
            offset = len(log.read_text()) if log.exists() else 0
            with mock.patch.object(copy, "_rust_listed_sites", return_value=reply):
                self._check_writer_rollback(copy, "INSERT ON listed_sites", lambda: copy.set_tip(self.initial_tip))
                for tip in (self.initial_tip, second):
                    copy.set_tip(tip)
                    self.assertEqual(set(copy.listed_sites(rule)), reply)
            differences.append(log.read_text()[offset:])
            self.assertEqual(differences[-1].count("  rust only "), 2)
            self.assertIn("  python only ", differences[-1])
            self.assertGreaterEqual(differences[-1].count("  python only "), 2048)
            return differences[-1]

        with mock.patch.object(style_config, "refill_membership", return_value=style_config.ReaderSource.RUST):
            self.compare_ticket_writers(seed, ("listed-sites",) + ("listed-sites", "set-tip") * 2, exercise,
                                        proves=("listed-sites", "set-tip", "lookup-membership"))
        self.assertEqual(differences[0], differences[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_listing(self) -> None:
        rule = self.rule("listed", "tier: B\nfamily: names\ninput_scope: file\npre_filter: value\n")
        _ = self.rule("unlisted")
        ledger = self.ledger()
        # Commit the independent refill cache before the listing transaction.
        ledger.set_tip(self.initial_tip, "main")

        def exercise(copy: style_ledger.Ledger) -> object:
            self._check_writer_rollback(copy, "INSERT ON listed_sites", lambda: copy.set_tip(self.initial_tip, "main"))
            for _ in range(2):
                copy.set_tip(self.initial_tip, "main")
                self.assertIn(self.sources[0], {site.path for site in copy.listed_sites(rule)})
            return copy.listed_sites(rule)

        self.compare_ticket_writers(ledger, ("listed-sites",) * 2 + ("set-tip",) * 2, exercise,
                                    proves=("listed-sites", "set-tip"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_workspace_runs(self) -> None:
        rule = self.rule("workspace", "tier: A\nmechanism: clippy\n")
        self.set_tip(self.initial_tip)
        seed = self.ledger()
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            def publish() -> None:
                copy.lint_record(self.initial_tip, "clippy", True, {self.sources[0]: 1})

            self._check_writer_rollback(copy, "INSERT ON lint_runs", publish)
            self.assertEqual({cell.state for cell in copy.cells(rule)}, {"open"})
            replies.append([])
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for _ in range(2):
                    publish()
                    self.assertEqual([cell.path for cell in copy.cells(rule) if cell.state == "stale"], [self.sources[0]])
                    counts, = copy.rule_counts(style_ledger.WholeRepository())
                    self.assertEqual(counts.stale, 1)
                    result = self.cli("status", "--json")
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
            return replies[-1]

        self.compare_ticket_writers(seed, ("lint",) * 3, exercise, coverage=True,
                                    proves=("lint", "decide-coverage/workspace"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_locked_lint(self) -> None:
        rule = self.rule("locked", "tier: A\nmechanism: clippy\n")
        self.set_tip(self.initial_tip)
        seed = self.ledger()
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            def publish() -> None:
                copy.lint_record(self.initial_tip, "clippy", True, {self.sources[0]: 1})

            self._check_writer_rollback(copy, "INSERT ON lint_runs", publish)
            replies.append([])
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for _ in range(2):
                    publish()
                    with copy.selection_write(), copy.selection_effect():
                        cells = tuple(copy.cells(rule))
                        self.assertEqual([cell.path for cell in cells if cell.state == "stale"], [self.sources[0]])
                    result = self.cli("status", "--json")
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
            return replies[-1]

        self.compare_ticket_writers(seed, ("lint",) * 3, exercise, coverage=True,
                                    proves=("lint", "decide-coverage/lint", "lookup-lint", "save-lint"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_lint_coverage(self) -> None:
        rule = self.rule("coverage", "tier: A\nmechanism: clippy\n")
        companion = self.rule("companion", "tier: A\nmechanism: clippy\n")
        formatting = self.rule("format", "tier: A\nmechanism: rustfmt\n")
        self.set_tip(self.initial_tip)
        seed = self.ledger()

        def exercise(copy: style_ledger.Ledger) -> object:
            with self.assertRaisesRegex(style_ledger.LedgerError, "diagnostic counts must be nonnegative"):
                copy.lint_record(self.initial_tip, "clippy", True, {"missing": -1})
            self._check_writer_rollback(copy, "INSERT ON lint_runs", lambda: copy.lint_record(self.initial_tip, "clippy", True, {}))
            self.assertEqual({cell.state for cell in copy.cells(rule)}, {"open"})
            for _ in range(2):
                copy.lint_record(self.initial_tip, "clippy", True, {self.sources[0]: 1})
                counts = next(row for row in copy.rule_counts(style_ledger.WholeRepository()) if row.rule_id == rule)
                self.assertEqual((counts.current, counts.stale), (len(self.sources) - 1, 1))

            expected_rows = copy.rule_counts(style_ledger.WholeRepository())
            counts = next(row for row in expected_rows if row.rule_id == rule)
            db = cast(sqlite3.Connection, getattr(copy, "_connection"))
            calls: list[str] = []
            with copy.selection_write():
                _ = db.execute("DELETE FROM refill_cells")
                self.ticket_sql = calls
                try:
                    for scan in range(2):
                        calls.clear()
                        with mock.patch.object(copy, "_ticket_coverage", wraps=getattr(copy, "_ticket_coverage")) as reader:
                            rows = copy.rule_counts(style_ledger.WholeRepository())
                        self.assertEqual(rows, expected_rows)
                        locked = next(row for row in rows if row.rule_id == rule)
                        sibling = next(row for row in rows if row.rule_id == companion)
                        self.assertEqual((sibling.current, sibling.stale), (len(self.sources) - 1, 1))
                        self.assertEqual(next(row.open for row in rows if row.rule_id == formatting), len(self.sources))
                        self.assertEqual(locked, counts)
                        self.assertEqual((locked.total, locked.complete), (len(self.sources), False))
                        if style_config.ticket_source() is style_config.ReaderSource.RUST:
                            self.assertEqual(sum("lint_states" in call.kwargs for call in reader.call_args_list), 1)
                            self.assertEqual(sum('decide-coverage' in sql and '"lint":' in sql for sql in calls), 2)
                            for action, expected in (("lookup-lint", 1), ("lookup-versions", 1 - scan), ("save-lint", 1 - scan)):
                                self.assertEqual(sum(action in sql for sql in calls), expected)
                finally:
                    self.ticket_sql = None
            return expected_rows

        self.compare_ticket_writers(seed, ("lint",) * 3, exercise, coverage=True,
                                    proves=("lint",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_lint(self) -> None:
        rule = self.rule("lint", "tier: A\nmechanism: clippy\n")
        ledger = self.ledger()

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.lint_record(self.initial_tip, "clippy", False, {rule: 1})
            self._check_writer_rollback(copy, "UPDATE ON lint_runs", lambda: copy.lint_record(self.initial_tip, "clippy", True, {}))
            for _ in range(2):
                copy.lint_record(self.initial_tip, "clippy", True, {})
            with closing(sqlite3.connect(copy.database)) as db:
                diagnostics = cast(list[tuple[int, str]], db.execute("SELECT passed,diagnostics_json FROM lint_runs").fetchall())
                self.assertEqual(diagnostics, [(1, "{}")])
            return diagnostics

        self.compare_ticket_writers(ledger, ("lint",) * 4, exercise,
                                    proves=("lint",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_coverage_retries_revision_changes(self) -> None:
        self._use_reader_protocol()
        rule = self.rule("revision")
        self.set_tip(self.initial_tip)
        self.record(rule, self.sources[0], self.initial_tip)
        read = _rule_request.read
        with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              closing(style_ledger.open_ledger(self.repo)) as ledger, closing(sqlite3.connect(ledger.database)) as peer):
            attempts = 0

            def change(operation: str, **inputs: object) -> dict[str, object]:
                nonlocal attempts
                reply = read(operation, **inputs)
                if operation == "ticket_coverage":
                    attempts += 1
                    with peer:
                        _ = peer.execute("DELETE FROM judgments WHERE rule=?", (rule,))
                return reply

            with mock.patch.object(_rule_request, "read", side_effect=change):
                counts, = ledger.rule_counts(style_ledger.WholeRepository())
                self.assertEqual((counts.current, counts.open), (0, len(self.sources)))
                self.assertEqual(attempts, 2)

            def conflict(operation: str, **inputs: object) -> dict[str, object]:
                reply = read(operation, **inputs)
                if operation == "ticket_coverage":
                    with peer:
                        _ = peer.execute("UPDATE ledger_revision SET revision=revision+1")
                return reply

            with mock.patch.object(_rule_request, "read", side_effect=conflict):
                with self.assertRaisesRegex(style_ledger.ChangedBeforeLock, "ledger changed during coverage"):
                    _ = tuple(ledger.cells())

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_refill_counts(self) -> None:
        _ = self.rule("counts")
        self._compare_counts(self.initial_tip, (*self.sources, self.sources[0]))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_mixed_counts(self) -> None:
        self.write("mixed.txt", "a\r\nb\x1c\x1d\x1e\x85\u2028\u2029last")
        tip = self.commit("Add all line separators")
        _ = self.rule("mixed")
        self._compare_counts(tip, (*self.sources, "mixed.txt", self.sources[0]), prime="mixed.txt")

    def _compare_counts(self, tip: str, paths: tuple[str, ...], *, prime: str = "") -> None:
        self.set_tip(tip)
        seed = self.ledger()
        replies: list[list[tuple[int, str, str]]] = []
        expected = {path: len((self.repo / path).read_text().splitlines()) for path in paths}

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.tip_done(tip)
            if prime:
                self.assertEqual(copy.line_counts(tip, (prime,)), {prime: 8})
            replies.append([])

            def count() -> None:
                with copy.selection_write(), copy.selection_effect():
                    _ = copy.line_counts(tip, paths)

            self._check_writer_rollback(copy, "INSERT ON refill_objects", count)
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for _ in range(2):
                    self.assertEqual(copy.line_counts(tip, paths), expected)
                    result = self.cli("status", "--json")
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
            return replies[-1]

        self.compare_ticket_writers(seed, ("tip-done",), exercise, coverage=True,
                                    proves=("lookup-counts", "save-counts"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_crate_status(self) -> None:
        self._use_reader_protocol()
        _ = self.rule("crate-status", "tier: A\nmechanism: clippy\n")
        self.set_tip(self.initial_tip)
        with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              closing(style_ledger.open_ledger(self.repo)) as ledger,
              mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(ledger)),
              mock.patch.object(_rule_request, "read", wraps=_rule_request.read) as read):
            result = self.cli("status", "--crate", "crates/alpha")
            self.assertIn("crate-status", result.stdout)
            self.assertEqual([call.args[0] for call in read.call_args_list], ["ticket_coverage"])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_coverage_cli(self) -> None:
        rule = self.rule("cli-coverage")
        self.set_tip(self.initial_tip)
        self.record(rule, self.sources[0], self.initial_tip)
        seed = self.ledger()
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.tip_done(self.initial_tip)
            replies.append([])
            self._check_coverage_rollback(copy, lambda: copy.rule_counts(style_ledger.WholeRepository()))
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for _ in range(2):
                    for flags in (("--json",), ("--crate", "crates/alpha"), ("--rule", "unknown")):
                        result = self.cli("status", *flags, success="unknown" not in flags)
                        replies[-1].append((result.returncode, result.stdout, result.stderr))
            self.assertEqual(replies[-1][:3], replies[-1][3:])
            self.assertIn("unknown rule", replies[-1][-1][2])
            self.assertEqual(copy.rule_counts(style_ledger.WholeRepository())[0].current, 1)
            return replies[-1]

        self.compare_ticket_writers(seed, ("tip-done",), exercise, coverage=True,
                                    proves=("decide-coverage/history", "decide-coverage/members"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_locked_history(self) -> None:
        rule = self.rule("locked")
        path = self.sources[0]
        partial = self.rule("partial", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
                            + "  kind: regex\n  pattern: absent_marker\n  surface: partial\n  uncovered: other names\n")
        self.set_tip(self.initial_tip)
        self.record(rule, path, self.initial_tip)
        self.write(path, "pub fn later() {}\n")
        self.set_tip(self.commit("Change the judged file"))
        seed = self.ledger()
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.tip_done(self.initial_tip)
            db = cast(sqlite3.Connection, getattr(copy, "_connection"))
            replies.append([])
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for _ in range(2):
                    with copy.selection_write():
                        cells = tuple(copy.cells(rule))
                        self.assertEqual([c.path for c in copy.judged_at_base(cells, self.initial_tip)], [path])
                        with self.assertRaisesRegex(RuntimeError, "undo"), copy.selection_effect():
                            _ = db.execute("DELETE FROM judgments WHERE rule=? AND path=?", (rule, path))
                            self.assertFalse(copy.judged_at_base(cells, self.initial_tip))
                            self.assertTrue(all(c.state == "open" for c in copy.cells(rule)))
                            raise RuntimeError("undo")
                        self.assertEqual(tuple(copy.cells(rule)), cells)
                        component = partial + "#uncovered"
                        self.assertEqual({row.rule for row in copy.cells(component)}, {component})
                        with self.assertRaisesRegex(style_ledger.LedgerError, "unknown rule"):
                            _ = tuple(copy.cells(rule + "#uncovered"))
                        parent = self.cli("status", "--rule", component)
                        replies[-1].append((parent.returncode, parent.stdout, parent.stderr))
                        result = self.cli("status", "--json")
                        replies[-1].append((result.returncode, result.stdout, result.stderr))
            return replies[-1]

        self.compare_ticket_writers(seed, ("tip-done", "listed-sites"), exercise, coverage=True,
                                    proves=("decide-coverage/counts", "decide-coverage/history"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_judgment_history(self) -> None:
        rule = self.rule("history")
        path, current = self.sources[:2]
        self.set_tip(self.initial_tip)
        for source in (path, current):
            self.record(rule, source, self.initial_tip)
        self.write(path, "pub fn changed() {}\n")
        self.set_tip(self.commit("Change one judged input"))
        self.write(current, (self.repo / current).read_text() + "\n// New comment\n")
        self.write("rustfmt.toml", '[format]\nignore = ["**/other.rs", "generated/", "skip[0-9].rs"]\n')
        self.write("skip2.rs", "fn skipped() {}\n")
        self.write("other.rs", "fn other() {}\n")
        self.write("generated/file.rs", "fn generated() {}\n")
        self.write("crates/alpha/inner/Cargo.toml", '[package]\nname = "inner"\n')
        self.write("crates/alpha/Cargo.toml", '[package]\nname = "alpha"\n[dependencies.inner]\npath = "inner"\n')
        commented = self.commit("Add a comment and inventory inputs")
        seed = self.ledger()

        restored = self.sources[2]
        with closing(sqlite3.connect(seed.database)) as db, db:
            for commit, verdict, generation in ((self.initial_tip, "clean", -1), (commented, "removed", 0)):
                inserted = db.execute(
                    'INSERT INTO judgments(rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,'
                    + 'verdict_detail,ticket,worker,recorded_at,generation) '
                    + 'SELECT rule,rule_blob,input_scope,input_fingerprint,?,?,?,verdict_detail,ticket,worker,recorded_at,? '
                    + 'FROM judgments WHERE rule=? AND path=?',
                    (restored, commit, verdict, generation, rule, current))
                self.assertEqual(inserted.rowcount, 1)

        case = self

        class History(style_ledger.Ledger):
            def check(self) -> None:
                definition = self._rule(rule)
                tip = self._synced_tip()
                case.assertEqual([row.verdict for row in self._judgments(rule, restored)], ["removed"])
                for name, expected in ((path, "stale"), (current, "current"), (restored, "open")):
                    case.assertEqual(self._judgment_state(definition, name, tip)[0], expected)
                inventory = self._tip(commented)
                case.assertEqual(inventory.crate("crates/alpha/inner/src/lib.rs"), "crates/alpha/inner")
                case.assertEqual(inventory.crate("README.md"), ".")
                case.assertEqual(inventory.rust_files, (path, case.sources[2]))
                case.assertEqual(self.rust_files("crates/alpha"), (path, current))
                row = self._judgments(rule, current)[0]
                case.assertTrue(self._finding_rule_matches(row.rule_blob, definition, compared_blob=definition.blob))
                case.assertFalse(self._judged_commit_missing(row.commit))
                removed = replace(row, verdict="removed", commit=commented)
                for present, retained in ((True, ()), (False, (removed, row))):
                    case.assertEqual(self._rows_after_removals((removed, row), commented, lambda commit: present), retained)
                for judgment in (row, replace(row, reads=style_ledger.ReadFiles((current,)))):
                    for family in ("names", "modules"):
                        case.assertEqual(self._judgment_inputs_match(judgment, self._tip(commented),
                                         style_ledger.CellInputScope.FILE, current, cast(rules.Family, family)), family == "modules")

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.tip_done(self.initial_tip)
            with closing(History(self.repo, copy.database, access=style_ledger.LedgerAccess.READ_ONLY)) as reader:
                reader.check()
            self._check_coverage_rollback(copy, lambda: tuple(copy.cells(rule)))
            for _ in range(2):
                cells = tuple(copy.cells(rule))
                self.assertEqual({cell.path: cell.state for cell in cells},
                                 {**dict.fromkeys(self.sources, "open"), path: "stale", current: "current"})
                self.assertEqual([cell.path for cell in copy.judged_at_base(cells, self.initial_tip)], [path])
                with self.assertRaisesRegex(style_ledger.LedgerError, "unknown rule"):
                    _ = tuple(copy.cells("unknown"))

            with copy.selection_write(), copy.selection_effect():
                committed = tuple(copy.cells(rule))
                self.assertEqual([cell.path for cell in copy.judged_at_base(committed, self.initial_tip)], [path])
            return copy.judged_at_base(committed, self.initial_tip)

        self.compare_ticket_writers(seed, ("tip-done",), exercise, coverage=True,
                                    proves=("decide-coverage/history",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_pins(self) -> None:
        seed, rule, _ = self.removed_ticket()
        other = self.rule("other")
        legacy = self.rule("legacy", "mechanism: llm\n")
        blob = self.blob(rule)
        replies: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            def record(name: str, ticket: str, supplied: str, reason: str) -> None:
                result = self.cli("record", "--rule", name, "--ticket", ticket, "--rule-blob", supplied,
                                  "--path", self.sources[0], "--commit", self.initial_tip, "--verdict", "clean",
                                  "--worker", "judge", "--input-scope", "rule", success=not reason)
                self.assertEqual(result.returncode, 2 if reason else 0)
                self.assertIn(reason, result.stderr)
                replies.append((result.returncode, result.stdout, result.stderr))

            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                self.assertEqual(copy.pinned_rule_texts("1"), seed.pinned_rule_texts("1"))
                record(rule, "1", "", "")
                record(rule, "1", blob, "")
                record(rule, "2", "", "--rule-blob is required")
                record(rule, "1", "0" * 40, "differs from ticket pin")
                record(rule, "2", "0" * 40, "rule body changed")
                record(other, "1", "", "outside the ticket")
                record(legacy, "1", "", "unclassified rule")
                record(rule + "#uncovered", "1", "", "unknown rule")
                record("missing", "1", "", "unknown rule")
                with closing(sqlite3.connect(copy.database)) as db:
                    for state in ("merged", "dropped"):
                        with db:
                            _ = db.execute("UPDATE tickets SET state=? WHERE id='1'", (state,))
                        record(rule, "1", "", f"cannot judge from {state}")
                    with db:
                        _ = db.execute("DELETE FROM rule_texts WHERE blob=?", (blob,))
                with self.assertRaisesRegex(style_ledger.LedgerError, f"1: no pinned text for {blob}"):
                    _ = copy.pinned_rule_texts("1")
            return replies[-11:]

        self.compare_ticket_writers(seed, ("generation", "record") * 2, exercise,
                                    proves=("record", "generation"))
        self.assertEqual(replies[:11], replies[11:])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_foreign_edit_splits_carry(self) -> None:
        seed, rule, base = self.removed_ticket()
        kept, own = self.sources[:2]
        for path in (kept, own):
            self.record(rule, path, base, ticket="1")
        _ = self.git("checkout", "-q", "-b", "foreign")
        self.write(kept, "pub fn outside_change() {}\n")
        _ = self.commit("Another branch changes the kept file")
        _ = self.git("checkout", "-q", "main")
        self.write(own, "pub fn ticket_change() {}\n")
        _ = self.commit("The ticket changes the second file")
        _ = self.git("merge", "--no-ff", "-q", "foreign", "-m", "Merge the outside edit")
        checkpoint = self.git("rev-parse", "HEAD")

        def exercise(copy: style_ledger.Ledger) -> object:
            ticket = copy.ticket_get("1")
            self.assertIsInstance(copy.checkpoint_restamps({**ticket, "base": ""}, checkpoint), style_ledger.NoRestamps)
            for _ in range(2):
                evidence = copy.checkpoint_restamps(ticket, checkpoint)
                assert isinstance(evidence, style_ledger.CheckpointRestamps)
                self.assertEqual(len(evidence.carried), 1)
                self.assertEqual(evidence.carried[0].judgment_id,
                                 next(row.judgment_id for row in evidence.latest if row.path == own))
            copy.ticket_checkpoint("1", checkpoint)
            copy.ticket_checkpoint("1", checkpoint)
            self.assertEqual({row.path: row.commit for row in copy.latest_ticket_judgments("1")},
                             {kept: base, own: checkpoint})
            return copy.latest_ticket_judgments("1")

        self.compare_ticket_writers(seed, ("checkpoint",), exercise,
                                    proves=("checkpoint",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_history_boundaries(self) -> None:
        seed, rule, restored, checkpoint = self.removed_by_another_ticket()
        kept = self.sources[0]
        original = (self.repo / kept).read_text()
        _ = self.git("checkout", "-q", "-b", "outside", self.initial_tip)
        peer = self.sources[2]
        seed.ticket_add("5001", ticket_owner_id("other"), "read", "names", "crates/beta", [peer], [rule])
        seed.ticket_assign("5001", "outside")
        self.assertEqual(seed.ticket_base("5001"), self.initial_tip)
        self.write(peer, "pub fn outside() {}")
        outside = self.commit("Change the other crate outside the ticket")
        self.record(rule, peer, outside, ticket="5001")
        seed.ticket_checkpoint("5001", outside)
        _ = self.git("checkout", "-q", "main")
        self.write(kept, "pub fn temporary() {}")
        _ = self.commit("Change the first file")
        self.write(kept, original)
        end = self.commit("Revert the first file")
        _ = self.git("branch", "style-base", self.initial_tip)
        seed.set_tip(self.initial_tip, "style-base")
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("INSERT INTO ticket_predecessors VALUES ('1','5001')")

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.tip_done(self.initial_tip)
            ticket = copy.ticket_get("1")
            for _ in range(2):
                self.assertEqual(copy.ticket_changed_paths(ticket, end), {kept, restored})
                evidence = copy.checkpoint_restamps(ticket, checkpoint)
                assert isinstance(evidence, style_ledger.CheckpointRestamps)
                self.assertEqual([row.judgment_id for row in evidence.carried],
                                 [row.judgment_id for row in evidence.latest if row.path == kept])
            with self.assertRaises(style_ledger.GitReadFailed):
                _ = copy.ticket_changed_paths(ticket, "f" * 40)
            return copy.ticket_changed_paths(ticket, end)

        self.compare_ticket_writers(seed, ("tip-done",), exercise,
                                    proves=("decide-history/changed",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_removed_git_refusals(self) -> None:
        self.write("README.md", "Before the ticket")
        _ = self.commit("Start after the initial tip")
        seed, rule, base = self.removed_ticket()
        path = self.sources[1]
        _ = self.git("checkout", "-q", "-b", "outside")
        (self.repo / path).unlink()
        _ = self.commit("Delete outside the ticket")
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "--no-ff", "-q", "outside", "-m", "Merge the deletion")
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.tip_done(self.initial_tip)
            replies.append([])
            before = self.ledger_contents(copy)
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for commit, reason in ((self.initial_tip, "not under"), (base, "still in the tree"),
                                       ("HEAD", "not a commit of 1's own")):
                    result = self.cli("record", "--rule", rule, "--ticket", "1", "--path", path,
                                      "--commit", commit, "--verdict", "removed", "--worker", "judge", success=False)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(reason, result.stderr)
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
            self.assertEqual(self.ledger_contents(copy), before)
            return replies[-1]

        self.compare_ticket_writers(seed, ("tip-done",), exercise,
                                    proves=("decide-history/deleted",))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_named_rule(self) -> None:
        seed, rule, base = self.removed_ticket()
        path, other = self.sources[:2]
        unrelated = self.rule("unrelated")
        pin = self.blob(rule)
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            def record() -> None:
                copy.record(rule, path, base, pin, "clean", ticket="1", worker="judge",
                            input_scope=style_ledger.DeclaredInputScope.RULE, reads=(other, other))

            with self.assertRaisesRegex(style_ledger.LedgerError, "unknown rule absent"):
                copy.record("absent", path, base, pin, "clean")
            self._check_writer_rollback(copy, "INSERT ON judgments", record)
            replies.append([])
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for _ in range(2):
                    result = self.cli("record", "--rule", rule, "--path", path, "--commit", base, "--rule-blob", pin,
                                      "--ticket", "1", "--worker", "judge", "--verdict", "clean",
                                      "--input-scope", "rule", "--reads", other, other)
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
            self.assertEqual(copy.listed_sites(unrelated), ())
            self.assertEqual(self.cell_rows(copy, path), [(base, "clean")])
            return replies[-1]

        self.compare_ticket_writers(seed, ("generation", "record") * 3, exercise,
                                    proves=("record", "generation"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_catalog(self) -> None:
        seed, rule, base = self.removed_ticket()
        path, other = self.sources[:2]
        pin = self.blob(rule)
        partial = self.rule("partial", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
                            + "  kind: regex\n  pattern: absent_marker\n  surface: partial\n  uncovered: other names\n")
        legacy = self.rule("legacy", "mechanism: llm\n")
        replies: list[list[tuple[int, str, str]]] = []

        case = self

        class Catalog(style_ledger.Ledger):
            def check(self) -> None:
                case.assertIn(legacy, self.unclassified_rules())
                case.assertEqual(self._component_rule(partial + "#uncovered").tier, "C")
                for invalid, reason in ((legacy, "unclassified"), ("absent", "unknown"), (rule + "#uncovered", "unknown")):
                    with case.assertRaisesRegex(style_ledger.LedgerError, f"{reason} rule {invalid}"):
                        _ = self._component_rule(invalid)

        def exercise(copy: style_ledger.Ledger) -> object:
            def record() -> None:
                copy.record(rule, path, base, pin, "clean", ticket="1", worker="judge",
                            input_scope=style_ledger.DeclaredInputScope.RULE, reads=(other, other))

            with closing(Catalog(self.repo, copy.database, access=style_ledger.LedgerAccess.READ_ONLY)) as reader:
                reader.check()
            with self.assertRaisesRegex(style_ledger.LedgerError, "unknown ticket absent"):
                _ = copy.pinned_rule_texts("absent")
            with copy.rules_from_checkout(self.repo):
                with copy.rules_from_checkout(self.repo):
                    self._check_writer_rollback(copy, "INSERT ON judgments", record)
                self.assertEqual(copy.pinned_rule_texts("1"), seed.pinned_rule_texts("1"))
            replies.append([])
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for _ in range(2):
                    self.assertEqual(copy.pinned_rule_texts("1"), seed.pinned_rule_texts("1"))
                    result = self.cli("record", "--rule", rule, "--path", path, "--commit", base, "--rule-blob", pin,
                                      "--ticket", "1", "--worker", "judge", "--verdict", "clean",
                                      "--input-scope", "rule", "--reads", other, other)
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
            self.assertEqual(self.cell_rows(copy, path), [(base, "clean")])
            return replies[-1]

        self.compare_ticket_writers(seed, ("generation", "record") * 3, exercise,
                                    proves=("record", "generation"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_record_reads(self) -> None:
        seed, rule, base = self.removed_ticket()
        path, other = self.sources[:2]
        pin = self.blob(rule)
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            def record() -> None:
                copy.record(rule, path, base, pin, "clean", ticket="1", worker="judge",
                            input_scope=style_ledger.DeclaredInputScope.RULE, reads=(other, other))

            self._check_writer_rollback(copy, "INSERT ON judgments", record)
            replies.append([])
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for _ in range(2):
                    result = self.cli("record", "--rule", rule, "--path", path, "--commit", base, "--rule-blob", pin,
                                      "--ticket", "1", "--worker", "judge", "--verdict", "clean",
                                      "--input-scope", "rule", "--reads", other, other)
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
            self.assertEqual(self.cell_rows(copy, path), [(base, "clean")])
            return replies[-1]

        self.compare_ticket_writers(seed, ("generation", "record") * 3, exercise,
                                    proves=("record", "generation"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_record(self) -> None:
        ledger, rule, _ = self.removed_ticket()
        kept, removed = self.sources[:2]
        (self.repo / removed).unlink()
        deleting = self.commit("Remove the second file")
        blob = self.blob(rule)

        def exercise(copy: style_ledger.Ledger) -> object:
            def record() -> None:
                copy.record(rule, kept, self.initial_tip, blob, "clean", ticket="1", worker="judge",
                            input_scope=style_ledger.DeclaredInputScope.RULE)

            with self.assertRaisesRegex(style_ledger.LedgerError, "outside ticket cells"):
                self.record_removed(copy, rule, "elsewhere.rs", deleting)
            with self.assertRaisesRegex(style_ledger.LedgerError, "cells are for proposal tickets only"):
                _ = copy.proposal_cells("1")
            with self.assertRaisesRegex(style_ledger.LedgerError, "removed: --reads requires"):
                copy.record(rule, removed, deleting, blob, "removed", ticket="1", reads=(kept,))
            with self.assertRaisesRegex(style_ledger.LedgerError, "removed: file input scope requires"):
                _ = copy.record_removed(rule, removed, deleting, blob, "", "1", "judge",
                                        input_scope=style_ledger.DeclaredInputScope.FILE)
            with self.assertRaisesRegex(style_ledger.LedgerError, "requires a merged ticket"):
                _ = copy.correct_clean_to_held("1", rule, kept)
            self._check_writer_rollback(copy, "INSERT ON judgments", record)
            for _ in range(2):
                record()
                self.record_removed(copy, rule, removed, deleting)
            self.assertEqual(self.cell_rows(copy, kept), [(self.initial_tip, "clean")])
            self.assertEqual(self.cell_rows(copy, removed), [(deleting, "removed")])
            self.assertIn(copy.ticket_get("1"), copy.open_tickets())
            return copy.open_tickets()

        self.compare_ticket_writers(ledger, ("generation", "record") * 5, exercise,
                                    proves=("record", "generation", "decide-record-removed"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_correction(self) -> None:
        rule = self.rule("correction")
        path = self.sources[0]
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        ledger.ticket_assign("1", "main")
        _ = ledger.ticket_base("1")
        ledger.record(rule, path, self.initial_tip, self.blob(rule), "clean", ticket="1", worker="judge")
        finding = ledger.hold(rule, path, 1, "pub fn value() -> u32 { 1 }", "restructure", "before", "after",
                              self.blob(rule), "1")
        ledger.file_held(finding.finding_id, self.root / "decision.md")
        ledger.ticket_checkpoint("1", self.initial_tip)
        _ = ledger.ticket_merge("1")

        def exercise(copy: style_ledger.Ledger) -> object:
            with self.assertRaisesRegex(style_ledger.LedgerError, "no recorded cell"):
                _ = copy.correct_clean_to_held("1", rule, "missing.rs")
            with self.assertRaisesRegex(style_ledger.LedgerError, "unknown ticket"):
                _ = copy.correct_clean_to_held("missing", rule, path)
            preview = copy.correct_clean_to_held("1", rule, path, mode=style_ledger.HeldCellCorrectionMode.PREVIEW)
            self.assertEqual(preview.state, style_ledger.HeldCellCorrectionState.WOULD_CORRECT)
            self._check_writer_rollback(copy, "INSERT ON held_cell_corrections",
                                        lambda: copy.correct_clean_to_held("1", rule, path))
            self.assertEqual(copy.correct_clean_to_held("1", rule, path).state, style_ledger.HeldCellCorrectionState.CORRECTED)
            before = self.ledger_contents(copy)
            retry = copy.correct_clean_to_held("1", rule, path)
            self.assertEqual(retry.state, style_ledger.HeldCellCorrectionState.ALREADY_CORRECTED)
            self.assertEqual(self.ledger_contents(copy), before)
            return preview

        self.compare_ticket_writers(ledger, ("correct", "correct"), exercise,
                                    proves=("correct", "decide-record-correction"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_staff(self) -> None:
        first = self.fixed_style_units()[0]
        rule = self.rule("read")
        ledger = self.ledger()
        ledger.ticket_add("14", str(first.id), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        ledger.record_candidate("14", self.sources[0], 1, "Check the name.")
        with closing(sqlite3.connect(ledger.database)) as db, db:
            for table, key in (("tickets", "id"), ("rule_candidates", "ticket")):
                _ = db.execute(f"UPDATE {table} SET {key}='old-unit-1',unit=?", (first.name,))

        def exercise(copy: style_ledger.Ledger) -> object:
            assert isinstance(first.worktree, staff.PresentWorktree)
            with mock.patch.object(copy, "repo", first.worktree.path):
                for reference in (str(first.id), first.name):
                    self.assertEqual(style_ledger.command_ticket_holder(reference, copy).id, first.id)
                with self.assertRaisesRegex(style_ledger.LedgerError, "missing: staff ticket ownership is unavailable under style-owner"):
                    _ = style_ledger.command_ticket_holder("missing", copy)
            resolver = type(copy.staff_resolver())
            with (mock.patch.object(resolver, "unit_worktree", return_value=staff.PresentWorktree("remote", self.repo)),
                  mock.patch.object(resolver, "unit_config", return_value=None),
                  self.assertRaisesRegex(style_ledger.LedgerError, "migrate references on remote")):
                _ = copy.migrate_staff_ids()
            reference = self.root / "migration.json"
            _ = reference.write_text('["old-unit-1", "old-unit-1-more", "éold-unit-1", "(old-unit-1)"]')
            self._check_writer_rollback(copy, "UPDATE ON ticket_counter",
                                        lambda: copy.migrate_staff_ids(references=(reference,)))
            self.assertEqual(copy.migrate_staff_ids(references=(reference,)), (str(copy.database),))
            identity, *unchanged = cast(list[str], json.loads(reference.read_text()))
            self.assertEqual(unchanged, ["old-unit-1-more", "éold-unit-1", f"({identity})"])
            self.assertEqual(copy.ticket_get(identity)["unit"], str(first.id))
            before = self.ledger_contents(copy)
            self.assertEqual(copy.migrate_staff_ids(references=(reference,)), ())
            self.assertEqual(self.ledger_contents(copy), before)

            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("DELETE FROM rule_candidates")
                _ = db.execute("UPDATE tickets SET id=?", (str(2**70),))
            self.assertEqual(copy.migrate_staff_ids(), ())
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("UPDATE tickets SET unit=?", (first.name,))
            before = self.ledger_contents(copy)
            with self.assertRaises(OverflowError):
                _ = copy.migrate_staff_ids()
            self.assertEqual(self.ledger_contents(copy), before)
            return reference, identity, unchanged, reference.read_text()

        self.compare_ticket_writers(ledger, ("migrate-staff",) * 2, exercise,
                                    proves=("migrate-staff", "decide-staff-plan"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_handoff_refusals(self) -> None:
        ledger = self.ledger()
        tip = self.initial_tip
        ledger.set_tip(tip, "main")

        def exercise(copy: style_ledger.Ledger) -> object:
            with self.assertRaisesRegex(style_ledger.LedgerError, f"unknown hand-off {tip}"):
                copy.handoff_send(tip, "one")
            with self.assertRaisesRegex(style_ledger.LedgerError, "reroute requires --to"):
                copy.handoff_reroute(tip, "")
            copy.handoff_add(tip)
            with self.assertRaisesRegex(style_ledger.LedgerError, "branch point saved by reconcile"):
                copy.handoff_merged(tip)
            with self.assertRaisesRegex(style_ledger.LedgerError, "send requires --to"):
                copy.handoff_send(tip, "")
            with self.assertRaisesRegex(style_ledger.LedgerError, "pending; use handoff send"):
                copy.handoff_reroute(tip, "one")
            self._check_writer_rollback(copy, "UPDATE ON handoffs", lambda: copy.handoff_send(tip, "one"))
            for _ in range(2):
                copy.handoff_send(tip, "one")
            with self.assertRaisesRegex(style_ledger.LedgerError, "cannot send hand-off in state sent"):
                copy.handoff_send(tip, "two")
            self.assertEqual(copy.reconcile("main", "main"), (f"hand-off {tip}: sent -> merged",))
            with self.assertRaisesRegex(style_ledger.LedgerError, "cannot reroute hand-off in state merged"):
                copy.handoff_reroute(tip, "two")
            return copy.pending_handoffs()

        self.compare_ticket_writers(ledger, ("handoff",) * 5, exercise,
                                    proves=("handoff/add", "handoff/send", "decide-handoff/send", "decide-handoff/reroute"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_staff_references(self) -> None:
        first, second = self.fixed_style_units()
        seed = self.ledger()
        rule = self.rule("read")
        for ticket, member in (("1", first), ("2", second), ("3", first)):
            seed.ticket_add(ticket, str(member.id), "read", "names", ".", list(self.sources[:2]), [rule])
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET unit=? WHERE id='1'", (first.current_session,))
            _ = db.execute("UPDATE tickets SET unit=? WHERE id='2'", (second.name,))
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            self._check_writer_rollback(copy, "UPDATE ON ticket_counter", copy.migrate_staff_ids)
            replies.append([])
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for _ in range(2):
                    result = self.cli("migrate-staff-ids")
                    replies[-1].append((result.returncode, result.stdout.replace(str(copy.database), "ledger"), result.stderr))
            self.assertEqual(replies[-1], [(0, "ledger\n", ""), (0, "unchanged\n", "")])
            self.assertEqual([copy.ticket_get(key)["unit"] for key in ("1", "2", "3")],
                             [str(first.id), str(second.id), str(first.id)])
            return replies[-1]

        self.compare_ticket_writers(seed, ("migrate-staff",) * 2, exercise,
                                    proves=("migrate-staff",))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_staff_cli(self) -> None:
        first, second = self.fixed_style_units()
        seed = self.ledger()
        rule = self.rule("read")
        for ticket, member in (("1", first), ("2", second)):
            seed.ticket_add(ticket, str(member.id), "read", "names", ".", list(self.sources[:2]), [rule])
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET id='old-a',unit=?,created_at='2026-02-02' WHERE id='1'", (first.name,))
            _ = db.execute("UPDATE tickets SET id='old-z',unit='missing',created_at='2026-02-01' WHERE id='2'")
            _ = db.executemany("INSERT INTO bulk_workspace_tickets VALUES (?, 'old-a')", [("old-a",), ("old-z",)])
            _ = db.execute("UPDATE ticket_counter SET value=8")
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            replies.append([])
            folder = copy.database.parent / "bulk_review"
            folder.mkdir(exist_ok=True)
            reference = folder / "old-a.json"
            target = folder / "10.json"
            _ = reference.write_text('["old-a", "old-z"]')
            _ = target.write_text("conflict")
            before = self.ledger_contents(copy)

            def migrate(path: Path, refusal: str = "") -> None:
                with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                    result = self.cli("migrate-staff-ids", "--reference", str(path), success=not refusal)
                self.assertEqual(result.returncode, 2 if refusal else 0)
                if refusal:
                    self.assertIn(refusal, result.stderr)
                    self.assertEqual(self.ledger_contents(copy), before)
                replies[-1].append((result.returncode, result.stdout.replace(str(copy.database), "ledger"), result.stderr))

            migrate(reference, "migration target has different content")
            target.unlink()
            with mock.patch.object(copy, "_migration_owners", side_effect=[{first.name: str(first.id)}, {}]):
                migrate(reference, "staff ownership changed")
            def change_ticket(_owners: object) -> None:
                db = cast(sqlite3.Connection, getattr(copy, "_connection"))
                _ = db.execute("UPDATE tickets SET unit='changed'")

            with mock.patch.object(copy, "_check_migration_owners", side_effect=change_ticket):
                migrate(reference, "tickets changed")
            self.assertEqual(json.loads(target.read_text()), ["10", "9"])
            migrate(target)
            self.assertIn("anomaly: missing:", replies[-1][-1][1])
            self.assertEqual(copy.ticket_get("9")["unit"], "missing")
            self.assertEqual(copy.ticket_get("10")["unit"], str(first.id))
            with closing(sqlite3.connect(copy.database)) as db:
                self.assertEqual(db.execute("SELECT ticket,batch FROM bulk_workspace_tickets ORDER BY ticket").fetchall(),
                                 [("10", "10"), ("9", "10")])
            migrate(target)
            self.assertTrue(replies[-1][-1][1].endswith("unchanged\n"))
            target.unlink()
            return replies[-1]

        self.compare_ticket_writers(seed, ("migrate-staff",), exercise,
                                    proves=("migrate-staff",))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_first_merge(self) -> None:
        seed, _, issue, _, checkpoint = self.checkpointed_decision_ticket()
        self.assertEqual(seed.ticket_merge("1"), ())
        _ = self.git("branch", "style/main", checkpoint)
        _ = self.git("checkout", "-q", "-b", "integration", self.initial_tip)
        _ = self.git("merge", "--no-ff", "-q", "style/main", "-m", "Integrate the checkpoint")
        first = self.git("rev-parse", "HEAD")
        self.write(self.sources[0], "pub fn later() {}\n")
        _ = self.commit("Advance the branch")
        seed.set_tip(self.initial_tip, "main")
        _ = seed.reconcile("integration", "main")
        seed.handoff_add(checkpoint)
        replies: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            self._check_writer_rollback(copy, "UPDATE ON handoffs", lambda: copy.handoff_merged(checkpoint))
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for _ in range(2):
                    self.assertEqual(copy.unsynced_merges(issue), (copy.ticket_get("1"),))
                    result = self.cli("handoff", "merged", "--checkpoint", checkpoint)
                    replies.append((result.returncode, result.stdout, result.stderr))
            with closing(sqlite3.connect(copy.database)) as db:
                self.assertEqual(db.execute("SELECT merge_commit FROM handoffs").fetchall(), [(first,)])
            return replies[-2:]

        self.compare_ticket_writers(seed, ("handoff",) * 2, exercise,
                                    proves=("handoff/merge",))
        self.assertEqual(replies[:2], replies[2:])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_handoff(self) -> None:
        ledger = self.ledger()
        tip = self.initial_tip
        ledger.set_tip(tip, "main")

        def exercise(copy: style_ledger.Ledger) -> object:
            _ = copy.reconcile("main", "main")
            for _ in range(2):
                copy.handoff_add(tip)
            pending, = copy.pending_handoffs()
            self.assertEqual((pending["checkpoint"], pending["state"], pending["merge_commit"]), (tip, "pending", ""))
            for _ in range(2):
                copy.handoff_send(tip, "first")
            for _ in range(2):
                copy.handoff_reroute(tip, "second")
            self.assertEqual(copy.pending_handoffs()[0]["sent_to"], "second")
            with (mock.patch.object(copy, "_is_ancestor", side_effect=[True, False]),
                  self.assertRaisesRegex(style_ledger.LedgerError, "is not merge evidence on main")):
                copy.handoff_merged(tip, tip)
            with (mock.patch.object(copy, "_is_ancestor", return_value=False),
                  self.assertRaisesRegex(style_ledger.LedgerError, "hand-off is not merged into main")):
                copy.handoff_merged(tip, tip)
            with (mock.patch.object(copy, "_is_ancestor", side_effect=[True, True, False]),
                  self.assertRaisesRegex(style_ledger.LedgerError, "is not merge evidence on main")):
                copy.handoff_merged(tip, tip)
            with (mock.patch.object(copy, "_is_ancestor", side_effect=[True, self.git_read_failure()]),
                  self.assertRaises(style_ledger.GitReadFailed)):
                copy.handoff_merged(tip, tip)
            self.assertEqual(copy.pending_handoffs()[0]["sent_to"], "second")
            for _ in range(2):
                copy.handoff_merged(tip, tip)
            self.assertEqual(copy.pending_handoffs(), ())
            with self.assertRaisesRegex(style_ledger.LedgerError, "merged"):
                copy.handoff_send(tip, "third")
            return pending

        self.compare_ticket_writers(ledger, ("handoff",) * 6, exercise,
                                    proves=("handoff/add", "handoff/send", "handoff/reroute", "handoff/merge",
                                            "decide-shared/pending"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_reconcile(self) -> None:
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.handoff_add(self.initial_tip)
            _ = copy.reconcile("main", "main")
            self.assertEqual(copy.pending_handoffs(), ())
            with mock.patch.object(copy, "_handoff_plan", wraps=getattr(copy, "_handoff_plan")) as plan:
                self.assertEqual(copy.reconcile("main", "main"), ())
                if style_config.ticket_source() is style_config.ReaderSource.RUST:
                    plan.assert_called_once_with("open")
            return copy.pending_handoffs()


        self.compare_ticket_writers(ledger, ("handoff",) * 4, exercise,
                                    proves=("handoff/add",))

        def replay(copy: style_ledger.Ledger) -> object:
            copy.handoff_add(self.initial_tip)
            with (mock.patch.object(style_sync, "handoff_notice", side_effect=[OSError("offline"), "sent", "queued", "sent"]) as notice,
                  redirect_stdout(io.StringIO())):
                for parent, status, target in (("", 0, ""), ("one", 1, ""), ("one", 0, "one"),
                                                ("one", 0, "one"), ("two", 0, "two")):
                    self.assertEqual(style_sync.replay_handoffs(copy, "sample", parent), status)
                    self.assertEqual(copy.pending_handoffs()[0]["sent_to"], target)
                self.assertEqual(notice.call_count, 4)
            with mock.patch.object(copy, "_is_ancestor", return_value=False):
                self.assertEqual(copy.reconcile("main", "main"), ())
            with (mock.patch.object(copy, "_is_ancestor", side_effect=self.git_read_failure()),
                  self.assertRaisesRegex(style_ledger.LedgerError, "reconcile refs/heads/main:")):
                _ = copy.reconcile("main", "main")
            self.assertEqual(copy.pending_handoffs()[0]["sent_to"], "two")
            self.assertEqual(copy.reconcile("main", "main"), (f"hand-off {self.initial_tip}: sent -> merged",))
            return copy.pending_handoffs()

        self.compare_ticket_writers(ledger, ("handoff",) * 7, replay,
                                    proves=("handoff/add",))

        seed, _ = self.successor_after_style_fast_forward(import_docs=False, merge_predecessor=False)
        tip = self.git("rev-parse", "HEAD")
        _ = self.git("branch", "-f", "style/main", tip)
        rule = seed.ticket_get("1002")["rules"][0]
        seed.record(rule, self.sources[2], tip, self.blob(rule), "clean", ticket="1002", worker="judge")
        seed.ticket_checkpoint("1002", tip)
        seed.ticket_add("5001", ticket_owner_id("other"), "read", "names", "crates/beta", [self.sources[3]], [rule])
        seed.ticket_assign("5001", "missing-branch")

        def blocked(copy: style_ledger.Ledger) -> object:
            rust = style_config.ticket_source() is style_config.ReaderSource.RUST
            branch = "refs/heads/style/main"
            plan = cast(Callable[[object], object], getattr(copy, "_handoff_plan"))
            if rust:
                rows = plan("open")
                db = cast(sqlite3.Connection, getattr(copy, "_connection"))
                with self.assertRaisesRegex(style_ledger.LedgerError, "^tickets changed during reconciliation$"), db:
                    self.assertEqual(db.execute("UPDATE tickets SET branch='changed' WHERE id='5001'").rowcount, 1)
                    _ = plan({"order": (rows, list[str]())})

            # Each failed Git read must preserve the actions for all earlier tickets.
            expected = ["ticket 5001: assigned -> dropped", "ticket 1001: checkpointed -> merged"]
            for index, identity in enumerate(("5001", "1001", "1002")):
                changes: list[str] = []
                failure = self.git_read_failure()
                missing = subprocess.CompletedProcess(["git", "show-ref"], 1, b"", b"")
                with (mock.patch.object(style_ledger, "_git_bytes", side_effect=[failure if index == 0 else missing]),
                      mock.patch.object(copy, "_is_ancestor", side_effect=[True, failure] if index == 2 else [failure]),
                      mock.patch.object(copy, "ticket_drop") as drop,
                      mock.patch.object(copy, "ticket_merge", return_value=()) as merge,
                      self.assertRaises(style_ledger.LedgerError) as refused):
                    if rust:
                        reconcile = cast(Callable[[str, str, list[str]], None], getattr(copy, "_reconcile_tickets"))
                        reconcile(branch, tip, changes)
                    else:
                        python = cast(Callable[[str, str, str, str, list[str]], None], getattr(copy, "_reconcile_python"))
                        python("main", tip, branch, tip, changes)
                self.assertEqual(str(refused.exception), f"ticket {identity} reconcile: {failure}")
                self.assertIs(refused.exception.__cause__, failure)
                self.assertEqual(changes, expected[:index])
                self.assertEqual(drop.call_args_list, [mock.call("5001")] if index else [])
                self.assertEqual(merge.call_args_list, [mock.call("1001")] if index == 2 else [])

            with (mock.patch.object(copy, "_handoff_plan", wraps=plan) as requests,
                  mock.patch.object(copy, "ticket_drop") as drop,
                  mock.patch.object(copy, "ticket_merge", return_value=style_ledger.HeldReservationRelease("busy", True)) as merge):
                self.assertEqual(copy.reconcile("main", "style/main"), ("ticket 5001: assigned -> dropped", "busy"))
                drop.assert_called_once_with("5001")
                merge.assert_called_once_with("1001")
                if rust:
                    self.assertEqual(requests.call_count, 5)
            with (mock.patch.object(copy, "_handoff_plan", wraps=plan) as requests,
                  mock.patch.object(copy, "ticket_drop") as drop,
                  mock.patch.object(copy, "ticket_merge", return_value=()) as merge):
                reconciled = copy.reconcile("main", "style/main")
                self.assertEqual(reconciled, ("ticket 5001: assigned -> dropped",
                                 "ticket 1001: checkpointed -> merged", "ticket 1002: checkpointed -> merged"))
                drop.assert_called_once_with("5001")
                self.assertEqual(merge.call_args_list, [mock.call("1001"), mock.call("1002")])
                if rust:
                    self.assertEqual(requests.call_count, 4)
            return reconciled

        self.compare_ticket_writers(seed, ("handoff", "handoff"), blocked,
                                    proves=("decide-handoff/plan/actions",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_schema_errors(self) -> None:
        self._use_reader_protocol()
        for source in (style_config.ReaderSource.PYTHON, style_config.ReaderSource.RUST):
            path = self.root / f"error-{source.value}.sqlite"
            with mock.patch.object(style_config, "ticket_source", return_value=source):
                with closing(sqlite3.connect(path)) as db, db:
                    _ = db.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
                    _ = db.execute("INSERT INTO schema_version VALUES (999)")
                for access in (style_ledger.LedgerAccess.READ_ONLY, style_ledger.LedgerAccess.HELD_CORRECTION_PREVIEW):
                    with self.assertRaisesRegex(style_ledger.LedgerError, "read-only admission requires the current ledger schema"):
                        _ = style_ledger.Ledger(self.repo, path, access=access)
                message = "unsupported ledger schema version 999"
                with self.assertRaises(style_ledger.CheckCouldNotRun) as failure:
                    _ = style_ledger.Ledger(self.repo, path)
                self.assertEqual(str(failure.exception), message)
                errors = io.StringIO()

                def open_fixture(*_args: object, **_options: object) -> style_ledger.Ledger:
                    return style_ledger.Ledger(self.repo, path)

                with (mock.patch.object(sys, "argv", ["style_ledger", "held", "list", "--repo", str(self.repo)]),
                      mock.patch.object(style_ledger, "open_ledger", side_effect=open_fixture),
                      redirect_stderr(errors), self.assertRaises(SystemExit) as exit_status):
                    style_ledger.main()
                self.assertEqual(exit_status.exception.code, 2)
                self.assertEqual(errors.getvalue(), f"style_ledger: {message}\n")
                with closing(sqlite3.connect(path)) as db, db:
                    _ = db.execute("UPDATE schema_version SET version=1")
                    _ = db.executescript(style_ledger.MIGRATIONS[1])
                    _ = db.execute("INSERT INTO sync VALUES (1,'saved')")
                    _ = db.execute("CREATE TABLE listed_rules(conflict TEXT)")
                    before = tuple(db.iterdump())
                with self.assertRaisesRegex(sqlite3.OperationalError, "listed_rules already exists"):
                    _ = style_ledger.Ledger(self.repo, path)
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(tuple(db.iterdump()), before)
                    self.assertEqual(db.execute("SELECT version FROM schema_version").fetchone(), (1,))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_legacy_rows(self) -> None:
        self._use_reader_protocol()
        snapshots: list[tuple[str, ...]] = []
        for source in (style_config.ReaderSource.PYTHON, style_config.ReaderSource.RUST):
            path = self.root / f"legacy-{source.value}.sqlite"
            with closing(sqlite3.connect(path)) as db, db:
                _ = db.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
                for number, migration in sorted(style_ledger.MIGRATIONS.items()):
                    if number <= 24:
                        _ = db.executescript(migration)
                _ = db.execute("INSERT INTO schema_version VALUES (24)")
                _ = db.execute(
                    "INSERT INTO held_findings(finding_id,rule,path,line,text,kind,before,after,rule_blob,ticket,state,proposal,created_at,updated_at) "
                    + "VALUES ('saved','rule','file',1,'text','rename','old','new','blob','1','built','issue','created','built-time')")
                _ = db.execute(
                    'INSERT INTO judgments(rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,verdict_detail,ticket,worker,recorded_at) '
                    + "VALUES ('rule','blob','file','fingerprint','file','tip','held','detail','1','judge','then')")
            for _attempt in range(2):
                with (mock.patch.object(style_config, "ticket_source", return_value=source),
                      style_ledger.Ledger(self.repo, path), closing(sqlite3.connect(path)) as db):
                    self.assertEqual(db.execute("SELECT finding_id,built_at FROM held_findings").fetchall(), [("saved", "built-time")])
                    self.assertEqual(db.execute("SELECT verdict,verdict_detail FROM judgments").fetchall(), [("held", "detail")])
                    snapshots.append(tuple(line for line in db.iterdump() if line.startswith("INSERT INTO") and '"ledger_revision"' not in line))
        self.assertEqual(snapshots, [snapshots[0]] * 4)

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_schema(self) -> None:
        self._use_reader_protocol()
        for version in (0, 51, 53):
            snapshots: list[tuple[tuple[object, ...], ...]] = []
            for source in (style_config.ReaderSource.PYTHON, style_config.ReaderSource.RUST):
                path = self.root / f"schema-{version}-{source.value}.sqlite"
                if version:
                    with closing(sqlite3.connect(path)) as db, db:
                        _ = db.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
                        for number, migration in sorted(style_ledger.MIGRATIONS.items()):
                            if number <= version:
                                _ = db.executescript(migration)
                        _ = db.execute("INSERT INTO schema_version VALUES (?)", (version,))
                        _ = db.execute("INSERT INTO sync(id,tip,style_branch,synced_at) VALUES (1,'saved','main','then')")
                if version:
                    before = path.read_bytes()
                    with mock.patch.object(style_config, "ticket_source", return_value=source):
                        with self.assertRaisesRegex(style_ledger.LedgerError, "read-only admission"):
                            _ = style_ledger.Ledger(self.repo, path, access=style_ledger.LedgerAccess.READ_ONLY)
                        with style_ledger.Ledger(self.repo, path, access=style_ledger.LedgerAccess.HELD_CORRECTION_PREVIEW) as preview:
                            self.assertEqual(preview.synced_commit(), "saved")
                    self.assertEqual(path.read_bytes(), before)
                for _attempt in range(2):
                    with (mock.patch.object(style_config, "ticket_source", return_value=source),
                          style_ledger.Ledger(self.repo, path), closing(sqlite3.connect(path)) as db):
                        snapshots.append(tuple(db.execute("SELECT * FROM sqlite_master ORDER BY type,name")))
                        self.assertEqual(db.execute("SELECT * FROM schema_version").fetchall(), [(max(style_ledger.MIGRATIONS),)])
                        if version:
                            self.assertEqual(db.execute("SELECT * FROM sync").fetchall(), [(1, "saved", "main", "then")])
            self.assertEqual(snapshots, [snapshots[0]] * 4)

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_list(self) -> None:
        _, _, ids = self.decision_findings()
        ledger = self.ledger()
        outputs: list[list[str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            actor = style_ledger.WaiveByPerson("ana")
            pages: list[str] = []
            for _ in range(2):
                copy.waive_held(ids[0], actor)
                for options in ((), ("--json",), ("--state", "waived", "--json"), ("--state", "filed"),
                                ("--state", "built"), ("--state", "unfiled"), ("--state", "withdrawn")):
                    output = io.StringIO()
                    arguments = ["style_ledger", "held", "list", "--repo", str(self.repo), *options]
                    with (mock.patch.object(sys, "argv", arguments), redirect_stdout(output),
                          mock.patch.object(style_ledger, "open_ledger", return_value=style_ledger.Ledger(self.repo, copy.database))):
                        style_ledger.main()
                    pages.append(output.getvalue())
            self.assertEqual(pages[:7], pages[7:])
            self.assertIn(ids[0], pages[2])
            self.assertNotIn(ids[1], pages[2])
            self.assertIn(ids[1], pages[3])
            self.assertNotIn(ids[0], pages[3])
            outputs.append(pages)
            return outputs[-1]

        self.compare_ticket_writers(ledger, ("waive-held", "waive-held"), exercise,
                                    proves=("waive-held", "decide-finding-list/all"))
        self.assertEqual(outputs[0], outputs[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_follow_summary(self) -> None:
        seed = self.ledger()
        identity = self.renamed_parent(seed)
        _ = self.commit_tip(seed, {PARENT_FILE: PARENT.replace("Parent", "Renamed")})
        replies: list[tuple[style_ledger.DeclarationOutcome, ...]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            finding, = copy.named_held((identity,))
            with closing(sqlite3.connect(copy.database)) as db:
                rust = style_config.ticket_source() == style_config.ReaderSource.RUST
                if rust:
                    _ = style_reader.TicketWriter(db)
                facts = refill_facts.RefillFacts(db, "store", "catalog", rust=rust)
                results = refill_findings.FindingResults(facts, refill_findings.SearchIndex())
                for outcome, expected in ((style_ledger.DeclarationInPlace(finding), "in_place"),
                                          (style_ledger.DeclarationNotRead(finding), "not_read")):
                    with db:
                        results.store(identity, "synced", (), (outcome,), facts.source_versions(), (), (), ())
                        saved = results.load_follow_outcome(identity, (), lambda _: True, lambda _: False)
                        assert isinstance(saved, refill_findings.StoredFindingProof)
                        self.assertEqual(saved.result, expected)
            with copy.follow_outcomes():
                with self.assertRaisesRegex(style_ledger.LedgerError, "synced tip moved"):
                    _ = copy.follow_declarations([identity], self.initial_tip, lambda _: True)
                # The first read commits refill facts before the write transaction starts.
                reading = copy.declaration_reading([identity], lambda _: True)
                self._check_writer_rollback(copy, "UPDATE ON held_findings", lambda: copy.follow_declarations(
                    [identity], reading.tip, lambda _: True, reading=reading))
                replies.append(self.follow_approved(copy, [identity]))
                replies.append(self.follow_approved(copy, [identity]))
            return replies[-2:]

        self.compare_ticket_writers(seed, ("follow", "follow"), exercise,
                                    proves=("follow",))
        self.assertEqual(replies[:2], replies[2:])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_follow(self) -> None:
        sources = (style_config.ReaderSource.PYTHON, style_config.ReaderSource.RUST)
        ledger = self.ledger()
        identity = self.renamed_parent(ledger)
        initial = ledger.synced_commit()
        moved = self.commit_tip(ledger, {PARENT_FILE: None, MOVED_FILE: PARENT})
        removed = self.commit_tip(ledger, {MOVED_FILE: None})
        outside = self.commit_tip(ledger, {MOVED_FILE: PARENT.replace("Parent", "External")})
        renamed = self.commit_tip(ledger, {PARENT_FILE: PARENT.replace("Parent", "Renamed"), MOVED_FILE: None})
        comparisons: list[list[style_ledger.DeclarationReading]] = []
        refills: list[list[tuple[str, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            comparisons.append([])
            refills.append([])
            with closing(sqlite3.connect(copy.database)) as cache:
                for approved, expected in ((False, style_ledger.RenameAwaitingApproval),
                                           (True, style_ledger.DeclarationRenamed)):
                    reading = copy.declaration_reading([identity], lambda _: approved)
                    self.assertIsInstance(reading.outcomes[0], expected)
                    comparisons[-1].append(reading)
                    rows = cast(list[tuple[str, str, str]], cache.execute(
                        "SELECT result,objects,approvals FROM refill_findings WHERE finding_id=? AND view='synced'",
                        (identity,)).fetchall())
                    if style_config.finding_source() == style_config.ReaderSource.RUST:
                        # The Rust finding reader bypasses the maintained refill.
                        self.assertEqual(rows, [])
                    else:
                        saved, = rows
                        finding = reading.outcomes[0].finding
                        assert isinstance(finding.state, style_ledger.Filed)
                        self.assertEqual(saved[2], json.dumps([[str(finding.state.proposal), approved]], ensure_ascii=False))
                        refills[-1].append(saved)
                    self.assertEqual(copy.declaration_reading([identity], lambda _: approved), reading)
            stale = style_next_adapter.StaleSelection
            context = style_next_adapter.EffectContext(copy, self.repo)
            observed = style_next_adapter.Observation(initial, renamed, None, {}, style_next_adapter.NoLedgerRevision())
            style_next_adapter.check_current(observed, observed)
            with self.assertRaisesRegex(stale, "the synced tip changed"):
                style_next_adapter.check_current(observed, replace(observed, synced_tip=initial))
            with self.assertRaisesRegex(stale, "next ticket id"), mock.patch.object(copy, "next_ticket_id", return_value="4"):
                style_next_adapter.apply_effect(context, {"kind": "advance_ticket_counter", "value": 5})
            with self.assertRaisesRegex(stale, "candidate IDs"):
                style_next_adapter.apply_effect(context, {"kind": "follow_declarations", "tip": renamed,
                                                          "finding_ids": [identity], "outcomes": []})
            claim = {"finding_id": identity, "anchor": {"status": "anchored", "commit": initial,
                                                        "path": PARENT_FILE, "line": 1},
                     "declaration": {"status": "declaration_renamed", "path": PARENT_FILE, "line": 2,
                                     "declaration": {"keyword": "struct", "name": "Parent", "owner": {"kind": "module_item"}},
                                     "renamed": {"keyword": "struct", "name": "Renamed", "owner": {"kind": "module_item"}}}}
            with self.assertRaisesRegex(stale, "candidate IDs"):
                style_next_adapter.apply_effect(context, {"kind": "follow_declarations", "tip": renamed,
                                                          "finding_ids": [identity, identity], "outcomes": [claim, claim]})
            with self.assertRaisesRegex(stale, "synced tip moved"):
                style_next_adapter.apply_effect(context, {"kind": "follow_declarations", "tip": initial,
                                                          "finding_ids": [identity], "outcomes": [claim]})
            with mock.patch.object(style_proposals, "approved_decision", return_value=True), self.assertRaisesRegex(stale, "follow proof"):
                style_next_adapter.apply_effect(context, {"kind": "follow_declarations", "tip": renamed,
                                                          "finding_ids": [identity], "outcomes": [claim]})
            with self.assertRaisesRegex(stale, "synced tip moved"):
                style_next_adapter.apply_effect(context, {"kind": "follow_declarations", "tip": initial,
                                                          "finding_ids": [identity]})
            with self.assertRaisesRegex(style_ledger.LedgerError, "does not match"):
                _ = copy.follow_declarations([], renamed, lambda _: True, reading=comparisons[-1][-1])
            with copy.selection_write(), copy.selection_effect():
                db = cast(sqlite3.Connection, getattr(copy, "_connection"))
                _ = db.execute("SAVEPOINT follow_inputs")
                for target, before, after, expected_type in (
                        (initial, "Parent", "Other", style_ledger.DeclarationInPlace),
                        (moved, "Parent", "Other", style_ledger.DeclarationMoved),
                        (removed, "a.rs", "Rename a.rs to quotas.rs.", style_ledger.DeclarationRemoved),
                        (outside, "Parent", "Other", style_ledger.DeclarationMoved),
                        (renamed, "Parent", " Renamed ", style_ledger.DeclarationRenamed)):
                    _ = db.execute("UPDATE sync SET tip=? WHERE id=1", (target,))
                    _ = db.execute("UPDATE held_findings SET before=?,after=? WHERE finding_id=?", (before, after, identity))
                    result = copy.declaration_reading([identity], lambda _: True)
                    self.assertIsInstance(result.outcomes[0], expected_type)
                    comparisons[-1].append(result)
                _ = db.execute("ROLLBACK TO follow_inputs")
                _ = db.execute("RELEASE follow_inputs")
                self.assertEqual(copy.named_held((identity,))[0].after, "Renamed")
                for approved, expected in ((False, style_ledger.RenameAwaitingApproval),
                                           (True, style_ledger.DeclarationRenamed)):
                    reading = copy.declaration_reading([identity], lambda _: approved)
                    self.assertIsInstance(reading.outcomes[0], expected)
            # Only the Python writer caches names during the locked reads.
            names = cast(dict[tuple[str, str, tuple[str, ...]], tuple[str, ...]], getattr(copy, "_named_files"))
            names.clear()
            outcome, = self.follow_approved(copy, [identity])
            self.assertIsInstance(outcome, style_ledger.DeclarationRenamed)
            first = self.built_time(copy, identity)
            self.assertTrue(first)
            _ = self.follow_approved(copy, [identity])
            self.assertEqual(self.built_time(copy, identity), first)
            return comparisons[-1], refills[-1]

        for source in sources:
            with self.subTest(finding_source=source), mock.patch.object(style_config, "finding_source", return_value=source):
                comparisons.clear()
                refills.clear()
                self.compare_ticket_writers(ledger, ("follow",), exercise,
                                            proves=("follow",))
                self.assertEqual(comparisons[0], comparisons[1])
                self.assertEqual(refills[0], refills[1])

        missing = "crates/alpha/src/z.rs"
        mention = "crates/beta/src/mention.rs"
        tip = self.commit_tip(ledger, {missing: "fn unrelated_to_the_rename() {}\n", mention: "// Parent\n"})
        readable = {refill_inputs.input_identity(self.git("rev-parse", f"{tip}:{path}")) for path in (PARENT_FILE, mention)}
        oid = self.git("rev-parse", f"{tip}:{missing}")
        blob = self.repo / self.git("rev-parse", "--git-path", f"objects/{oid[:2]}/{oid[2:]}")
        readings: list[style_ledger.DeclarationReading] = []

        def without_blob(copy: style_ledger.Ledger) -> object:
            copy.tip_done(tip)
            result = copy.declaration_reading([identity], lambda _: True)
            self.assertIsInstance(result.outcomes[0], style_ledger.DeclarationRenamed)
            readings.append(result)
            with closing(sqlite3.connect(copy.database)) as db:
                saved = cast(tuple[int] | None, db.execute(
                    "SELECT 1 FROM refill_findings WHERE finding_id=? AND view='synced'", (identity,)).fetchone())
                self.assertIsNone(saved)
                if (style_config.finding_source() == style_config.ReaderSource.PYTHON
                        and copy.reader_source == style_config.ReaderSource.PYTHON):
                    rows = cast(list[tuple[str]], db.execute(
                        "SELECT input_identity FROM refill_inputs WHERE input_kind='finding_declarations'").fetchall())
                    self.assertEqual({key for key, in rows}, readable)
            return readings[-1]

        held_blob = blob.rename(self.root / "unrelated-blob")
        try:
            for source in sources:
                with self.subTest(finding_source=source), mock.patch.object(style_config, "finding_source", return_value=source):
                    readings.clear()
                    self.compare_ticket_writers(ledger, ("tip-done",), without_blob,
                                                proves=("tip-done",))
                    self.assertEqual(readings[0], readings[1])
        finally:
            _ = held_blob.rename(blob)

    def _held_output(self, copy: style_ledger.Ledger) -> tuple[int, str, str]:
        location = style_ledger.LedgerLocation(self.repo, copy.database)
        with mock.patch.object(style_ledger, "ledger_location", return_value=location):
            result = self.cli("held", "list")
        return result.returncode, result.stdout, result.stderr

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_follow_groups(self) -> None:
        seed = self.ledger()
        identity = self.renamed_parent(seed)
        tip = self.commit_tip(seed, {PARENT_FILE: PARENT.replace("Parent", "Renamed")})
        replies: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            with copy.follow_outcomes():
                reading = copy.declaration_reading([identity], lambda _: True)
                self._check_writer_rollback(copy, "UPDATE ON held_findings",
                                            lambda: copy.follow_declarations([identity], tip, lambda _: True, reading=reading))
                for _ in range(2):
                    _ = self.follow_approved(copy, [identity])
                    replies.append(self._held_output(copy))
                self.assertTrue(self.built_time(copy, identity))
            return replies[-2:]

        self.compare_ticket_writers(seed, ("follow", "follow"), exercise,
                                    proves=("follow", "decide-follow-effects"))
        self.assertEqual(replies[:2], replies[2:])
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_hold_fold(self) -> None:
        rule = self.rule("fold", "tier: D\nfamily: modules\ninput_scope: file\n")
        path = "crates/alpha/src/widget_tests.rs"
        self.write(self.sources[0], "#[cfg(test)] mod widget_tests;\n")
        self.write(path, "fn sample() {}\n")
        _ = self.commit("Declare the sibling module")
        proposal = self.root / "decision.md"

        def exercise(copy: style_ledger.Ledger) -> object:
            def hold() -> style_ledger.HeldFinding:
                return copy.hold(rule, path, 1, "fn sample() {}", "restructure", "Separate item.",
                                 f"Move sample into {self.sources[0]}.", self.blob(rule), "outside")

            self._check_writer_rollback(copy, "UPDATE ON held_findings", hold)
            original = hold()
            self.assertIsInstance(original.state, style_ledger.Withdrawn)
            self.assertIsInstance(cast(style_ledger.Withdrawn, original.state).by, style_ledger.DuplicateOf)
            with copy.rules_from_checkout(self.repo):
                self.assertEqual(copy.fold_test_files(), ())
            copy.file_held(original.finding_id, proposal)
            copy.file_held(original.finding_id, proposal)
            with self.assertRaisesRegex(style_ledger.LedgerError, "cannot file finding in state filed"):
                copy.file_held(original.finding_id, self.root / "other.md")
            return original

        self.compare_ticket_writers(self.ledger(), ("hold", "fold", "hold", "fold", "file-held"), exercise,
                                    proves=("hold", "fold", "file-held", "decide-finding-hold", "decide-finding-fold"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_fold(self) -> None:
        rule = self.rule("fold", "tier: D\nfamily: modules\ninput_scope: file\n")
        path = "crates/alpha/src/widget_tests.rs"
        self.write(self.sources[0], "#[cfg(test)] mod widget_tests;\n")
        self.write(path, "fn sample() {}\n")
        _ = self.commit("Declare the sibling module")
        ledger = self.ledger()
        original = ledger.hold(rule, path, 1, "fn sample() {}", "restructure", "Separate item.",
                               "Split the module into two files.", self.blob(rule), "outside")

        def exercise(copy: style_ledger.Ledger) -> object:
            # Reproduce the old fold that included unrelated items.
            self.assertEqual(copy.fold_test_files(), ())
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("UPDATE held_findings SET after=? WHERE finding_id=?",
                               (f"Move sample into {self.sources[0]}.", original.finding_id))
            self.assertEqual(len(copy.fold_test_files()), 1)
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("UPDATE held_findings SET after=? WHERE finding_id=?", (original.after, original.finding_id))
            self.assertEqual(copy.fold_test_files(), ())
            backup = copy.database.with_name(copy.database.stem + ".before-unfold-test-files.sqlite")
            with closing(sqlite3.connect(copy.database)) as db:
                _ = db.execute("CREATE TRIGGER undo_withdrawal AFTER INSERT ON fold_withdrawals BEGIN "
                               + "UPDATE held_findings SET state='unfiled' WHERE finding_id=NEW.finding_id; END")
                before = self.ledger_contents(copy)
                with self.assertRaises(style_ledger.LedgerError) as failure:
                    _ = copy.unfold_test_files()
                self.assertEqual(str(failure.exception),
                                 "held unfold-test-files did not verify. SQLite rolled back the writes. The ledger did not change.")
                self.assertEqual(self.ledger_contents(copy), before)
                self.assertFalse(backup.exists())
                _ = db.execute("DROP TRIGGER undo_withdrawal")
            _ = copy.unfold_test_files()
            _ = copy.unfold_test_files()
            self.assertEqual(copy.named_held((original.finding_id,)), (original,))
            return original

        self.compare_ticket_writers(ledger, ("fold", "unfold", "unfold"), exercise,
                                    proves=("fold", "unfold", "decide-finding-unfold"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_duplicate(self) -> None:
        _, source, ids = self.decision_findings()
        ledger = self.ledger()
        decision = self.root / "qualified.md"
        duplicate = style_ledger.BareDuplicate(ids[1], ids[0], decision)

        def exercise(copy: style_ledger.Ledger) -> object:
            for _ in range(2):
                copy.move_issue_findings(source, {ids[0]: decision})
                copy.withdraw_duplicates((duplicate,))
                self.assertEqual(copy.moved_findings(source), dict.fromkeys(ids, decision))

            # Leave lower priority evidence in each row to check the order of the reasons.
            reasons: dict[str, style_ledger.WithdrawnBy] = {
                "body": style_ledger.RuleBodyChanged("changed"),
                "unfolded": style_ledger.FoldUndone("restored"),
                ids[1]: style_ledger.DuplicateOf(ids[0]),
                "gone": style_ledger.DeclarationGone("removed"),
                "exception": style_ledger.ExceptionVerdict(17),
                "judged": style_ledger.JudgedAgain(17),
            }
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("UPDATE held_findings SET declaration_gone_at='removed' WHERE finding_id=?", (ids[1],))
                for identity in ("body", "unfolded", "gone", "exception", "judged"):
                    _ = db.execute(
                        "INSERT INTO held_findings(finding_id,rule,path,line,text,kind,before,after,rule_blob,ticket,"
                        + "state,proposal,created_at,updated_at,duplicate_of,declaration_gone_at,withdrawn_by) "
                        + "SELECT ?,rule,path,line,text,kind,before,after,rule_blob,ticket,state,?,created_at,updated_at,?,?,17 "
                        + "FROM held_findings WHERE finding_id=?",
                        (identity, "" if identity == "judged" else str(decision),
                         ids[0] if identity in ("body", "unfolded") else "",
                         "removed" if identity in ("body", "unfolded", "gone") else "", ids[1]),
                    )
                _ = db.execute("INSERT INTO rule_body_withdrawals VALUES ('body','changed')")
                _ = db.execute("INSERT INTO fold_withdrawals VALUES ('body','restored'),('unfolded','restored')")
            listed = {item.finding_id: item for item in copy.held_findings(style_ledger.AllHeldFindings())}
            with copy.finding_reads():
                withdrawn = copy.held_findings(style_ledger.HeldFindingsInState("withdrawn"))
                self.assertEqual({item.finding_id for item in withdrawn}, set(reasons))
                self.assertEqual(withdrawn, tuple(listed[item.finding_id] for item in withdrawn))
            for identity, reason in reasons.items():
                with self.subTest(identity=identity):
                    single, = copy.named_held((identity,))
                    self.assertEqual(single, listed[identity])
                    self.assertEqual(single.state, style_ledger.Withdrawn(
                        style_ledger.NoDecision() if identity == "judged" else decision, reason))
            return listed

        self.compare_ticket_writers(ledger, ("move-issue", "duplicate"), exercise,
                                    proves=("move-issue", "duplicate", "decide-finding-duplicate", "decide-finding-move"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_live_build_refusals(self) -> None:
        rule, source, ids = self.decision_findings()
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        target = self.root / "new.md"

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", list(self.sources[:2]),
                            [rule], proposal=str(source), finding_ids=ids)
            before = self.ledger_contents(copy)
            self.assertEqual(copy.open_build_finding_ids(), set(ids))
            with self.assertRaisesRegex(style_ledger.LedgerError, "live build ticket 1"):
                copy.move_issue_findings(source, {ids[0]: target})
            with self.assertRaisesRegex(style_ledger.LedgerError, "build ticket 1 still holds"):
                copy.withdraw_duplicates((style_ledger.BareDuplicate(ids[0], ids[1], target),))
            self.assertEqual(self.ledger_contents(copy), before)
            return copy.open_build_finding_ids()

        self.compare_ticket_writers(ledger, ("add",), exercise,
                                    proves=("add", "decide-finding-builds"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_proposal_inputs(self) -> None:
        rule, source, ids = self.decision_findings()
        seed = self.ledger()
        seed.set_tip(self.initial_tip, "main")
        path = self.sources[0]
        blob = self.blob(rule)
        seed.record(rule, path, self.initial_tip, blob, "held", ticket="outside")
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            replies.append([])
            target = self.root / "new.md"
            self._check_writer_rollback(copy, "UPDATE ON held_findings",
                                        lambda: copy.move_issue_findings(source, {ids[0]: target}))
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for _ in range(2):
                    with self.assertRaisesRegex(style_ledger.LedgerError, "cannot record clean with open held rows: " + ids[0]):
                        copy.record(rule, path, self.initial_tip, blob, "clean", ticket="outside")
                    self.assertEqual(copy.proposal_paths(), (source,))
                    result = self.cli("held", "list", "--json")
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
                    snapshot = self.root / f"status-{len(replies)}-{len(replies[-1])}.sqlite"
                    with closing(sqlite3.connect(copy.database)) as original, closing(sqlite3.connect(snapshot)) as database:
                        original.backup(database)
                    with (closing(style_ledger.Ledger(self.repo, snapshot)) as status,
                          mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(status))):
                        result = self.cli("status", "--json")
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
            copy.move_issue_findings(source, {ids[0]: target})
            return replies[-1]

        self.compare_ticket_writers(seed, ("move-issue", "generation", "generation", "move-issue"), exercise,
                                    proves=("move-issue", "decide-finding-paths"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_proposal_filters_and_move_refusals(self) -> None:
        _, source, ids = self.decision_findings()
        ledger = self.ledger()
        target = self.root / "new.md"

        def exercise(copy: style_ledger.Ledger) -> object:
            self.assertEqual(copy.proposal_paths(), (source,))
            self.assertEqual({item.finding_id for item in copy.proposal_findings(source)}, set(ids))
            self.assertFalse(copy.open_build_finding_ids())
            with self.assertRaisesRegex(style_ledger.LedgerError, "cannot file finding in state filed"):
                copy.file_held(ids[0], target)
            with self.assertRaisesRegex(style_ledger.LedgerError, "finding is not filed"):
                copy.move_issue_findings(target, {ids[0]: source})
            self._check_writer_rollback(copy, "UPDATE ON held_findings",
                                        lambda: copy.move_issue_findings(source, {ids[0]: target}))
            for _ in range(2):
                copy.move_issue_findings(source, {ids[0]: target})
            with self.assertRaisesRegex(style_ledger.LedgerError, "moved from"):
                copy.move_issue_findings(source, {ids[0]: source})
            self.assertEqual(copy.proposal_findings(target)[0].finding_id, ids[0])
            return copy.proposal_findings(target)

        self.compare_ticket_writers(ledger, ("move-issue",) * 2, exercise,
                                    proves=("move-issue", "decide-finding-proposal"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_empty_recheck(self) -> None:
        self._use_reader_protocol()
        seed = self.ledger()
        seed.set_tip(self.initial_tip)
        with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              closing(style_ledger.Ledger(self.repo, seed.database)) as copy,
              mock.patch.object(_rule_request, "read", side_effect=AssertionError("empty recheck read the repository")),
              mock.patch.object(subprocess, "Popen", side_effect=AssertionError("empty recheck started a process"))):
            self.assertEqual(copy.recheck_merged_findings(), ())

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_recheck_cli(self) -> None:
        seed, _, _, _, checkpoint = self.checkpointed_decision_ticket()
        self.assertEqual(seed.ticket_merge("1"), ())
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE held_findings SET state='filed',built_at='' WHERE build_ticket='1'")
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            replies.append([])
            self._check_writer_rollback(copy, "UPDATE ON held_findings", copy.recheck_merged_findings)
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                for commit in (self.initial_tip, checkpoint, checkpoint):
                    with closing(sqlite3.connect(copy.database)) as db, db:
                        _ = db.execute("UPDATE tickets SET checkpoint=? WHERE id='1'", (commit,))
                    result = self.cli("held", "recheck-merged")
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
            self.assertTrue(replies[-1][0][1])
            self.assertEqual(replies[-1][1:], [(0, "", "")] * 2)
            return replies[-1]

        self.compare_ticket_writers(seed, ("build-change",) * 3, exercise,
                                    proves=("build-change/recheck", "decide-finding-recheck"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_recheck(self) -> None:
        ledger, _, _, ids, checkpoint = self.checkpointed_decision_ticket()
        self.assertEqual(ledger.ticket_merge("1"), ())
        with closing(sqlite3.connect(ledger.database)) as db, db:
            _ = db.execute("UPDATE held_findings SET state='filed',built_at='' WHERE build_ticket='1'")

        outer = "fn label(checkout_info: usize) {"
        site = "    map(|g| g + 1)"
        for path in self.sources[:2]:
            self.write(path, f"{outer}\n{site}\n}}\n")
        blocked = self.commit("Keep an outer parameter in scope")
        self.write(PARENT_FILE, "pub enum Outcome { Old }\n")
        absent = self.commit("Keep the old variant")

        site_text = "// legacy site"
        self.write(PARENT_FILE, f"{site_text}\npub enum Outcome {{ Old }}\n")
        legacy_base = self.commit("Keep the old name at the legacy site")
        self.write(PARENT_FILE, f"{site_text}\npub enum Outcome {{ New }}\n")
        legacy_tip = self.commit("Apply the qualified rename")

        def exercise(copy: style_ledger.Ledger) -> object:
            block = style_ledger.OuterBindingBlocked("rename blocked by outer binding 'checkout_info' at line 1",
                                                    "checkout_info", 1, outer)
            copy.record_rename_block(ids[0], block)
            copy.record_gate_rename_refusals("1", [(ids[0], "first"), (ids[1], "second")])
            copy.record_gate_rename_refusals("1", [(ids[1], "changed")])
            with closing(sqlite3.connect(copy.database)) as db:
                self.assertEqual(db.execute("SELECT * FROM rename_gate_refusals").fetchall(), [("1", ids[1], "changed")])
            unchecked = approved_renames.NoAppliedCheck("rename")
            missing = approved_renames.RenameNotApplied(PARENT_FILE)
            for cause in (unchecked, block, missing):
                with closing(sqlite3.connect(copy.database)) as db, db:
                    target = self.initial_tip if cause == unchecked else blocked if cause == block else absent
                    _ = db.execute("UPDATE tickets SET checkpoint=?,base=? WHERE id='1'", (target, target))
                    if cause == block:
                        _ = db.execute("UPDATE held_findings SET ticket='1',line=2,text=?,before='g',after='checkout_info'", (site,))
                    elif cause == missing:
                        _ = db.execute("UPDATE held_findings SET path=?,ticket='outside',before='Outcome::Old',after='Outcome::New'",
                                       (PARENT_FILE,))
                failures = copy.recheck_merged_findings()
                self.assertEqual([failure.cause for failure in failures], [cause] * 2)
                if cause == block:
                    with closing(sqlite3.connect(copy.database)) as db, db:
                        _ = db.execute("UPDATE held_findings SET build_ticket='1'")
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("UPDATE tickets SET checkpoint=?,base=? WHERE id='1'", (checkpoint, self.initial_tip))
                for item in ledger.named_held(ids):
                    _ = db.execute("UPDATE held_findings SET path=?,line=?,text=? WHERE finding_id=?",
                                   (item.path, item.line, item.text, item.finding_id))
            for target, base, origin in ((checkpoint, self.initial_tip, "outside"), (legacy_tip, legacy_base, "1")):
                with self.subTest(origin=origin):
                    if origin == "1":
                        with closing(sqlite3.connect(copy.database)) as db, db:
                            _ = db.execute("UPDATE tickets SET checkpoint=?,base=? WHERE id='1'", (target, base))
                            _ = db.execute("UPDATE held_findings SET state='filed',built_at='',build_ticket='1',ticket=?,anchor_commit='',"
                                           + "path=?,line=1,text=? WHERE finding_id IN (?,?)", (origin, PARENT_FILE, site_text, *ids))
                        _ = self.git("config", "diff.orderFile", "missing-order-file")
                        with self.assertRaises(subprocess.CalledProcessError):
                            _ = self.git("diff", base, target, "--", PARENT_FILE)
                    try:
                        self.assertEqual(copy.recheck_merged_findings(), ())
                    finally:
                        if origin == "1":
                            _ = self.git("config", "--unset", "diff.orderFile")
            return copy.named_held(ids)

        self.compare_ticket_writers(ledger, ("build-change",) * 7, exercise,
                                    proves=("build-change/block", "build-change/gate", "build-change/recheck", "decide-finding-recheck"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_unbuilt(self) -> None:
        ledger, _, _, ids, _ = self.checkpointed_decision_ticket()
        self.assertEqual(ledger.ticket_merge("1"), ())
        with closing(sqlite3.connect(ledger.database)) as db, db:
            _ = db.execute("UPDATE held_findings SET state='filed',built_at='' WHERE build_ticket='1'")

        def exercise(copy: style_ledger.Ledger) -> object:
            actor = style_ledger.ReadByPerson("ana")
            unbuilt = copy.mark_unbuilt(ids, actor)
            self.assertEqual(unbuilt, ids)
            with self.assertRaisesRegex(style_ledger.LedgerError, "no merged build ticket"):
                _ = copy.mark_unbuilt(ids, actor)
            return unbuilt

        self.compare_ticket_writers(ledger, ("build-change",), exercise,
                                    proves=("build-change/unbuilt", "decide-finding-marks/mark_unbuilt"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_move(self) -> None:
        ledger = self.ledger()
        _ = self.commit_tip(ledger, {PARENT_FILE: PARENT})
        _, (identity,) = self.judge_parent(ledger, ((2, "old: u32,"),))
        _ = self.commit_tip(ledger, {PARENT_FILE: None, MOVED_FILE: PARENT})

        def exercise(copy: style_ledger.Ledger) -> object:
            self.assertIsInstance(self.follow_approved(copy, [identity])[0], style_ledger.DeclarationMoved)
            self.assertEqual(copy.named_held((identity,))[0].path, MOVED_FILE)
            return copy.named_held((identity,))

        self.compare_ticket_writers(ledger, ("follow",), exercise,
                                    proves=("follow",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_remove(self) -> None:
        ledger = self.ledger()
        _ = self.commit_tip(ledger, {PARENT_FILE: PARENT, TWIN_FILE: TWIN})
        _, (identity,) = self.judge_parent(ledger, ((2, "old: u32,"),))
        _ = self.commit_tip(ledger, {PARENT_FILE: None})

        def exercise(copy: style_ledger.Ledger) -> object:
            self.assertIsInstance(self.follow_approved(copy, [identity])[0], style_ledger.DeclarationRemoved)
            self.assertIsInstance(copy.named_held((identity,))[0].state, style_ledger.Withdrawn)
            return copy.named_held((identity,))

        self.compare_ticket_writers(ledger, ("follow",), exercise,
                                    proves=("follow",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_site(self) -> None:
        ledger, finding, _, tip = self.site_with_comment_checkpoint()

        def exercise(copy: style_ledger.Ledger) -> object:
            with copy.selection_write(), copy.selection_effect():
                db = cast(sqlite3.Connection, getattr(copy, "_connection"))
                _ = db.execute("SAVEPOINT inactive_site")
                _ = db.execute("UPDATE judgments SET generation=generation+1 WHERE ticket=?", (finding.ticket,))
                _ = db.execute("UPDATE held_findings SET after='changed' WHERE finding_id=?", (finding.finding_id,))
                changed, = copy.named_held((finding.finding_id,))
                self.assertEqual(copy.finding_site(changed, tip),
                                 style_ledger.NeedsJudgment("judgment belongs to an inactive rule generation"))
                _ = db.execute("ROLLBACK TO inactive_site")
                _ = db.execute("RELEASE inactive_site")
                for requested in ((finding,), (finding, finding)):
                    site = copy.finding_sites(requested, tip)[finding.finding_id]
                    assert isinstance(site, style_ledger.UnchangedSite)
                    self.assertEqual((site.path, site.line), (finding.path, 2))
                stale = replace(finding, text="a different finding")
                self.assertIsInstance(copy.finding_site(stale, tip), style_ledger.NeedsJudgment)
            self.assertIsInstance(copy.finding_site(finding, tip), style_ledger.UnchangedSite)
            outcome, = self.follow_approved(copy, [finding.finding_id])
            self.assertIsInstance(outcome, style_ledger.FindingSite)
            self.assertEqual(copy.named_held((finding.finding_id,))[0].line, 2)
            return outcome

        self.compare_ticket_writers(ledger, ("follow",), exercise,
                                    proves=("follow",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_names(self) -> None:
        seed, _, _, _, commit = self.checkpointed_decision_ticket()
        results: list[list[tuple[str, ...]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            ticket = copy.ticket_get("1")
            before = self.ledger_contents(copy)
            results.append([])
            with copy.selection_write(), copy.selection_effect():
                for name, specs in (("New", ("*.rs",)), ("New", ("*.rs", "*.md")), ("New", ("*.md",)),
                                    ("crate::New", ("*.rs",)), ("New", ("*.rs",))):
                    results[-1].append(copy.files_naming(commit, name, specs))
            for _ in range(2):
                plan = copy.reservation_plan(ticket, self.initial_tip, frozenset((self.initial_tip, commit)))
                assert isinstance(plan, style_ledger.TicketReservation)
                results[-1].append(tuple(sorted(plan.paths)))
                for name in ("Outcome", "New", "absent_name"):
                    results[-1].append(copy.files_naming(commit, name))
                    results[-1].append(copy.files_naming(commit, name, ("*.rs", "*.md")))
            self.assertEqual(self.ledger_contents(copy), before)
            self._check_writer_rollback(copy, "INSERT ON processed_tips", lambda: copy.tip_done(commit))
            copy.tip_done(commit)
            return results[-1]

        self.compare_ticket_writers(seed, ("tip-done", "tip-done"), exercise,
                                    proves=("decide-search-matches", "decide-search-plan"))
        self.assertEqual(results[0], results[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_name_domain(self) -> None:
        seed, _, _, _, tip = self.checkpointed_decision_ticket()
        results: list[tuple[str, ...]] = []
        pages: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            before = self.ledger_contents(copy)
            for _ in range(2):
                for name in ("New", "Outcome", "Out", "absent_name"):
                    results.append(copy.files_naming(tip, name))
                pages.append(self._held_output(copy))
            self.assertEqual(self.ledger_contents(copy), before)
            self._check_writer_rollback(copy, "INSERT ON processed_tips", lambda: copy.tip_done(tip))
            copy.tip_done(tip)
            return pages[-2:], results[-8:]

        self.compare_ticket_writers(seed, ("tip-done", "tip-done"), exercise,
                                    proves=("decide-search-domain",))
        self.assertTrue(results[0])
        self.assertEqual(results[2], ())
        self.assertEqual(results[:8], results[8:])
        self.assertEqual(pages[:2], pages[2:])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_applied_single(self) -> None:
        seed, _, _, ids, commit = self.checkpointed_decision_ticket()
        replies: list[approved_renames.AppliedCheck] = []
        pages: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            finding = tuple(copy.named_held(ids))[0]
            before = self.ledger_contents(copy)
            for _ in range(2):
                answer = copy.applied_check(finding, commit)
                self.assertIsInstance(answer, approved_renames.AppliedInCode)
                replies.append(answer)
                pages.append(self._held_output(copy))
            self.assertEqual(self.ledger_contents(copy), before)
            self._check_writer_rollback(copy, "INSERT ON processed_tips", lambda: copy.tip_done(commit))
            copy.tip_done(commit)
            return pages[-2:], replies[-2:]

        self.compare_ticket_writers(seed, ("tip-done", "tip-done"), exercise,
                                    proves=("decide-build-inputs/named",))
        self.assertEqual(replies[:2], replies[2:])
        self.assertEqual(pages[:2], pages[2:])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_rename_batch(self) -> None:
        seed, _, _, ids, commit = self.checkpointed_decision_ticket()
        replies: list[dict[str, approved_renames.AppliedCheck]] = []

        changed: list[object] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            findings = tuple(copy.named_held(ids))
            self.assertEqual(copy.named_held((*reversed(ids), *ids)), findings)
            self.assertEqual(copy.named_held((ids[0][:-1],)), (next(row for row in findings if row.finding_id == ids[0]),))
            for name, message in (("", "matches"), ("missing", "no finding missing")):
                with self.assertRaisesRegex(style_ledger.LedgerError, message):
                    _ = copy.named_held((name,))
            for _ in range(2):
                before = self.ledger_contents(copy)
                answers = copy.proposal_applied_check(findings, commit)
                self.assertEqual(tuple(answers), tuple(item.finding_id for item in findings))
                self.assertTrue(all(isinstance(answer, approved_renames.AppliedInCode) for answer in answers.values()))
                self.assertEqual(self.ledger_contents(copy), before)
                replies.append(answers)
            with copy.selection_write():
                self.assertEqual(copy.proposal_applied_check(findings, commit), replies[-1])
                self.assertEqual(copy.applied_check(findings[0], commit), replies[-1][findings[0].finding_id])
                db = cast(sqlite3.Connection, getattr(copy, "_connection"))
                _ = db.execute("UPDATE held_findings SET before='Outcome::New',after='Outcome::Old' WHERE finding_id=?",
                               (ids[0],))
                updated = copy.named_held(ids)
                answers = copy.proposal_applied_check(updated, commit)
                self.assertNotEqual(answers, replies[-1])
                built = cast(Callable[..., style_ledger.BuiltEntryEvidence], getattr(copy, "_built_check"))
                target = next(row for row in updated if row.finding_id == ids[0])
                self.assertEqual(built(target, commit).outcome, answers[ids[0]])
                _ = db.execute("UPDATE held_findings SET before='old',after='fresh',line=1,text='let old = 1;' WHERE finding_id=?",
                               (ids[0],))
                bindings = cast(Callable[..., tuple[approved_renames.BindingRename, ...]], getattr(copy, "_binding_renames"))
                pairs = bindings(copy.ticket_get("1"), target.path, commit)
                self.assertEqual(len(pairs), 1)
                changed.append((answers, pairs))
            self._check_writer_rollback(copy, "INSERT ON processed_tips", lambda: copy.tip_done(commit))
            copy.tip_done(commit)
            return changed[-1], replies[-2:]

        self.compare_ticket_writers(seed, ("tip-done", "tip-done"), exercise,
                                    proves=("decide-build-inputs/named",))
        self.assertEqual(changed[0], changed[1])
        self.assertEqual(replies[:2], replies[2:])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_build_cli(self) -> None:
        seed, _, _, ids, checkpoint = self.checkpointed_decision_ticket()
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            replies.append([])
            def command(code: int, action: str, identity: str, *options: str) -> None:
                before = self.ledger_contents(copy)
                result = self.cli("held", action, "--id", identity, *options, success=not code)
                self.assertEqual(result.returncode, code, result.stderr)
                replies[-1].append((code, result.stdout, result.stderr))
                if code:
                    self.assertEqual(self.ledger_contents(copy), before)

            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                command(2, "built", ids[0])
                command(2, "unbuilt", ids[1], "--by", "ana")
                command(2, "built", ids[0], "--commit", checkpoint)
                command(2, "built", ids[0], "--commit", "absent")
                command(2, "built", "absent", "--commit", checkpoint)
                command(2, "built", "absent", "--commit", "missing-merge")
                command(2, "built", "absent", "--commit", self.initial_tip)
                with closing(sqlite3.connect(copy.database)) as db, db:
                    _ = db.execute("UPDATE tickets SET state='merged' WHERE id='1'")
                command(2, "built", ids[0], "--commit", self.initial_tip)
                self._check_writer_rollback(copy, "UPDATE ON held_findings",
                                            lambda: copy.mark_built_at_merge(ids, checkpoint, style_ledger.NotReadByPerson()))
                command(0, "built", ids[0], "--commit", checkpoint)
                command(2, "built", ids[0], "--commit", checkpoint)
                command(0, "built", ids[0])
                command(2, "unbuilt", ids[0], "--by", "ana")
                command(0, "unbuilt", ids[1], "--by", "ana")
                command(2, "unbuilt", ids[1], "--by", "ana")
                command(2, "built", ids[1])
            return replies[-1]

        self.compare_ticket_writers(seed, ("build-change",) * 3, exercise,
                                    proves=("build-change/built", "build-change/unbuilt"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_build_marks(self) -> None:
        ledger, _, _, ids, _ = self.checkpointed_decision_ticket()
        self.assertEqual(ledger.ticket_merge("1"), ())
        replies: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            readings = {ids[0]: style_ledger.ReadByPerson("ana")}
            self._check_writer_rollback(copy, "UPDATE ON held_findings", lambda: copy.record_person_applied(readings))
            copy.record_person_applied(readings)
            copy.record_person_applied(readings)
            replies.append(self._held_output(copy))
            with self.assertRaisesRegex(style_ledger.LedgerError, "cannot mark a built finding unbuilt"):
                _ = copy.mark_unbuilt((ids[0],), style_ledger.ReadByPerson("ana"))
            return replies[-1]

        self.compare_ticket_writers(ledger, ("build-change",) * 3, exercise,
                                    proves=("build-change/unbuilt", "decide-finding-marks/mark_unbuilt",
                                            "decide-finding-marks/record_person_applied"))
        self.assertEqual(replies[0], replies[1])
        self.assertEqual(replies[0][0], 0)

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_build(self) -> None:
        ledger, _, _, ids, _ = self.checkpointed_decision_ticket()
        self.assertEqual(ledger.ticket_merge("1"), ())
        with closing(sqlite3.connect(ledger.database)) as db, db:
            _ = db.execute("UPDATE held_findings SET state='filed',built_at='' WHERE build_ticket='1'")

        def exercise(copy: style_ledger.Ledger) -> object:
            state = "UPDATE tickets SET state=? WHERE id='1'"
            with self._proof_change(copy, state, "checkpointed"):
                with self.assertRaisesRegex(style_ledger.LedgerError, "still holds"):
                    copy.mark_built(ids[0])
            with self._proof_change(copy, state, "merged"):
                copy.mark_built(ids[0])
            copy.mark_built(ids[0])
            change = "UPDATE held_findings SET state=? WHERE finding_id=?"
            with self._proof_change(copy, change, "built", ids[1]):
                self.assertEqual(copy.recheck_merged_findings(), ())
            with self._proof_change(copy, change, "filed", ids[1]):
                self.assertEqual(copy.recheck_merged_findings(), ())
            self.assertEqual(copy.recheck_merged_findings(), ())
            self.assertTrue(all(isinstance(item.state, style_ledger.Built) for item in copy.named_held(ids)))
            with self.assertRaisesRegex(style_ledger.LedgerError, "cannot mark a built finding built"):
                _ = copy.mark_built_at_merge(ids, copy.synced_commit(), style_ledger.NotReadByPerson())
            copy.record_person_applied({ids[0]: style_ledger.ReadByPerson("ana")})
            copy.return_to_filed({ids[0]: style_ledger.NotReadByPerson(), ids[1]: style_ledger.ReadByPerson("sam")})
            with self.assertRaisesRegex(style_ledger.LedgerError, "not built"):
                copy.return_to_filed({ids[0]: style_ledger.NotReadByPerson()})
            return copy.named_held(ids)

        def batch(copy: style_ledger.Ledger) -> object:
            tip = copy.synced_commit()
            state = "UPDATE tickets SET state=? WHERE id='1'"
            with self._proof_change(copy, state, "checkpointed"):
                with self.assertRaisesRegex(style_ledger.LedgerError, "still holds"):
                    _ = copy.mark_built_at_merge(ids, tip, style_ledger.NotReadByPerson())
            with self._proof_change(copy, state, "merged"):
                results = copy.mark_built_at_merge((*reversed(ids), *ids), tip, style_ledger.ReadByPerson("ana"))
            self.assertEqual(results, tuple(style_ledger.BuiltAtMerge(identity, tip, style_ledger.NotReadByPerson())
                                            for identity in sorted(ids)))
            self.assertTrue(all(isinstance(item.state, style_ledger.Built) for item in copy.named_held(ids)))
            return results

        self.compare_ticket_writers(ledger, ("build-change",), batch,
                                    proves=("build-change/built", "decide-proof-rows/build/mark_built_at_merge"))
        self.compare_ticket_writers(ledger, ("build-change",) * 4, exercise,
                                    proves=("build-change/built", "build-change/confirm", "build-change/refile",
                                            "decide-proof-rows/build/mark_built",
                                            "decide-proof-rows/recheck_merged", "decide-finding-marks/return_to_filed"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_need(self) -> None:
        rule = self.rule("need")
        self.set_tip(self.initial_tip)
        identity = self.hold_finding(rule, 1)
        seed = self.ledger()
        path = self.sources[1]
        replies: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            self._check_writer_rollback(copy, "INSERT ON finding_needs", lambda: copy.finding_need(identity, path))
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                for key, name, reason in ((identity, path, ""), (identity, path, ""),
                                          ("missing", path, "unknown held finding missing"),
                                          (identity, "../outside", "path must be relative")):
                    result = self.cli("held", "need", "--finding", key, "--path", name, success=not reason)
                    self.assertEqual(result.returncode, 2 if reason else 0)
                    self.assertIn(reason, result.stderr)
                    replies.append((result.returncode, result.stdout, result.stderr))
            self.assertEqual(copy.finding_needs(identity, acquired_only=True), (path,))
            self.assertEqual(copy.finding_needs(identity, _computed=("first", path, "first")), ("first", path))
            copy.finding_need(identity, "./" + path)
            return replies[-4:]

        self.compare_ticket_writers(seed, ("finding-need", "finding-need"), exercise,
                                    proves=("finding-need", "decide-reservation-need"))
        self.assertEqual(replies[:4], replies[4:])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_blocked_need(self) -> None:
        rule = self.rule("blocked")
        self.set_tip(self.initial_tip)
        identity = self.hold_finding(rule, 1)
        ledger = self.ledger()
        path = self.sources[1]
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        ledger.ticket_assign("1", "main")

        def exercise(copy: style_ledger.Ledger) -> object:
            with closing(sqlite3.connect(copy.database)) as db:
                with db:
                    _ = db.execute("UPDATE held_findings SET build_ticket='1' WHERE finding_id=?", (identity,))
                    _ = db.execute("INSERT INTO ticket_publications VALUES ('1','main','a','b','[]','','')")
                before = self.ledger_contents(copy)
                with self.assertRaisesRegex(style_ledger.LedgerError, "1: publication is pending"):
                    copy.finding_need(identity, path)
                self.assertEqual(self.ledger_contents(copy), before)
                with db:
                    _ = db.execute("DELETE FROM ticket_publications")
                    _ = db.execute("UPDATE held_findings SET build_ticket='' WHERE finding_id=?", (identity,))
                    _ = db.execute("UPDATE ticket_reservations SET ticket='missing' WHERE ticket='1'")
                with self.assertRaisesRegex(style_ledger.LedgerError, "1: missing saved reservation"):
                    copy.finding_need(identity, path)
                with db:
                    _ = db.execute("UPDATE ticket_reservations SET ticket='1' WHERE ticket='missing'")
            ticket = copy.ticket_get("1")
            ticket["finding_ids"] = [identity]
            copy.check_blocked_needs(ticket)
            for _ in range(2):
                copy.finding_need(identity, path)
                with self.assertRaisesRegex(style_ledger.LedgerError, f"1: blocked need: {path}"):
                    copy.check_blocked_needs(ticket)
                self.assertEqual(copy.finding_needs(identity), (path,))
                self.assertEqual(copy.finding_needs(identity, acquired_only=True), ())
            return copy.finding_needs(identity)

        self.compare_ticket_writers(ledger, ("finding-need", "finding-need"), exercise,
                                    proves=("finding-need", "decide-reservation-blocked"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_legacy_waive(self) -> None:
        rule = self.rule("legacy")
        self.set_tip(self.initial_tip)
        identity = self.hold_finding(rule, 1)
        ledger = self.ledger()
        with closing(sqlite3.connect(ledger.database)) as db, db:
            _ = db.execute("UPDATE held_findings SET state='waived',waive_provenance='unrecorded' WHERE finding_id=?", (identity,))

        def exercise(copy: style_ledger.Ledger) -> object:
            with self.assertRaisesRegex(style_ledger.LedgerError, "unrecorded"):
                _ = copy.replace_held(identity, "correct")
            person = style_ledger.WaiveUndoneBy("ana")
            restored = copy.replace_held(identity, "correct", person)
            self.assertEqual(restored.waive_undo, person)
            with self.assertRaisesRegex(style_ledger.LedgerError, "cannot replace"):
                _ = copy.replace_held(identity, "again", person)
            return restored

        self.compare_ticket_writers(ledger, ("replace-held",), exercise,
                                    proves=("replace-held",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_open_inputs(self) -> None:
        seed, rule, base = self.removed_ticket()
        path = self.sources[0]
        identity = self.hold_finding(rule, 1, ticket="1")
        self.record(rule, path, base, "held", ticket="1")
        self.write(path, "pub fn changed() {}")
        changed = self.commit("Change a held input")
        seed.set_tip(changed, "main")
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            replies.append([])
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for commit in (base, base, changed, changed):
                    result = self.cli("record", "--rule", rule, "--ticket", "27001", "--rule-blob", self.blob(rule), "--path", path,
                                      "--commit", commit, "--verdict", "clean", "--worker", "judge",
                                      "--input-scope", "rule", success=commit == changed)
                    self.assertEqual(result.returncode, 2 if commit == base else 0)
                    if commit == base:
                        self.assertIn(identity, result.stderr)
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
            def decline() -> dict[str, style_ledger.DeclineOutcome]:
                return copy.decline_findings((identity,), "Keep", style_ledger.WaiveByPerson("ana"))

            self._check_writer_rollback(copy, "UPDATE ON held_findings", decline)
            self.assertIsInstance(decline()[identity], style_ledger.InputChangedSinceJudged)
            return replies[-1]

        self.compare_ticket_writers(seed, ("generation",) * 2 + ("generation", "record") * 2 + ("waive-held",) * 2, exercise,
                                    proves=("waive-held",))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_decline_manifest(self) -> None:
        self.set_tip(self.initial_tip)
        rule = self.rule("manifest", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        seed = self.ledger()
        ids = [seed.hold(rule, path, 1, "Split", "restructure", "before", "after", self.blob(rule), "outside").finding_id
               for path in self.sources[:2]]
        seed.record(rule, "crates/alpha", self.initial_tip, self.blob(rule), "held")
        replies: list[list[str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            replies.append([])
            def decline(identity: str) -> style_ledger.DeclineOutcome:
                return copy.decline_findings((identity,), "Keep", style_ledger.WaiveByPerson("ana"))[identity]

            with self.assertRaisesRegex(style_ledger.LedgerError, "unknown held finding") as error:
                _ = decline("missing")
            replies[-1].append(str(error.exception))
            with self.assertRaisesRegex(style_ledger.LedgerError, "unknown held finding first"):
                _ = copy.decline_findings((ids[0], "first", "second"), "Keep", style_ledger.WaiveByLedger())
            with self.assertRaisesRegex(style_ledger.LedgerError, "held waive --person requires a name"):
                _ = copy.decline_findings(ids, "Keep", style_ledger.WaiveByPerson(" "))
            self.assertEqual(copy.latest_held_judgments(), {(rule, "crates/alpha"): self.initial_tip})
            self.assertIsInstance(decline(ids[0]), style_ledger.CellStillHeld)
            self._check_writer_rollback(copy, "UPDATE ON judgments", lambda: decline(ids[1]))
            for expected in (style_ledger.CellWaived, style_ledger.NoHeldJudgment):
                outcome = decline(ids[1])
                self.assertIsInstance(outcome, expected)
                replies[-1].append(repr(outcome))
            return replies[-1]

        self.compare_ticket_writers(seed, ("waive-held",) * 4, exercise,
                                    proves=("waive-held", "decide-finding-decline-cells"))
        self.assertEqual(replies[0], replies[1])

        manifest = "crates/alpha/Cargo.toml"
        self.write(manifest, (self.repo / manifest).read_text() + "\n# New input\n")
        changed = self.commit("Change the manifest between declines")
        definition = self.rule_dir / "manifest.md"
        original = definition.read_text()

        def refresh(copy: style_ledger.Ledger) -> object:
            actor = style_ledger.WaiveByPerson("ana")
            shared = style_config.ticket_source() is style_config.ReaderSource.RUST
            with _rule_request.session() if shared else nullcontext():
                self.assertIsInstance(copy.decline_findings(ids[:1], "Keep", actor)[ids[0]], style_ledger.CellStillHeld)
            copy.set_tip(changed)
            self.assertIsInstance(copy.decline_findings(ids[1:], "Keep", actor)[ids[1]], style_ledger.InputChangedSinceJudged)
            copy.set_tip(self.initial_tip)
            definition.unlink()
            try:
                self.assertIsInstance(copy.decline_findings(ids, "Keep", actor)[ids[0]], style_ledger.InputChangedSinceJudged)
            finally:
                _ = definition.write_text(original)
            return copy.latest_held_judgments()

        self.compare_ticket_writers(seed, ("waive-held", "set-tip", "waive-held", "set-tip", "waive-held"), refresh,
                                    proves=("waive-held",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_checkpoint_inputs(self) -> None:
        seed, rule, base = self.removed_ticket()
        first, second = self.sources[:2]
        seed.record(rule, first, base, self.blob(rule), "clean", ticket="1", worker="judge",
                    input_scope=style_ledger.DeclaredInputScope.RULE, reads=(second,))
        self.record(rule, second, base, ticket="1", input_scope=style_ledger.DeclaredInputScope.FILE)
        self.write(second, "pub fn updated() {}\n")
        end = self.commit("Change the file that both judgments read")
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            replies.append([])
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for omitted in ("moves", ""):
                    with self.subTest(omitted=omitted):
                        if omitted:
                            with closing(sqlite3.connect(copy.database)) as db, db:
                                plan, = cast(tuple[str], db.execute("SELECT plan FROM ticket_reservations WHERE ticket='1'").fetchone())
                                _ = db.execute("UPDATE ticket_reservations SET plan=json_remove(plan, '$.moves') WHERE ticket='1'")
                            before = self.ledger_contents(copy)
                            rust = style_config.ticket_source() is style_config.ReaderSource.RUST
                            with self.assertRaisesRegex(sqlite3.OperationalError if rust else KeyError, "moves"):
                                copy.ticket_checkpoint("1", end)
                            self.assertEqual(self.ledger_contents(copy), before)
                            with closing(sqlite3.connect(copy.database)) as db, db:
                                _ = db.execute("UPDATE ticket_reservations SET plan=? WHERE ticket='1'", (plan,))
                            continue
                        self._check_writer_rollback(copy, "UPDATE ON tickets", lambda: copy.ticket_checkpoint("1", end))
                        for _ in range(2):
                            result = self.cli("ticket", "checkpoint", "--id", "1", "--commit", end)
                            replies[-1].append((result.returncode, result.stdout, result.stderr))
                        self.assertEqual({row.commit for row in copy.latest_ticket_judgments("1")}, {end})
            return replies[-1]

        self.compare_ticket_writers(seed, ("checkpoint",) * 2, exercise,
                                    proves=("checkpoint",))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_decline_cells(self) -> None:
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        rule = self.rule("cells")
        ids = tuple(ledger.hold(rule, path, 1, "site", "rename", "old", "new", self.blob(rule), "outside").finding_id
                    for path in self.sources[:2])
        for path in self.sources[:2]:
            self.record(rule, path, self.initial_tip, "held")

        def exercise(copy: style_ledger.Ledger) -> object:
            for _ in range(2):
                result = copy.decline_findings(ids, "Keep both", style_ledger.WaiveByPerson("ana"))
                self.assertEqual(tuple(result), ids)
                self.assertEqual(copy.latest_held_judgments(), {})
            self.assertTrue(all(isinstance(item.state, style_ledger.Waived) for item in copy.named_held(ids)))
            return copy.latest_held_judgments()

        self.compare_ticket_writers(ledger, ("waive-held", "waive-held"), exercise,
                                    proves=("waive-held", "decide-finding-decline"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_waive(self) -> None:
        rule = self.rule("waive")
        self.set_tip(self.initial_tip)
        identity = self.hold_finding(rule, 1)
        self.record(rule, self.sources[0], self.initial_tip, "held")
        ledger = self.ledger()

        def exercise(copy: style_ledger.Ledger) -> object:
            actor = style_ledger.WaiveByUnit("36001")
            copy.waive_held(identity, actor)
            copy.waive_held(identity, actor)
            result = copy.decline_findings((identity,), "Keep the name", style_ledger.WaiveByPerson("ana"))
            self.assertIsInstance(result[identity], style_ledger.CellWaived)
            self.assertEqual(copy.latest_held_judgments(), {})
            person = style_ledger.WaiveUndoneBy("sam")
            original = (self.rule_dir / "waive.md").read_text()
            try:
                _ = (self.rule_dir / "waive.md").write_text(original + "\nA new rule body.\n")
                with self.assertRaisesRegex(style_ledger.LedgerError, "rule changed since judged"):
                    _ = copy.unwaive_held((identity,), person)
            finally:
                _ = (self.rule_dir / "waive.md").write_text(original)
            self.assertEqual(copy.unwaive_held((identity,), person), (identity,))
            with self.assertRaisesRegex(style_ledger.LedgerError, "cannot unwaive"):
                _ = copy.unwaive_held((identity,), person)
            self.assertEqual(copy.latest_held_judgments(), {(rule, self.sources[0]): self.initial_tip})
            return result

        self.compare_ticket_writers(ledger, ("waive-held", "waive-held", "unwaive-held"), exercise,
                                    proves=("waive-held", "unwaive-held", "decide-finding-restore-cells"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_waiver_ownership_and_rollback(self) -> None:
        rule = self.rule("ownership")
        self.set_tip(self.initial_tip)
        identity = self.hold_finding(rule, 1)
        ledger = self.ledger()

        def exercise(copy: style_ledger.Ledger) -> object:
            person = style_ledger.WaiveByPerson("ana")
            with self.assertRaisesRegex(style_ledger.LedgerError, "did not judge"):
                copy.waive_held(identity, style_ledger.WaiveByUnit("other"))
            self._check_writer_rollback(copy, "UPDATE ON held_findings", lambda: copy.waive_held(identity, person))
            copy.waive_held(identity, person)
            copy.waive_held(identity, style_ledger.WaiveByUnit("36001"))
            with self.assertRaisesRegex(style_ledger.LedgerError, "person-attributed"):
                _ = copy.replace_held(identity, "new")
            copy.waive_held(identity, style_ledger.WaiveByLedger())
            with self.assertRaisesRegex(style_ledger.LedgerError, "cannot replace a ledger waive"):
                _ = copy.replace_held(identity, "new")
            return copy.latest_held_judgments()

        self.compare_ticket_writers(ledger, ("waive-held",) * 3, exercise,
                                    proves=("waive-held",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_replace(self) -> None:
        rule = self.rule("replace")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        ledger.ticket_add("1", ticket_owner_id("read"), "read", "names", "crates/alpha", [self.sources[0]], [rule])
        ledger.ticket_assign("1", "main")
        identity = self.hold_finding(rule, 1, ticket="1")
        ledger.waive_held(identity, style_ledger.WaiveByUnit("1"))
        self.record(rule, self.sources[0], self.initial_tip, "waived", ticket="1")
        proposal = self.root / "issue.md"

        def exercise(copy: style_ledger.Ledger) -> object:
            self.assertEqual(copy.replace_held(identity, "correct").after, "correct")
            self.assertEqual(copy.latest_held_judgments(), {(rule, self.sources[0]): self.initial_tip})
            with self.assertRaisesRegex(style_ledger.LedgerError, "cannot replace"):
                _ = copy.replace_held(identity, "different")
            copy.file_held(identity, proposal)
            copy.file_held(identity, proposal)
            finding, = copy.named_held((identity,))
            self.assertEqual((finding.state, finding.after), (style_ledger.Filed(proposal), "correct"))
            return finding

        self.compare_ticket_writers(ledger, ("replace-held", "file-held"), exercise,
                                    proves=("replace-held", "decide-finding-replace"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_hold_origin(self) -> None:
        rule = self.rule("hold")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        path = self.sources[0]
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        ledger.ticket_assign("1", "main")
        _ = ledger.ticket_base("1")
        replies: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            def hold() -> style_ledger.HeldFinding:
                return copy.hold(rule, path, 1, "site", "rename", "old", "new", self.blob(rule), "1")

            self._check_writer_rollback(copy, "INSERT ON held_findings", hold)
            finding = hold()
            self.assertEqual(finding, hold())
            self.assertEqual(copy.judged_commit(finding), style_ledger.JudgedCommit(self.initial_tip))
            self.assertEqual(copy.finding_anchor(finding), style_ledger.FindingAnchor(self.initial_tip, path, 1))
            missing = replace(finding, follow=style_ledger.FollowedDeclaration(path, 1, "0" * 40))
            self.assertEqual(copy.finding_anchor(missing), style_ledger.NeedsJudgment("last follow commit is missing"))
            for context in (nullcontext(), copy.finding_reads()):
                with context:
                    self.assertEqual(copy.held_findings(style_ledger.AllHeldFindings()), (finding,))
                    self.assertEqual(copy.held_findings(style_ledger.UnfiledFindingsFromOpenTickets()), (finding,))
                    self.assertEqual(copy.held_findings(style_ledger.HeldFindingsInState("unfiled")), (finding,))
                    self.assertEqual(copy.held_findings(style_ledger.HeldFindingsInState("waived")), ())
            ticket = copy.ticket_get("1").copy()
            ticket["cells"] = [[rule, path]]
            self.assertEqual(copy.structure_phase_findings(ticket), (finding,))
            ticket["files"] = []
            self.assertEqual(copy.structure_phase_findings(ticket), ())
            ticket["cells"] = []
            ticket["files"] = [path]
            self.assertEqual(copy.structure_phase_findings(ticket), ())
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("UPDATE held_findings SET state='waived',anchor_commit='' WHERE finding_id=?", (finding.finding_id,))
            ticket["rules"] = []
            ticket["files"] = []
            ticket["cells"] = [[rule, "crates/alpha"]]
            waived, = copy.structure_phase_findings(ticket)
            self.assertEqual(waived.finding_id, finding.finding_id)
            self.assertIsInstance(waived.state, style_ledger.Waived)
            self.assertEqual(copy.finding_anchor(waived), style_ledger.NeedsJudgment("no source anchor matches the stored coordinate"))
            ticket["cells"] = [["other", "crates/alpha"]]
            self.assertEqual(copy.structure_phase_findings(ticket), ())
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("UPDATE held_findings SET state='unfiled',anchor_commit=? WHERE finding_id=?",
                               (self.initial_tip, finding.finding_id))
            replies.append(self._held_output(copy))
            self.assertEqual(replies[-1][0], 0)
            return replies[-1]

        self.compare_ticket_writers(ledger, ("hold",) * 3, exercise,
                                    proves=("hold", "decide-finding-origin", "decide-finding-list/structure"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_hold(self) -> None:
        rule = self.rule("hold")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        path, need = self.sources[:2]
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        ledger.ticket_assign("1", "main")
        _ = ledger.ticket_base("1")

        def exercise(copy: style_ledger.Ledger) -> object:
            first = copy.hold(rule, path, 1, "site", "rename", "old", "new", self.blob(rule), "outside")
            for _ in range(2):
                held = copy.hold(rule, path, 1, "site", "rename", "old", "new", self.blob(rule), "1")
                self.assertEqual((held.finding_id, held.ticket), (first.finding_id, "1"))
                copy.finding_need(held.finding_id, need)
                self.assertEqual(copy.finding_needs(held.finding_id, acquired_only=True), (need,))

            built = replace(first, state=style_ledger.Built(Path("decision.md")))
            read = replace(built, reading=style_ledger.ReadByPerson("nate"))
            missing = approved_renames.RenameNotApplied(path)
            hint = f"built, but not in the code at {self.initial_tip[:7]}: run style_proposals.py reopen --all (issue decision.md)\n"
            failure = style_ledger.GitReadFailed(("git", "show"), 1, "missing")
            for row, proof, calls, code, error in (
                (first, missing, 0, 0, ""),
                (read, missing, 0, 0, ""),
                (built, missing, 1, 0, hint),
                (built, approved_renames.AppliedInCode(), 1, 0, ""),
                (built, style_ledger.LedgerError("no tip"), 1, 0, ""),
                (built, failure, 1, 2, f"style_ledger: {failure}\n"),
            ):
                with (mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)),
                      mock.patch.object(copy, "hold", return_value=row),
                      mock.patch.object(copy, "applied_check", side_effect=[proof]) as checked):
                    result = self.cli("held", "add", "--rule", rule, "--path", path, "--line", "1",
                                      "--text", "site", "--kind", "rename", "--before", "old", "--after", "new",
                                      "--rule-blob", first.rule_blob, "--ticket", "outside", success=False)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (code, first.finding_id + "\n", error))
                self.assertEqual(checked.call_count, calls)
            return first, built

        self.compare_ticket_writers(ledger, ("hold", "hold", "finding-need", "hold"), exercise,
                                    proves=("hold", "finding-need"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_hold_collision(self) -> None:
        ledger, rule, _ = self.removed_ticket()
        blob = self.blob(rule)

        def exercise(copy: style_ledger.Ledger) -> object:
            def hold(after: str) -> style_ledger.HeldFinding:
                return copy.hold(rule, self.sources[0], 1, "site", "rename", "old", after, blob, "1")

            self._check_writer_rollback(copy, "INSERT ON held_findings", lambda: hold("one"))
            first, second = hold("one"), hold("two")
            self.assertNotEqual(first.finding_id, second.finding_id)
            self.assertEqual(hold("two"), second)
            with mock.patch.object(style_ledger, "_finding_id", side_effect=[first.finding_id, second.finding_id]):
                with self.assertRaisesRegex(style_ledger.LedgerError, "other changes hold both finding ids"):
                    _ = hold("three")
            with self.assertRaisesRegex(style_ledger.LedgerError, "positive line"):
                _ = copy.hold(rule, self.sources[0], 0, "site", "rename", "old", "new", blob, "1")
            for after in ("old\nmore", "more\r\nold\u2028end", "old\x1cmore"):
                with self.assertRaisesRegex(style_ledger.LedgerError, "whole before span"):
                    _ = hold(after)
            return first, second

        self.compare_ticket_writers(ledger, ("hold",) * 4, exercise,
                                    proves=("hold", "decide-finding-site"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_finding_cli(self) -> None:
        seed, rule, _ = self.removed_ticket()
        path = self.sources[0]
        common = ("--rule", rule, "--path", path, "--rule-blob", self.blob(rule), "--ticket", "1")
        add = ("held", "add", *common, "--text", "site", "--kind", "rename", "--before", "old", "--after", "new")
        record = ("record", *common, "--commit", self.initial_tip, "--worker", "judge", "--input-scope", "rule")
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            replies.append([])

            def command(*args: str, refusal: str = "") -> str:
                before = self.ledger_contents(copy) if refusal else ()
                with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                    result = self.cli(*args, success=not refusal)
                self.assertEqual(result.returncode, 2 if refusal else 0)
                if refusal:
                    self.assertIn(refusal, result.stderr)
                    self.assertEqual(self.ledger_contents(copy), before)
                replies[-1].append((result.returncode, result.stdout, result.stderr))
                return result.stdout.strip()

            _ = command(*add, "--line", "0", refusal="positive line")
            identity = command(*add, "--line", "1")
            self.assertEqual(command(*add, "--line", "1"), identity)
            _ = command(*record, "--verdict", "removed", refusal="still in the tree")
            file = ("held", "file", "--id", identity, "--proposal")
            waive = ("held", "waive", "--id", identity, "--ticket")
            for _ in range(2):
                _ = command(*record, "--verdict", "held")
                _ = command(*file, "first.md")
            _ = command(*file, "second.md", refusal="cannot file finding in state filed")
            _ = command(*waive, "other", refusal="did not judge")
            for _ in range(2):
                _ = command(*waive, "1")
            _ = command("held", "list", "--json")
            document = self.rule_dir / "read.md"
            original = document.read_text()
            try:
                _ = document.write_text(original + "Additional rule requirement\n")
                for verdict in ("waived", "removed"):
                    _ = command(*record, "--verdict", verdict, refusal="rule body changed")
            finally:
                _ = document.write_text(original)
            return replies[-1]

        self.compare_ticket_writers(seed, ("hold", "hold", "generation", "record", "file-held",
                                           "generation", "record", "waive-held"), exercise,
                                    proves=("hold", "file-held"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_retry(self) -> None:
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        rule = self.rule("read")
        path = self.sources[0]
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        ledger.ticket_assign("1", "main")
        self.record(rule, path, self.initial_tip, "fixed", ticket="1")

        def exercise(copy: style_ledger.Ledger) -> object:
            read = copy.checkpoint_restamps
            bases: list[str] = []
            with closing(style_ledger.Ledger(self.repo, copy.database)) as peer:
                def change_base(ticket: style_ledger.TicketRecord, checkpoint: str) -> style_ledger.CheckpointRestamps | style_ledger.NoRestamps:
                    evidence = read(ticket, checkpoint)
                    bases.append(ticket["base"])
                    if len(bases) == 1:
                        self.assertEqual(peer.ticket_base("1"), self.initial_tip)
                    return evidence

                with mock.patch.object(copy, "checkpoint_restamps", side_effect=change_base):
                    copy.ticket_checkpoint("1", self.initial_tip)
                self.assertEqual(bases, ["", self.initial_tip])
                peer.ticket_checkpoint("1", self.initial_tip)
                self.assertEqual(peer.ticket_get("1"), copy.ticket_get("1"))
            return copy.ticket_get("1")

        self.compare_ticket_writers(ledger, ("base", "reservation", "checkpoint"), exercise,
                                    proves=("base", "reservation", "checkpoint"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_interrupted_restore(self) -> None:
        ledger, _, _, _, _ = self.withdrawn_checkpointed_ticket()
        # Exit after the writer restores the rows and before the caller commits.
        program = """
import os, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from scripts.style import refill_cells, refill_facts, refill_findings, refill_inputs
from scripts.style import style_config, style_ledger, style_reader
with (patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource(sys.argv[4])),
      patch.object(style_reader, "reader_binary", return_value=Path(os.environ["STYLE_READER_BINARY"])),
      style_ledger.Ledger(Path(sys.argv[2]), Path(sys.argv[3])) as ledger):
    def stop(unit):
        assert ledger.ticket_get("1")["state"] == "checkpointed"
        os._exit(73)
    with patch.object(ledger, "_check_ticket_pipelines", side_effect=stop):
        ledger.ticket_restore_checkpoint("1")
"""

        def exercise(copy: style_ledger.Ledger) -> object:
            before = self.ledger_contents(copy)
            child = subprocess.run([sys.executable, "-I", "-B", "-c", program, str(Path(__file__).resolve().parents[2]),
                                    str(self.repo), str(copy.database), style_config.ticket_source().value],
                                   capture_output=True, text=True, timeout=30)
            self.assertEqual(child.returncode, 73, child.stderr)
            self.assertEqual(self.ledger_contents(copy), before)
            copy.ticket_restore_checkpoint("1")
            self.assertEqual(copy.ticket_get("1")["state"], "checkpointed")
            return copy.ticket_get("1")

        self.compare_ticket_writers(ledger, ("restore-checkpoint",), exercise,
                                    proves=("restore-checkpoint", "decide-restore"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_merge_branch_moves(self) -> None:
        ledger, _, _, _, checkpoint = self.checkpointed_decision_ticket()
        _ = self.git("branch", "style/main", self.initial_tip)
        ledger.set_tip(checkpoint, "style/main")
        self.write("README.md", "After the checkpoint")
        later = self.commit("Advance beyond the checkpoint")

        def exercise(copy: style_ledger.Ledger) -> object:
            _ = self.git("branch", "-f", "style/main", self.initial_tip)
            with self.assertRaisesRegex(style_ledger.LedgerError, "is not on refs/heads/style/main"):
                _ = copy.ticket_merge("1")
            _ = self.git("branch", "-f", "style/main", later)
            self.assertEqual(copy.ticket_merge("1"), ())
            self.assertEqual(copy.ticket_merge("1"), ())
            return copy.ticket_get("1")

        self.compare_ticket_writers(ledger, ("merge",), exercise,
                                    proves=("merge",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_merge_repeat(self) -> None:
        ledger, _, _, _, _ = self.checkpointed_decision_ticket()
        replies: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            self._check_writer_rollback(copy, "UPDATE ON tickets", lambda: copy.ticket_merge("1"))
            for _ in range(2):
                self.assertEqual(copy.ticket_merge("1"), ())
                replies.append(self._held_output(copy))
                self.assertEqual(replies[-1][0], 0)

            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("INSERT INTO sync_waits VALUES ('unit','now','token')")
            events: list[str] = []
            release = style_ledger.HeldReservationRelease

            def cleanup(ticket: str) -> tuple[style_ledger.HeldReservationRelease, ...]:
                events.append(f"release {ticket}")
                return (release("done", False), release("pending", True, True),
                        release("busy", True), release("locked", True))

            def wake(repo: Path, ticket: str) -> None:
                events.append(f"wake {ticket}")
                self.assertEqual(repo, copy.repo)

            with (mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)),
                  mock.patch.object(copy, "release_merged_reservations", side_effect=cleanup),
                  mock.patch.object(style_ledger, "_wake_sync_waiters", side_effect=wake)):
                for _ in range(2):
                    result = self.cli("ticket", "merge", "--id", "1", success=False)
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (
                        2, "done\n", "style_ledger: pending\nstyle_ledger: busy; rerun ticket merge\nlocked; rerun ticket merge\n"))
                    self.assertEqual(copy.ticket_get("1")["state"], "merged")
                self.assertEqual(events, ["release 1", "wake 1"] * 2)
                for outcome, code, errors in (
                    (release("held", True), 2, "style_ledger: held; rerun ticket merge\n"),
                    (style_ledger.MergedWithPendingHolderRelease((), "pending"), 2,
                     "style_ledger: pending\nstyle_ledger: busy; rerun ticket merge\nlocked; rerun ticket merge\n"),
                ):
                    events.clear()
                    with mock.patch.object(copy, "ticket_merge", return_value=outcome):
                        result = self.cli("ticket", "merge", "--id", "1", success=False)
                    self.assertEqual((result.returncode, result.stderr), (code, errors))
                    self.assertEqual(events, [] if isinstance(outcome, style_ledger.HeldReservationRelease)
                                     else ["release 1", "wake 1"])
            return replies[-2:]

        self.compare_ticket_writers(ledger, ("merge", "merge"), exercise,
                                    proves=("merge",))
        self.assertEqual(replies[:2], replies[2:])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_merge(self) -> None:
        ledger, _, _, ids, _ = self.checkpointed_decision_ticket()

        def exercise(copy: style_ledger.Ledger) -> object:
            self.assertEqual(copy.ticket_merge("1"), ())
            self.assertEqual(copy.ticket_merge("1"), ())
            self.assertTrue(all(isinstance(item.state, style_ledger.Built) for item in copy.named_held(ids)))
            return copy.named_held(ids)

        self.compare_ticket_writers(ledger, ("merge",), exercise,
                                    proves=("merge", "decide-finding-build"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_blocked_merge(self) -> None:
        original = "fn label() {\n    map(|g| g + 1)\n}\n// \ufffd\n"
        ledger, issue, base = self.binding_ticket(original, ((2, "g", "checkout_info"),))
        types = self.rule("carry-types", "tier: C\nfamily: types\ninput_scope: file\n")
        path = self.sources[0]
        ledger.ticket_add("2001", ticket_owner_id("types"), "read", "types", "crates/alpha", [path], [types])
        with legacy_overlapping_tickets():
            ledger.ticket_assign("2001", "main")
        _ = ledger.ticket_base("2001")
        site = original.splitlines()[1]
        _ = ledger.hold(types, path, 2, site, "type", "u32", "Count", self.blob(types), "2001")
        ledger.record(types, path, base, self.blob(types), "held", ticket="2001", worker="judge")
        ledger.ticket_drop("2001")
        edited = original.replace("g", "checkout_info")
        self.write(path, edited)
        renamed = self.commit("Rename the closure parameter")
        reflow = edited.replace("    map", "\n    map")
        _ = (self.repo / path).write_bytes(reflow.replace("\n", "\r\n", 3).encode().replace(b"\xef\xbf\xbd", b"\xff"))
        shifted = self.commit("Move the binding and keep the decoded comment")
        self.write(path, edited.replace("// \ufffd", "// changed"))
        comment = self.commit("Change an unrelated comment")
        self.write(path, edited.replace("+ 1", "+ 2"))
        token = self.commit("Change an unrelated token")
        self.write(self.sources[0], original.replace("label()", "label(checkout_info: usize)"))
        checkpoint = self.commit("Add the conflicting parameter")
        ledger.set_tip(checkpoint, "main")
        ledger.ticket_checkpoint("1", checkpoint)

        def exercise(copy: style_ledger.Ledger) -> object:
            for commit, count in ((renamed, 1), (shifted, 1), (comment, 0), (token, 0), (checkpoint, 0)):
                carry = copy.binding_carry_forward(copy.ticket_get("1"), commit)
                self.assertEqual(len(carry.verdicts), count)
                line = 3 if commit == shifted else 2
                expected = [(line, site.replace("g", "checkout_info"))] if count else []
                self.assertEqual([(move.line, move.text) for move in carry.findings], expected)
            failures = copy.ticket_merge("1")
            assert isinstance(failures, tuple)
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0].cause, style_ledger.OuterBindingBlocked)
            finding, = copy.proposal_findings(issue)
            self.assertIsInstance(finding.build_ticket, style_ledger.NoBuildTicket)
            return failures, finding

        self.compare_ticket_writers(ledger, ("merge",), exercise,
                                    proves=("merge", "decide-checkpoint/bindings"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_withdrawal(self) -> None:
        ledger, rule, finding = self.site_fixture()
        ledger.ticket_add("19001", ticket_owner_id("build"), "proposal", "names", "crates/alpha",
                          [finding.path], [rule], proposal=str(self.root / "decision.md"), finding_ids=(finding.finding_id,))
        ledger.ticket_assign("19001", "main")
        ledger.ticket_add("20001", ticket_owner_id("queued"), "read", "names", "crates/beta", [self.sources[2]], [rule])
        original_rule = next(item for item in rules.load_rules(self.repo) if item.rule_id == rule)
        rule_file = self.rule_dir / "site-rule.md"
        _ = rule_file.write_text(rule_file.read_text() + "New requirement.\n")
        definitions = {item.rule_id: item for item in rules.load_rules(self.repo)}

        def exercise(copy: style_ledger.Ledger) -> object:
            self.assertEqual(copy.judged_again_without(finding, original_rule), style_ledger.NotJudgedAgain())
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute('INSERT INTO judgments(rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,'
                               + 'verdict_detail,ticket,worker,recorded_at,generation) '
                               + 'SELECT rule,rule_blob,input_scope,input_fingerprint,path,"commit",'
                               + "'clean','','other',worker,'9',generation FROM judgments WHERE ticket='4001'")
                later = cast(int, db.execute("SELECT max(id) FROM judgments").fetchone()[0])
            self.assertEqual(copy.judged_again_without(finding, original_rule), style_ledger.NotJudgedAgain())
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("UPDATE judgments SET input_fingerprint='old' WHERE ticket='4001'")
            self.assertEqual(copy.judged_again_without(finding, original_rule),
                             style_ledger.SupersedingJudgment(later, "clean", finding.rule_blob))
            with copy.selection_write():
                connection = cast(sqlite3.Connection, getattr(copy, "_connection"))
                _ = connection.execute("SAVEPOINT later_judgment")
                try:
                    _ = connection.execute("UPDATE held_findings SET state='unfiled',proposal='',build_ticket='' WHERE finding_id=?",
                                           (finding.finding_id,))
                    preview = copy.superseded_findings({rule: original_rule})
                    item, = preview.withdrawn
                    self.assertEqual(item.verdict, style_ledger.SupersedingJudgment(later, "clean", finding.rule_blob))
                    self.assertEqual(copy.superseded_findings({}), style_ledger.Withdrawal((), ()))
                    _ = connection.execute("DELETE FROM judgments WHERE id=?", (later,))
                    self.assertEqual(copy.superseded_findings({rule: original_rule}), style_ledger.Withdrawal((), ()))
                finally:
                    _ = connection.execute("ROLLBACK TO later_judgment")
                    _ = connection.execute("RELEASE later_judgment")
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("UPDATE judgments SET input_fingerprint=(SELECT input_fingerprint FROM judgments WHERE id=?) "
                               + "WHERE ticket='4001'", (later,))
                _ = db.execute("DELETE FROM judgments WHERE id=?", (later,))
            before = self.ledger_contents(copy)
            preview = copy.superseded_findings({rule: definitions[rule]})
            self.assertEqual(tuple(item.finding.finding_id for item in preview.withdrawn), (finding.finding_id,))
            with self.assertRaisesRegex(style_ledger.ChangedBeforeLock, "disagrees"):
                _ = copy.withdraw_superseded(definitions, expected=style_ledger.Withdrawal((), ()))
            self.assertEqual(self.ledger_contents(copy), before)
            self._check_writer_rollback(copy, "UPDATE ON held_findings", lambda: copy.withdraw_superseded(definitions))
            plan = copy.withdraw_superseded(definitions)
            self.assertEqual([item.finding.finding_id for item in plan.withdrawn], [finding.finding_id])
            self.assertEqual(copy.withdraw_superseded(definitions).withdrawn, ())
            for identity in ("19001", "20001"):
                self.assertEqual(copy.ticket_get(identity)["state"], "dropped")
            return preview, plan

        actions = ("berth-drops-table", "berth-queue-drop", "withdraw-superseded")
        cleanup = ("berth-drops-table", "berth-queue-drop", "berth-finish-drop")
        self.compare_ticket_writers(ledger, actions * 2 + cleanup, exercise,
                                    proves=("withdraw-superseded", "decide-withdrawal/select"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_share(self) -> None:
        first, second = self.fixed_style_units()
        rule = self.rule("read")
        ledger = self.ledger()
        for identity, row in (("1", first), ("2", second)):
            ledger.ticket_add(identity, str(row.id), "read", "names", ".", list(self.sources[:2]), [rule])
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET kind='proposal',state='checkpointed',base=?,branch='main',checkpoint=?",
                                   (self.initial_tip, self.initial_tip))

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.bulk_share_checkpoint(())
            with self.assertRaisesRegex(style_ledger.LedgerError, "unknown ticket missing"):
                copy.bulk_share_checkpoint(("2", "missing", "2"))
            branch = "UPDATE tickets SET branch=? WHERE id='2'"
            with self._proof_change(copy, branch, "other"):
                with self.assertRaisesRegex(style_ledger.LedgerError, "workspace proof requires"):
                    copy.bulk_share_checkpoint(("2", "1"))
            with self._proof_change(copy, branch, "main"):
                copy.bulk_share_checkpoint(("2", "1"))
            copy.bulk_share_checkpoint(("1", "2"))
            return copy.ticket_get("1"), copy.ticket_get("2")

        self.compare_ticket_writers(ledger, ("share-checkpoint", "share-checkpoint"), exercise,
                                    proves=("share-checkpoint", "decide-proof-share"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_selection_publication(self) -> None:
        ledger = self.ledger()

        def exercise(copy: style_ledger.Ledger) -> object:
            completed: int | None = None
            with self.assertRaisesRegex(style_ledger.LedgerError, "failed effect"), copy.selection_write():
                with copy.selection_effect():
                    self.assertEqual(copy.next_ticket_id(), "1")
                completed = copy.selection_revision()
                with copy.selection_effect():
                    self.assertEqual(copy.next_ticket_id(), "2")
                    self.assertNotEqual(copy.selection_revision(), completed)
                    with closing(sqlite3.connect(copy.database)) as peer:
                        self.assertEqual(peer.execute("SELECT value FROM ticket_counter").fetchone(), (0,))
                    raise style_ledger.LedgerError("failed effect")
            self.assertEqual(copy.selection_revision(), completed)
            with copy.selection_write(), copy.selection_effect():
                reserved = copy.next_ticket_id()
                self.assertEqual(reserved, "2")
            return reserved

        self.compare_ticket_writers(ledger, ("reserve-id",) * 3, exercise,
                                    proves=("reserve-id",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_publication_snapshot(self) -> None:
        seed, rule, base = self.removed_ticket()
        for path in self.sources[:2]:
            self.record(rule, path, base, "clean", ticket="1")
        self.write(self.sources[0], "pub fn changed() {}\n")
        candidate = self.commit("Change one source")
        publication = style_ledger.PendingPublication("1", "refs/heads/main", base, candidate,
                                                       (self.sources[0],), str(self.root), "7")
        replies: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            ticket = copy.ticket_get("1")
            plan = copy.open_ticket_reservation(ticket)
            stale: style_ledger.TicketRecord = {**ticket, "files": []}
            with self.assertRaisesRegex(style_ledger.LedgerError, "ticket changed during verification"):
                copy.prepare_publication("1", publication, stale, plan)
            self._check_writer_rollback(copy, "INSERT ON ticket_publications",
                                        lambda: copy.prepare_publication("1", publication, ticket, plan))
            copy.prepare_publication("1", publication, ticket, plan)
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for _ in range(2):
                    result = self.cli("ticket", "drop", "--id", "1", success=False)
                    replies.append((result.returncode, result.stdout, result.stderr))
            copy.finish_publication(publication)
            copy.finish_publication(publication)
            return replies[-2:]

        self.compare_ticket_writers(seed, ("prepare-publication",) * 2 + ("finish-publication",) * 2, exercise,
                                    proves=("prepare-publication", "finish-publication", "decide-publication"))
        self.assertEqual(replies[:2], replies[2:])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_publication_restart(self) -> None:
        seed, rule, base = self.removed_ticket()
        for path in self.sources[:2]:
            self.record(rule, path, base, "clean", ticket="1")
        self.write(self.sources[0], "pub fn changed() {}\n")
        candidate = self.commit("Change one source")
        branch = "refs/heads/main"
        publication = style_ledger.PendingPublication("1", branch, base, candidate, (self.sources[0],), str(self.root), "7")
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            ticket = copy.ticket_get("1")
            plan = copy.open_ticket_reservation(ticket)
            for requested, checked in ((replace(publication, branch="other"), plan), (publication, replace(plan, base=candidate))):
                with self.assertRaisesRegex(style_ledger.LedgerError, "ticket changed during verification"):
                    copy.prepare_publication("1", requested, ticket, checked)
            self._check_writer_rollback(copy, "INSERT ON ticket_publications",
                                        lambda: copy.prepare_publication("1", publication, ticket, plan))
            copy.prepare_publication("1", publication, ticket, plan)

            with closing(style_ledger.Ledger(self.repo, copy.database)) as resumed:
                self.assertEqual(resumed.pending_publication(branch), publication)
                with self.assertRaisesRegex(style_ledger.LedgerError, "publication is pending"):
                    resumed.prepare_publication("1", publication, ticket, plan)
                replies.append([])
                with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(resumed)):
                    for command, success in ((("drop",), False), (("checkpoint", "--commit", candidate,
                                               "--session-dir", str(self.root), "--phase", "7"), True)):
                        result = self.cli("ticket", *command, "--id", "1", success=success)
                        replies[-1].append((result.returncode, result.stdout, result.stderr))
                    self.assertIn("publication is pending", replies[-1][0][2])
                self._check_writer_rollback(resumed, "DELETE ON ticket_publications", lambda: resumed.finish_publication(publication))
                resumed.finish_publication(replace(publication, commit=base))
                self.assertEqual(resumed.pending_publication(branch), publication)
                resumed.finish_publication(publication)
                resumed.finish_publication(publication)
                self.assertIsInstance(resumed.pending_publication(branch), style_ledger.NoPendingPublication)
            return replies[-1]

        self.compare_ticket_writers(seed, ("prepare-publication",) * 2 + ("checkpoint",) + ("finish-publication",) * 4, exercise,
                                    proves=("prepare-publication", "finish-publication", "checkpoint"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_checkpoint_cli(self) -> None:
        seed, rule, base = self.removed_ticket()
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            replies.append([])
            def checkpoint(success: bool) -> None:
                result = self.cli("ticket", "checkpoint", "--id", "1", "--commit", base, success=success)
                replies[-1].append((result.returncode, result.stdout, result.stderr))

            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                checkpoint(False)
                self.assertIn("unjudged cells", replies[-1][0][2])
                for path in self.sources[:2]:
                    copy.record(rule, path, base, self.blob(rule), "clean", ticket="1", worker="judge",
                                input_scope=style_ledger.DeclaredInputScope.RULE)
                self._check_writer_rollback(copy, "UPDATE ON tickets", lambda: copy.ticket_checkpoint("1", base))
                checkpoint(True)
                checkpoint(True)
                self.assertEqual(replies[-1][1], replies[-1][2])
            return replies[-1]

        self.compare_ticket_writers(seed, ("generation", "record") * 2 + ("checkpoint",) * 2, exercise,
                                    proves=("checkpoint", "record"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_checkpoint(self) -> None:
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        rule = self.rule("read")
        path = self.sources[0]
        owner = ticket_owner_id("names")
        ledger.ticket_add("1", owner, "read", "names", "crates/alpha", [path], [rule])
        ledger.ticket_assign("1", "main")
        self.assertEqual(ledger.ticket_base("1"), self.initial_tip)
        self.record(rule, path, self.initial_tip, "fixed", ticket="1")
        self.write(path, "pub fn renamed() -> u32 { 1 }\n")
        checkpoint = self.commit("Rename the function")
        branch = "refs/heads/main"
        publication = style_ledger.PendingPublication("1", branch, self.initial_tip, checkpoint, (path,), str(self.root), "7")

        def exercise(copy: style_ledger.Ledger) -> object:
            ticket, = copy.ticket_open(owner)
            copy.prepare_publication("1", publication, ticket, copy.open_ticket_reservation(ticket))
            self.assertEqual(copy.pending_publication(branch), publication)
            with self.assertRaisesRegex(style_ledger.LedgerError, "publication is pending"):
                copy.prepare_publication("1", publication, ticket, copy.open_ticket_reservation(ticket))
            self.assertEqual(copy.pending_publication(branch), publication)
            copy.ticket_checkpoint("1", checkpoint, str(self.root), "7")
            copy.ticket_checkpoint("1", checkpoint)
            with self.assertRaisesRegex(style_ledger.LedgerError, "checkpointed holding the reservation"):
                copy.ticket_checkpoint("1", checkpoint, str(self.root), "8")
            copy.finish_publication(publication)
            copy.finish_publication(publication)
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                self.assertEqual(style_plan.publish_checkpoint(self.repo, "1", self.root, "7", "Repeat"), checkpoint)
            self.assertEqual({row.commit for row in copy.latest_ticket_judgments("1")}, {checkpoint})
            return copy.latest_ticket_judgments("1")

        actions = ("prepare-publication", "checkpoint", "finish-publication", "finish-publication")
        self.compare_ticket_writers(ledger, actions, exercise,
                                    proves=("prepare-publication", "finish-publication", "checkpoint"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_restore_refusals(self) -> None:
        cli = self.cli

        def compare(*arguments: str, success: bool = True) -> subprocess.CompletedProcess[str]:
            first = cli(*arguments, success=success)
            with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
                  mock.patch.object(style_config, "reader_protocol", return_value=1)):
                second = cli(*arguments, success=success)
            self.assertEqual((first.returncode, first.stdout, first.stderr),
                             (second.returncode, second.stdout, second.stderr))
            return first

        with mock.patch.object(self, "cli", side_effect=compare):
            self.test_restore_checkpoint_refuses_unproved_ticket_or_finding_without_writes()

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_changed_approval(self) -> None:
        seed = self.ledger()
        identity = self.renamed_parent(seed)
        tip = self.commit_tip(seed, {PARENT_FILE: PARENT.replace("Parent", "Renamed")})

        def exercise(copy: style_ledger.Ledger) -> object:
            reading = copy.declaration_reading([identity], lambda _: True)
            self.assertIsInstance(reading.outcomes[0], style_ledger.DeclarationRenamed)
            outcome, = copy.follow_declarations([identity], tip, lambda _: False, reading=reading).outcomes
            self.assertIsInstance(outcome, style_ledger.RenameAwaitingApproval)
            self.assertFalse(self.built_time(copy, identity))
            _ = self.follow_approved(copy, [identity])
            return outcome

        self.compare_ticket_writers(seed, ("follow",), exercise,
                                    proves=("follow",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_restore_summary(self) -> None:
        ledger, _, _, _, checkpoint = self.withdrawn_checkpointed_ticket()
        replies: list[style_ledger.StyleLedgerSummary] = []
        outputs: list[str] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            replies.append(copy.summary_of(()))
            self._check_writer_rollback(copy, "UPDATE ON tickets", lambda: copy.ticket_restore_checkpoint("1"))
            copy.ticket_restore_checkpoint("1")
            with self.assertRaisesRegex(style_ledger.LedgerError, "1: restore requires a dropped ticket"):
                copy.ticket_restore_checkpoint("1")
            copy.handoff_add(checkpoint)
            copy.handoff_add(checkpoint)
            replies.append(copy.summary_of(()))
            output = io.StringIO()
            with redirect_stdout(output):
                copy.status()
                copy.status(as_json=True)
            outputs.append(output.getvalue())
            locked = io.StringIO()
            with copy.selection_write(), copy.selection_effect(), redirect_stdout(locked):
                copy.status()
                copy.status(as_json=True)
            self.assertEqual(locked.getvalue(), output.getvalue())
            return outputs[-1], replies[-2:]

        self.compare_ticket_writers(ledger, ("restore-checkpoint",) * 2 + ("handoff",) * 2, exercise,
                                    proves=("restore-checkpoint", "handoff/add"))
        self.assertEqual(replies[:2], replies[2:])
        self.assertEqual(outputs[0], outputs[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_restore(self) -> None:
        ledger, _, issue, ids, _ = self.withdrawn_checkpointed_ticket()

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.ticket_restore_checkpoint("1")
            restored = copy.named_held(ids)
            for finding in restored:
                self.assertEqual(finding.state, style_ledger.Filed(issue))
                self.assertEqual(finding.build_ticket, style_ledger.BuildTicket("1"))
            return restored

        self.compare_ticket_writers(ledger, ("restore-checkpoint",), exercise,
                                    proves=("restore-checkpoint",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_assignment_cli(self) -> None:
        seed = self.ledger()
        seed.set_tip(self.initial_tip)
        seed.ticket_add("1", ticket_owner_id("read"), "read", "names", "crates/alpha",
                        list(self.sources[:2]), [self.rule("assign")])
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            self._check_writer_rollback(copy, "UPDATE OF state ON tickets", lambda: copy.ticket_assign("1", "main"))
            replies.append([])
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                for branch in ("main", "main", "other"):
                    result = self.cli("ticket", "assign", "--id", "1", "--branch", branch, success=branch == "main")
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
            self.assertEqual(replies[-1][0], replies[-1][1])
            self.assertIn("assigned to branch refs/heads/main", replies[-1][2][2])
            return replies[-1]

        self.compare_ticket_writers(seed, ("berth-worktrees-table", "berth-save-worktree", "assign") * 2, exercise,
                                    proves=("assign", "decide-pipeline-assign"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_assignment_and_drop(self) -> None:
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip)
        rule = self.rule("assign")
        owner = style_ledger.BatchOwner("intent")
        for ticket in ("1", "2"):
            ledger.ticket_add(ticket, ticket_owner_id("read"), "read", "names", "crates/alpha",
                              list(self.sources[:2]), [rule], batch_owner=owner)

        def exercise(copy: style_ledger.Ledger) -> object:
            with self.assertRaisesRegex(style_ledger.LedgerError, "cannot record start commit in state queued"):
                _ = copy.ticket_base("1")
            copy.ticket_drop_batch("999", owner)
            with self.assertRaisesRegex(style_ledger.TicketBatchMismatch, "ledger records batch intent"):
                copy.ticket_drop_batch("1", style_ledger.BatchOwner("other"))
            copy.ticket_assign("1", "main")
            copy.ticket_assign("1", "main")
            copy.ticket_assign("1", "refs/heads/main")
            with self.assertRaisesRegex(style_ledger.LedgerError, "assigned to branch refs/heads/main"):
                copy.ticket_assign("1", "other")
            self.assertEqual(copy.ticket_base("1"), self.initial_tip)
            copy.ticket_drop("1")
            copy.ticket_drop_batch("2", owner)
            return copy.ticket_get("1")

        actions = ("berth-worktrees-table", "berth-save-worktree", "assign", "base", "reservation", "drop")
        actions += ("berth-drops-table", "berth-queue-drop") * 2 + ("berth-finish-drop", "recover")
        self.compare_ticket_writers(ledger, actions, exercise,
                                    proves=("assign", "base", "drop"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_missing_outside_evidence(self) -> None:
        ledger = self.ledger()
        body = "fn check() {\n    let rgba = convert(2, 16);\n}\n"
        _ = self.commit_tip(ledger, {PARENT_FILE: "pub fn keep() {}\n\n" + body})
        _, (identity,) = self.judge_parent(ledger, ((4, "let rgba = convert(2, 16);"),), kind="restructure")
        tip = self.commit_tip(ledger, {PARENT_FILE: "pub fn keep() {}\n", MOVED_FILE: body, TWIN_FILE: body})
        finding, = ledger.named_held((identity,))
        with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              mock.patch.object(style_config, "reader_protocol", return_value=1),
              closing(style_ledger.Ledger(self.repo, ledger.database)) as copy,
              copy.git_operation("fixture"),
              mock.patch.object(style_ledger, "_rust_outside", return_value=style_ledger.NoOutsideEvidence()),
              self.assertRaisesRegex(style_ledger.LedgerError, "missing outside rename evidence")):
            _ = copy.finding_sites((finding,), tip)

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_reader_start_failure(self) -> None:
        seed, _ = self.successor_after_style_fast_forward(import_docs=False, merge_predecessor=False)
        with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              mock.patch.object(style_config, "reader_protocol", return_value=1),
              closing(style_ledger.Ledger(self.repo, seed.database)) as copy):
            before = self.ledger_contents(copy)
            read = cast(Callable[..., object], getattr(copy, "_ticket_read"))
            for command, check in (
                    ("ticket-work", lambda: copy.check_ticket_pipeline("1002")),
                    ("ticket-work", lambda: read("quiet_follow")),
                    ("checkpoint", lambda: read("files_naming"))):
                with (mock.patch.object(style_reader, "reader_binary", return_value=self.root / "absent-reader"),
                      copy.git_operation("fixture"), self.assertRaises(style_ledger.GitReadFailed) as failure):
                    _ = check()
                self.assertEqual(failure.exception.command[-1], command)
                self.assertEqual(failure.exception.status, -1)
                self.assertEqual(self.ledger_contents(copy), before)

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_missing_history(self) -> None:
        seed, _ = self.successor_after_style_fast_forward(import_docs=False, merge_predecessor=False)
        rule = seed.ticket_get("1001")["rules"][0]
        seed.ticket_add("1003", ticket_owner_id("read"), "read", "names", ".", [self.sources[0]], [rule])
        missing = "f" * 40

        def exercise(copy: style_ledger.Ledger) -> object:
            with closing(sqlite3.connect(copy.database)) as db:
                with db:
                    _ = db.execute("UPDATE tickets SET state='dropped',checkpoint=? WHERE id='1003'", (missing,))
                    _ = db.execute("INSERT INTO ticket_predecessors VALUES ('1002','1003')")
                before = self.ledger_contents(copy)
                with copy.git_operation("fixture"), self.assertRaises(style_ledger.GitReadFailed) as pipeline:
                    copy.check_ticket_pipeline("1002")
                self.assertEqual(self.ledger_contents(copy), before)
                with db:
                    _ = db.execute("UPDATE tickets SET state='checkpointed' WHERE id='1003'")
                before = self.ledger_contents(copy)
                with copy.git_operation("fixture"), self.assertRaises(style_ledger.GitReadFailed) as failure:
                    _ = copy.ticket_merge("1001")
                self.assertEqual(self.ledger_contents(copy), before)
            copy.tip_done(self.initial_tip)
            return str(failure.exception), str(pipeline.exception)

        self.compare_ticket_writers(seed, ("tip-done",), exercise,
                                    proves=("decide-pipeline-snapshots",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_pipeline_gate(self) -> None:
        seed, _ = self.successor_after_style_fast_forward(import_docs=False, merge_predecessor=False)
        replies: list[list[tuple[int, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("UPDATE ticket_reservations SET plan=(SELECT plan FROM ticket_reservations WHERE ticket='1001') WHERE ticket='1002'")
            before = self.ledger_contents(copy)
            replies.append([])
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                for _ in range(2):
                    output = io.StringIO()
                    with redirect_stdout(output), redirect_stderr(output):
                        code = style_plan.gate(self.repo, "1002")
                    replies[-1].append((code, output.getvalue()))
                    self.assertEqual(code, 1, output.getvalue())
                    self.assertIn("overlap:", output.getvalue())
            self.assertEqual(self.ledger_contents(copy), before)
            copy.tip_done(self.initial_tip)
            return replies[-1]

        self.compare_ticket_writers(seed, ("tip-done",), exercise,
                                    proves=("decide-pipeline-snapshots",))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_pipeline(self) -> None:
        seed, _ = self.successor_after_style_fast_forward(import_docs=False, merge_predecessor=False)
        replies: list[str] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            for shared in (False, True):
                with (_rule_request.session() if shared else nullcontext(),
                      mock.patch.object(_rule_request, "read", wraps=_rule_request.read) as request):
                    copy.check_ticket_pipeline("1002")
                    if shared and style_config.ticket_source() is style_config.ReaderSource.RUST:
                        self.assertEqual([call.args[0] for call in request.call_args_list].count("pipeline"), 1)
            with closing(sqlite3.connect(copy.database)) as db:
                plan = cast(str, db.execute("SELECT plan FROM ticket_reservations WHERE ticket='1001'").fetchone()[0])
                with db:
                    _ = db.execute("UPDATE ticket_reservations SET plan=? WHERE ticket='1002'", (plan,))
                before = self.ledger_contents(copy)
                with self.assertRaisesRegex(style_ledger.LedgerError, "overlap:") as error:
                    copy.check_ticket_pipeline("1002")
                replies.append(str(error.exception))
                self.assertEqual(self.ledger_contents(copy), before)
            copy.tip_done(self.initial_tip)
            return replies[-1]

        self.compare_ticket_writers(seed, ("tip-done",), exercise,
                                    proves=("decide-pipeline-snapshots",))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_split_paths(self) -> None:
        seed, _, held = self.site_fixture(keep_ticket_open=True)
        finding = replace(held, kind="restructure", after="Move one into a.rs. Move two into new.rs.")
        base = seed.synced_commit()
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            ticket = copy.ticket_get("4001")
            self._check_writer_rollback(copy, "INSERT ON processed_tips", lambda: copy.tip_done(base))
            copy.tip_done(base)
            replies.append([])
            with mock.patch.object(style_ledger, "open_ledger", return_value=nullcontext(copy)):
                for _ in range(2):
                    paths = copy.split_destinations(finding, base)
                    self.assertEqual(copy.split_destinations(finding, ""), paths)
                    self.assertIn(PARENT_FILE, copy.pipeline_footprint(ticket, frozenset()))
                    self.assertEqual(paths.new, ("crates/alpha/src/new.rs",))
                    self.assertEqual(paths.existing, (PARENT_FILE,))
                    self.assertIn(PARENT_FILE, copy.pipeline_footprint(ticket, frozenset({base})))
                    self.assertFalse(copy.ticket_changed_paths(ticket, base))
                    result = self.cli("ticket", "checkpoint", "--id", "4001", "--commit", base)
                    replies[-1].append((result.returncode, result.stdout, result.stderr))
            return replies[-1]

        self.compare_ticket_writers(seed, ("tip-done", "tip-done", "checkpoint"), exercise,
                                    proves=("checkpoint", "decide-history/changed"))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_paths(self) -> None:
        rule = self.rule("paths")
        seed = self.ledger()
        seed.set_tip(self.initial_tip)
        for identity in ("1", "2"):
            seed.ticket_add(identity, ticket_owner_id("names"), "read", "names", ".", [self.sources[0]], [rule])
        self.write(self.sources[1], "fn imported() {}\n")
        peer = self.commit("Change the peer file")
        path = self.sources[0]
        original = (self.repo / path).read_text()
        self.write(path, "fn own() {}\n")
        _ = self.commit("Change the ticket file")
        self.write(path, original)
        end = self.commit("Restore the ticket file")
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET checkpoint=? WHERE id='2'", (peer,))
            _ = db.execute("INSERT INTO ticket_predecessors VALUES ('1','2')")

        def exercise(copy: style_ledger.Ledger) -> object:
            ticket = copy.ticket_get("1")
            with self.assertRaisesRegex(style_ledger.LedgerError, "1: changed paths require a ticket base"):
                _ = copy.ticket_changed_paths(ticket, end)
            ticket["base"] = self.initial_tip
            for _ in range(2):
                self.assertEqual(copy.ticket_changed_paths(ticket, end), {path})
            self._check_writer_rollback(copy, "INSERT ON processed_tips", lambda: copy.tip_done(end))
            self.assertEqual(copy.ticket_changed_paths(ticket, end), {path})
            copy.tip_done(end)
            return copy.ticket_changed_paths(ticket, end)

        self.compare_ticket_writers(seed, ("tip-done", "tip-done"), exercise,
                                    proves=("decide-history/changed",))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_reservations(self) -> None:
        first, second = self.fixed_style_units()
        rule = self.rule("reserved")
        seed = self.ledger()
        seed.set_tip(self.initial_tip, "main")
        seed.ticket_add("1", str(first.id), "structure", "names", "crates/alpha", [], [rule])
        seed.ticket_add("2", str(second.id), "read", "names", ".", [self.sources[0]], [rule])
        seed.ticket_assign("1", "main")
        replies: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            held = copy.ticket_get("1")
            self.assertTrue(copy.open_ticket_reservation(held).blocks(self.sources[0]))
            with closing(sqlite3.connect(copy.database)) as db:
                for branch in ("main", "missing-reservation-branch", ""):
                    with db:
                        _ = db.execute("UPDATE tickets SET branch=? WHERE id='2'", (branch,))
                    queued = copy.ticket_get("2")
                    self.assertEqual(copy.open_ticket_reservation(queued).base, self.initial_tip)
                    self.assertEqual(copy.open_ticket_reservation(queued, base=self.initial_tip).paths, {self.sources[0]})
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                for reason in ("overlap:", "missing saved reservation"):
                    before = self.ledger_contents(copy)
                    result = self.cli("ticket", "assign", "--id", "2", "--branch", "main", success=False)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(reason, result.stderr)
                    replies.append((result.returncode, result.stdout, result.stderr))
                    self.assertEqual(self.ledger_contents(copy), before)
                    with closing(sqlite3.connect(copy.database)) as db, db:
                        _ = db.execute("DELETE FROM ticket_reservations WHERE ticket='1'")
            copy.tip_done(self.initial_tip)
            return replies[-2:]

        actions = ("berth-worktrees-table", "berth-save-worktree") * 2 + ("tip-done",)
        self.compare_ticket_writers(seed, actions, exercise,
                                    proves=("decide-reservation-plan/assign",))
        self.assertEqual(replies[:2], replies[2:])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_reservation_plans(self) -> None:
        first, second, _ = self.yield_proposal(self.kept_rename, self.freed_rename, self.yield_files)
        seed = self.ledger()
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET state='queued', branch='' WHERE id='7001'")
            _ = db.execute("DELETE FROM ticket_reservations WHERE ticket='7001'")
        replies: list[tuple[int, str, str]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with (mock.patch.object(style_ledger, "ledger_location", return_value=location),
                  closing(sqlite3.connect(copy.database)) as db):
                def assign(success: bool) -> None:
                    result = self.cli("ticket", "assign", "--id", "7001", "--branch", "main", success=success)
                    replies.append((result.returncode, result.stdout, result.stderr))

                for edit, reason in (
                    ("Rename src/b.rs to src/first.rs", "paths used in more than one file rename"),
                    ("Rename b.rs to bad.rs and rename", "cannot parse all file renames"),
                ):
                    with db:
                        _ = db.execute("UPDATE held_findings SET after=? WHERE finding_id=?", (edit, second))
                    before = self.ledger_contents(copy)
                    for _ in range(2):
                        assign(False)
                        self.assertIn(reason, replies[-1][2])
                        self.assertEqual(self.ledger_contents(copy), before)
                with db:
                    _ = db.execute("UPDATE held_findings SET after=? WHERE finding_id=?", (self.freed_rename[3], second))
                    _ = db.execute("UPDATE tickets SET finding_ids=?", (json.dumps([first, "missing"]),))
                assign(False)
                self.assertIn("findings cannot be read", replies[-1][2])
                with db:
                    _ = db.execute("UPDATE tickets SET finding_ids=?", (json.dumps([first, second]),))
                with db:
                    _ = db.execute("UPDATE tickets SET kind='read',files='[]' WHERE id='7001'")
                assign(False)
                self.assertIn("empty pipeline footprint", replies[-1][2])
                with db:
                    _ = db.execute("UPDATE tickets SET kind='proposal',files=? WHERE id='7001'",
                                   (json.dumps(sorted((self.kept_rename[0], self.freed_rename[0]))),))
                with copy.selection_write(), copy.selection_effect():
                    connection = cast(sqlite3.Connection, getattr(copy, "_connection"))
                    _ = connection.execute("SAVEPOINT proposal_inputs")
                    _ = connection.execute("INSERT INTO blocked_finding_needs VALUES (?,?)", (first, "pending.rs"))
                    ticket = copy.ticket_get("7001")
                    plan = copy.open_ticket_reservation(ticket)
                    self.assertIn("pending.rs", plan.editable_paths)
                    self.assertIn("pending.rs", copy.pipeline_footprint(ticket, frozenset()))
                    extra = copy.reservation_plan(ticket, plan.base, frozenset(), extra_paths=frozenset({"actual.rs"}))
                    assert isinstance(extra, style_ledger.TicketReservation)
                    self.assertIn("actual.rs", extra.paths)
                    self.assertNotIn("actual.rs", extra.editable_paths)
                    self.assertEqual(len(plan.moves), 2)
                    _ = connection.execute("UPDATE held_findings SET after='Rename b.rs to bad.rs and rename' WHERE finding_id=?",
                                           (second,))
                    with self.assertRaisesRegex(style_ledger.LedgerError, "cannot parse all file renames"):
                        _ = copy.check_assignment_paths(ticket)
                    _ = connection.execute("ROLLBACK TO proposal_inputs")
                    _ = connection.execute("RELEASE proposal_inputs")
                self._check_writer_rollback(copy, "INSERT ON ticket_reservations", lambda: copy.ticket_assign("7001", "main"))
                assign(True)
                assign(True)
                self.assertEqual(len(copy.open_ticket_reservation(copy.ticket_get("7001")).moves), 2)
            return replies[-8:]

        actions = ("berth-worktrees-table", "berth-save-worktree", "assign")
        self.compare_ticket_writers(seed, actions[:2] * 6 + actions * 2, exercise,
                                    proves=("assign", "decide-reservation-plan/plan", "decide-reservation-finish/plan",
                                            "decide-reservation-plan/assign", "decide-reservation-finish/assign"))
        self.assertEqual(replies[:8], replies[8:])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_reservation_retry(self) -> None:
        self._use_reader_protocol()
        seed = self.ledger()
        seed.set_tip(self.initial_tip)
        seed.ticket_add("1", ticket_owner_id("read"), "read", "names", ".", [self.sources[0]], [self.rule("retry")])
        with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              closing(style_ledger.Ledger(self.repo, seed.database)) as ledger,
              closing(sqlite3.connect(seed.database)) as peer):
            original = ledger.check_assignment_paths
            attempts = 0

            def change(ticket: style_ledger.TicketRecord, branch: str = "") -> style_ledger.TicketReservation:
                nonlocal attempts
                plan = original(ticket, branch)
                attempts += 1
                if attempts == 1:
                    with peer:
                        _ = peer.execute("UPDATE tickets SET files=? WHERE id='1'", (json.dumps([self.sources[1]]),))
                return plan

            with mock.patch.object(ledger, "check_assignment_paths", side_effect=change):
                ledger.ticket_assign("1", "main")
            self.assertEqual(attempts, 2)
            self.assertEqual(ledger.open_ticket_reservation(ledger.ticket_get("1")).paths, {self.sources[1]})

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_yield_cli(self) -> None:
        _, named, _ = self.yield_proposal(
            (self.sources[0], "type", "u8", "u16"), (self.sources[2], "type", "u8", "u16"),
            companions=((self.sources[1], "type", "u8", "u16"),),
        )
        seed = self.ledger()
        results: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            results.append([])
            self._check_writer_rollback(copy, "INSERT ON ticket_yields",
                                        lambda: copy.ticket_yield("7001", self.sources[2]))
            self._check_writer_rollback(copy, "INSERT ON ticket_finding_yields",
                                        lambda: copy.ticket_yield_findings("7001", (named,)))
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                for flag, value, code in (("--path", "missing.rs", 2), ("--finding", "missing", 2),
                                          ("--path", self.sources[2], 0), ("--path", self.sources[2], 0)):
                    before = self.ledger_contents(copy)
                    result = self.cli("ticket", "yield", "--id", "7001", flag, value, success=not code)
                    self.assertEqual(result.returncode, code, result.stderr)
                    results[-1].append((code, result.stdout, result.stderr))
                    if code:
                        self.assertEqual(self.ledger_contents(copy), before)
            return results[-1]

        self.compare_ticket_writers(seed, ("yield-path", "yield-findings", "yield-path", "reservation"), exercise,
                                    proves=("yield-path", "reservation", "decide-proof-rows/yield_path",
                                            "decide-reservation-finish/update"))
        self.assertEqual(results[0], results[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_yields(self) -> None:
        def yield_path(copy: style_ledger.Ledger) -> object:
            with closing(sqlite3.connect(copy.database)) as db:
                for state, kind, reason in (("queued", "proposal", "cannot yield from queued"),
                                            ("assigned", "structure", "cannot yield a structure ticket")):
                    with db:
                        _ = db.execute("UPDATE tickets SET state=?,kind=? WHERE id='7001'", (state, kind))
                    with self.assertRaisesRegex(style_ledger.LedgerError, reason):
                        _ = copy.ticket_yield("7001", self.sources[2])
                    with self.assertRaisesRegex(style_ledger.LedgerError, "requires an assigned proposal ticket"):
                        _ = copy.ticket_yield_findings("7001", (named,))
                with db:
                    _ = db.execute("UPDATE tickets SET state='assigned',kind='proposal' WHERE id='7001'")
            with copy._finding_observation() if files else nullcontext():  # pyright: ignore[reportPrivateUsage]
                if files:
                    self.assertNotIn(self.sources[3], copy.files_naming(copy.synced_commit(), "path", ("*.rs", "*.md")))
                with self.assertRaisesRegex(style_ledger.LedgerError, "path must be relative"):
                    _ = copy.ticket_yield("7001", "../outside")
                rust = style_config.ticket_source() is style_config.ReaderSource.RUST
                method = "_proof_read" if rust else "_yielded_findings"
                read = cast(Callable[..., object], getattr(copy, method))
                attempts = 0

                def change_ticket(*args: object, **kwargs: object) -> object:
                    nonlocal attempts
                    result = read(*args, **kwargs)
                    attempts += 1
                    if attempts == 1:
                        with closing(sqlite3.connect(copy.database)) as peer, peer:
                            _ = peer.execute("UPDATE tickets SET updated_at='changed' WHERE id='7001'")
                    return result

                def catalog() -> dict[str, object]:
                    return _rule_request.read("rule_catalog", global_root=str(self.rule_dir), names=["missing"])

                with (_rule_request.session() if rust else nullcontext(),
                      mock.patch.object(copy, method, side_effect=change_ticket)):
                    before = catalog() if rust else None
                    with (mock.patch.object(subprocess, "Popen", side_effect=AssertionError("reader restarted"))
                          if rust else nullcontext()):
                        freed = copy.ticket_yield("7001", self.sources[2])
                        self.assertEqual(freed, (named,))
                        if rust:
                            self.assertEqual(catalog(), before)
                self.assertEqual(attempts, 2)
                if files:
                    self.assertNotIn(self.sources[3], copy.open_ticket_reservation(copy.ticket_get("7001")).paths, copy.database)
            self.assertIn(copy.ticket_get("7001"), copy.proposal_tickets())
            with (mock.patch.object(_rule_request, "read", side_effect=AssertionError("reader called")),
                  mock.patch.object(subprocess, "Popen", side_effect=AssertionError("process started"))):
                self.assertEqual(copy.ticket_yield("7001", self.sources[2]), ())
                self.assertEqual(copy.ticket_yield("7001", "./" + self.sources[2]), ())
            return freed

        def yield_named(copy: style_ledger.Ledger) -> object:
            for names, reason in (((), "at least one"), (("missing",), "does not belong"),
                                  (tuple(copy.ticket_get("7001")["finding_ids"]), "frees every finding")):
                with self.assertRaisesRegex(style_ledger.LedgerError, reason):
                    _ = copy.ticket_yield_findings("7001", names)
            freed = copy.ticket_yield_findings("7001", (named,))
            self.assertEqual(freed, (style_ledger.YieldedFinding(named, "named"),))
            self.assertEqual(copy.ticket_yield_findings("7001", (named,)), ())
            return freed

        def yield_read(copy: style_ledger.Ledger) -> object:
            rust = style_config.ticket_source() is style_config.ReaderSource.RUST
            with (mock.patch.object(subprocess, "Popen", side_effect=AssertionError("process started"))
                  if rust else nullcontext()):
                with self.assertRaisesRegex(style_ledger.LedgerError, "is not in ticket files"):
                    _ = copy.ticket_yield("14", self.sources[2])
                yielded = copy.ticket_yield("14", self.sources[1])
                self.assertEqual(yielded, ())
                self.assertEqual(copy.ticket_yield("14", self.sources[1]), ())
            return yielded

        seed = self.ledger()
        seed.set_tip(self.initial_tip, "main")
        seed.ticket_add("14", ticket_owner_id("read"), "read", "names", "crates/alpha",
                        list(self.sources[:2]), [self.rule("read")])
        seed.ticket_assign("14", "main")
        self.compare_ticket_writers(seed, ("yield-path", "reservation"), yield_read,
                                    proves=("yield-path", "reservation", "decide-proof-rows/yield_path"))

        for kept, files in (
            ((self.sources[0], "type", "u8", "u16"), {}),
            ((self.sources[0], "rename", "a::path", "a::route"), {self.sources[3]: "// épath\n"}),
        ):
            with self.subTest(kept=kept):
                self.setUp()
                _, named, _ = self.yield_proposal(
                    kept, (self.sources[2], "type", "u8", "u16"), files,
                    companions=((self.sources[1], "type", "u8", "u16"),),
                )
                ledger = self.ledger()
                self.compare_ticket_writers(ledger, ("yield-path", "reservation"), yield_path,
                                            proves=("yield-path", "reservation", "decide-proof-rows/yield_path"))
                self.compare_ticket_writers(ledger, ("yield-findings", "reservation"), yield_named,
                                            proves=("yield-findings", "reservation"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_widen_cli(self) -> None:
        seed, _ = self.widen_ticket()
        (self.repo / "outside").symlink_to(self.root, target_is_directory=True)
        other = self.sources[1]
        rule = self.rule("queued")
        seed.ticket_add("2", ticket_owner_id("proposal"), "read", "names", "crates/alpha", [other], [rule])
        replies: list[list[tuple[int, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            extra = "crates/alpha/src/extra.rs"
            for path, why, actor, error in (
                (extra, " ", "worker", "requires a reason"), (extra, "move", " ", "requires --by"),
                ("../x", "move", "worker", "must be relative"),
                ("outside/x", "move", "worker", "invalid authorized path"),
                ("a\nb", "move", "worker", "invalid authorized path"),
            ):
                with self.assertRaisesRegex(style_ledger.LedgerError, error):
                    _ = copy.ticket_widen("1", (path,), why, actor, frozenset[str])
            self._check_writer_rollback(copy, "INSERT ON ticket_widened_paths",
                                        lambda: copy.ticket_widen("1", (extra,), "move", "worker", frozenset[str]))
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                replies.append([self.widen(extra), self.widen(extra), self.widen(other)])
            self.assertEqual(replies[-1][0], replies[-1][1])
            self.assertEqual(replies[-1][0][0], 0, replies[-1])
            self.assertIn("held by ticket 2", replies[-1][2][1])
            self.assertNotEqual(replies[-1][2][0], 0)
            return replies[-1]

        self.compare_ticket_writers(seed, ("widen", "widen"), exercise,
                                    proves=("widen", "decide-reservation-widen"))

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_bulk(self) -> None:
        seed, _, ids = self.refusal_ticket(secondary=True)
        finding, = seed.named_held(ids[:1])
        foreign = seed.hold(finding.rule, self.sources[2], 1, "other finding", "rename", "old", "new",
                            finding.rule_blob, "outside")
        replies: list[list[tuple[int, str, str]]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            replies.append([])
            state = "UPDATE tickets SET state=? WHERE id='2'"
            with self._proof_change(copy, state, "queued"):
                with self.assertRaisesRegex(style_ledger.LedgerError, "requires an assigned"):
                    _ = copy.ticket_refuse("2", ids[:1], "Nate", "blocked")
                with self.assertRaisesRegex(style_ledger.LedgerError, "requires an assigned"):
                    _ = copy.bulk_release("2", {ids[0]: "blocked"})
            with self._proof_change(copy, state, "assigned"):
                self.assertEqual(copy.ticket_get("2")["state"], "assigned")
            for actor, reason, names, message in (
                    (" ", "blocked", ids, "non-empty --by"),
                    ("Nate", " ", (), "non-empty --by"),
                    ("Nate", "blocked", (), "at least one finding")):
                with self.assertRaisesRegex(style_ledger.LedgerError, message):
                    _ = copy.ticket_refuse("2", names, actor, reason)
            with self.assertRaisesRegex(style_ledger.LedgerError, "without a finding"):
                _ = copy.bulk_release("2", {ids[1]: "blocked"}, keep_decisions=True)
            self._check_writer_rollback(copy, "UPDATE ON tickets",
                                        lambda: copy.ticket_refuse("2", ids[:1], "Nate", "blocked"))
            with self.assertRaisesRegex(style_ledger.LedgerError, "workspace proof requires"):
                copy.bulk_share_checkpoint(("2",))
            with self.assertRaisesRegex(style_ledger.LedgerError, "unknown ticket"):
                copy.bulk_share_checkpoint(("missing",))
            with self.assertRaisesRegex(style_ledger.LedgerError, "requires a reason"):
                _ = copy.bulk_release("2", {ids[0]: " "})
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                for named, code in ((("unknown",), 2), ((foreign.finding_id,), 2), ((ids[0], ids[2]), 2),
                                    ((ids[1],), 2), (ids[:1], 0), (ids[:1], 0)):
                    before = self.ledger_contents(copy)
                    args = [part for identity in named for part in ("--finding", identity)]
                    result = self.cli("ticket", "refuse", "--id", "2", *args, "--by", "Nate",
                                      "--reason", "blocked", success=not code)
                    self.assertEqual(result.returncode, code, result.stderr)
                    replies[-1].append((code, result.stdout, result.stderr))
                    if code:
                        self.assertEqual(self.ledger_contents(copy), before)
            return replies[-1]

        self.compare_ticket_writers(seed, ("refuse", "refuse"), exercise,
                                    proves=("refuse",))
        self.assertEqual(replies[0], replies[1])

    @unittest.skipUnless(_has_ticket_extension(), "requires the ticket extension beside the reader")
    def test_ticket_writer_widen_and_release(self) -> None:
        ledger, _, ids = self.refusal_ticket()

        def exercise(copy: style_ledger.Ledger) -> object:
            extra = ("crates/alpha/src/new.rs",)
            with self.assertRaisesRegex(style_ledger.LedgerError, "already allowed"):
                widened = copy.ticket_widen("2", extra, "move", "holder", lambda: frozenset(extra))
            widened = copy.ticket_widen("2", extra, "move", "holder", lambda: frozenset[str]())
            _ = copy.ticket_widen("2", extra, "move", "holder", lambda: self.fail("repeat approval"))
            self.assertIn(copy.ticket_get("2"), copy.proposal_tickets())
            with self.assertRaisesRegex(style_ledger.LedgerError, "already widened for another reason: move"):
                _ = copy.ticket_widen("2", extra, "new reason", "holder", lambda: frozenset[str]())
            refused = copy.ticket_refuse("2", (ids[0],), "holder", "unrelated")
            block = style_ledger.OuterBindingUnproved("missing anchor", 22, "another binding")
            released = copy.bulk_release("2", {ids[1]: block})
            return widened, refused, released

        def release_in_reverse_order(copy: style_ledger.Ledger) -> object:
            block = style_ledger.OuterBindingUnproved("missing anchor", 22, "another binding")
            released = copy.bulk_release("2", dict.fromkeys(sorted(ids, reverse=True), block))
            return released

        def retry(copy: style_ledger.Ledger) -> object:
            extra = ("crates/alpha/src/retry.rs",)
            self._check_writer_rollback(copy, "INSERT ON ticket_widened_paths",
                                        lambda: copy.ticket_widen("2", extra, "move", "holder", lambda: frozenset[str]()))
            widened = copy.ticket_widen("2", extra, "move", "holder", lambda: frozenset[str]())
            return widened

        self.compare_ticket_writers(ledger, ("widen", "widen"), retry,
                                    proves=("widen",))
        self.compare_ticket_writers(ledger, ("widen", "refuse", "refuse"), exercise,
                                    proves=("widen", "refuse"))
        self.compare_ticket_writers(ledger, ("refuse",), release_in_reverse_order,
                                    proves=("refuse",))

    def test_peer_migration_preserves_old_rows_and_accepts_multiple_peers(self) -> None:
        database = self.root / "old-peers.sqlite"
        with closing(sqlite3.connect(database)) as connection, connection:
            for version, migration in sorted(style_ledger.MIGRATIONS.items()):
                if version <= 37:
                    _ = connection.executescript(migration)
            _ = connection.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (37)")
            _ = connection.executemany("INSERT INTO ticket_predecessors VALUES (?,?)", [("2", "1"), ("3", "2")])
        with closing(style_ledger.Ledger(self.repo, database)):
            pass
        with closing(sqlite3.connect(database)) as connection, connection:
            self.assertEqual(connection.execute("SELECT * FROM ticket_predecessors ORDER BY ticket").fetchall(),
                             [("2", "1"), ("3", "2")])
            _ = connection.execute("INSERT INTO ticket_predecessors VALUES ('3','1')")
            with self.assertRaises(sqlite3.IntegrityError):
                _ = connection.execute("INSERT INTO ticket_predecessors VALUES ('3','1')")
        with closing(style_ledger.Ledger(self.repo, database)):
            pass
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT * FROM ticket_predecessors ORDER BY ticket,predecessor").fetchall(),
                             [("2", "1"), ("3", "1"), ("3", "2")])
            self.assertEqual(connection.execute("SELECT version FROM schema_version").fetchone(), (max(style_ledger.MIGRATIONS),))

    def fixed_style_units(self) -> tuple[staff.StaffRow, staff.StaffRow]:
        _ = self.enterContext(isolated_staff_file(self.root / "identity-staff.json", {}))
        owner = fixture_member("showrunner", name="style-owner")
        units = tuple(fixture_member("unit", name=name, parent=owner.id,
            worktree=staff.PresentWorktree(remote.local_machine(), self.repo.parent / name))
            for name in ("names", "types"))
        first, second = (staff.update_current_session(row.current_session,
            staff.native_id(fixture_runtime_id(row.name + "-current"))) for row in units)
        return first, second

    def test_global_ticket_counter_does_not_reuse_another_units_dropped_number(self) -> None:
        first, second = self.fixed_style_units()
        rule = self.rule("read")
        ledger = self.ledger()
        ledger.ticket_add("9", str(first.id), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        ledger.ticket_drop("9")
        self.assertEqual(ledger.next_ticket_id(), "10")
        ledger.ticket_add("10", str(second.id), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        self.assertEqual(self.ledger().next_ticket_id(), "11")
        self.assertEqual([ticket["id"] for ticket in ledger.queued_tickets(str(second.id))], ["10"])

    def test_global_ticket_counter_preserves_unused_reservations_across_connections(self) -> None:
        ledger = self.ledger()
        first = ledger.next_ticket_id()
        second = self.ledger().next_ticket_id()
        third = ledger.next_ticket_id()
        self.assertEqual((first, second, third), ("1", "2", "3"))
        self.assertEqual(self.ledger().next_ticket_id(), "4")

    def test_ticket_ids_reject_unicode_digits_and_zero_without_writes(self) -> None:
        rule = self.rule("read")
        ledger = self.ledger()
        before = ledger.database.read_bytes()
        for identity in ("٠١", "１４", "0", "-1", "1.0"):
            with self.subTest(identity=identity), self.assertRaises(style_ledger.LedgerError):
                ledger.ticket_add(identity, ticket_owner_id("names"), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
            self.assertEqual(ledger.database.read_bytes(), before)
        self.assertEqual(ledger.next_ticket_id(), "1")

    def test_ticket_counter_reservation_stays_above_later_explicit_ticket_ids(self) -> None:
        rule = self.rule("read")
        ledger = self.ledger()
        self.assertEqual(ledger.next_ticket_id(), "1")
        ledger.ticket_add("14", ticket_owner_id("names"), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        self.assertEqual(self.ledger().next_ticket_id(), "15")
        ledger.ticket_drop("14")
        self.assertEqual(self.ledger().next_ticket_id(), "16")

    def test_global_ticket_id_selects_its_ticket_and_names_its_phase(self) -> None:
        first = self.fixed_style_units()[0]
        rule = self.rule("structure", "tier: D\nfamily: modules\n")
        ledger = self.ledger()
        ledger.ticket_add("14", str(first.id), "structure", "names", "crates/alpha", [], [rule])
        ticket = ledger.ticket_get("14")
        self.assertEqual((ticket["id"], ticket["unit"]), ("14", str(first.id)))
        mechanical_class = mechanical_classes.MechanicalClass(
            "fixture-move", "item_move", ("structure",), "Move the fixture item.")
        with mock.patch.object(mechanical_classes, "classes", return_value=(mechanical_class,)):
            text = style_plan.phase_text(ticket, ledger.pinned_rule_texts("14"), self.root / "plan.md", "Fixture context.")
        self.assertEqual(text.splitlines()[0], "### Phase 14 — 14  · status: todo")
        self.assertIn("--ticket 14", text)

    def test_style_ticket_keeps_its_fixed_owner_after_rename_and_clear(self) -> None:
        first, second = self.fixed_style_units()
        rule = self.rule("read")
        ledger = self.ledger()
        files = list(self.sources[:2])
        ledger.ticket_add("14", str(first.id), "read", "names", "crates/alpha", files, [rule])
        ledger.wait_for_sync(str(first.id))
        before = ledger.database.read_bytes()
        _ = staff.rename(first.id, "renamed-style")
        current = staff.update_current_session(first.current_session,
            staff.native_id(fixture_runtime_id("style-after-clear")))
        reader = self.ledger()
        ticket, = reader.queued_tickets(str(current.id))
        self.assertEqual((ticket["id"], ticket["unit"]), ("14", str(first.id)))
        display = coverage_report.ticket_line(ticket, reader.unit_name(ticket["unit"]))
        self.assertIn(" · renamed-style · ", display)
        self.assertNotIn(str(first.id), display)
        self.assertEqual([wait.unit for wait in ledger.sync_waits()], [str(first.id)])
        self.assertEqual(ledger.database.read_bytes(), before)
        with self.assertRaises(style_ledger.LedgerError):
            ledger.ticket_add("14", str(second.id), "read", "names", "crates/alpha", files, [rule])
        self.assertEqual(ledger.queued_tickets(str(second.id)), ())

    def test_staff_id_migration_resumes_after_reference_file_and_preserves_ticket_links(self) -> None:
        from scripts.direct import phase_reservation

        first, second = self.fixed_style_units()
        rule = self.rule("read")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        files = list(self.sources[:2])
        ledger.ticket_add("14", str(first.id), "read", "names", "crates/alpha", files, [rule],
                          batch_owner=style_ledger.BatchOwner("migration-batch"))
        ledger.ticket_assign("14", "main")
        self.record(rule, files[0], self.initial_tip, ticket="14")
        finding = ledger.hold(rule, files[0], 1, "pub fn old() {}", "rename", "old", "fresh",
                              self.blob(rule), "14")
        ledger.waive_held(finding.finding_id, style_ledger.WaiveByUnit("14"))
        ledger.record_candidate("14", files[0], 1, "Check the public name.")
        _ = ledger.ticket_yield("14", files[1])
        ledger.wait_for_sync(str(first.id))
        ledger.ticket_add("15", str(second.id), "read", "names", "crates/alpha", files, [rule])
        old_first, old_second = "names-unit-7", "types-unit-7"
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET id=?,unit=? WHERE id='14'", (old_first, first.name))
            _ = connection.execute("UPDATE tickets SET id=?,unit=? WHERE id='15'", (old_second, second.name))
            _ = connection.execute("UPDATE judgments SET ticket=? WHERE ticket='14'", (old_first,))
            _ = connection.execute("UPDATE held_findings SET ticket=?,build_ticket=? WHERE finding_id=?",
                                   (old_first, old_first, finding.finding_id))
            _ = connection.execute("UPDATE held_findings SET waived_by=? WHERE finding_id=?",
                                   (old_first, finding.finding_id))
            _ = connection.execute("UPDATE rule_candidates SET ticket=?,unit=? WHERE ticket='14'",
                                   (old_first, first.name))
            _ = connection.execute("UPDATE ticket_yields SET ticket=? WHERE ticket='14'", (old_first,))
            _ = connection.execute("UPDATE ticket_reservations SET ticket=? WHERE ticket='14'", (old_first,))
            _ = connection.execute("UPDATE ticket_batch_owners SET ticket=? WHERE ticket='14'", (old_first,))
            _ = connection.execute("UPDATE sync_waits SET unit=? WHERE unit=?", (first.name, str(first.id)))
        reference = self.root / "references.json"
        _ = reference.write_text(json.dumps({"tickets": [old_first, old_second], "keep": old_first + "-extra"}))
        bulk = ledger.database.parent / "bulk_review" / (old_first + ".json")
        bulk.parent.mkdir()
        _ = bulk.write_text(json.dumps({"ticket": old_first}))
        reservation_run = self.root / "reservation"
        reservation = phase_reservation.phase_directory(reservation_run, "fixture") / phase_reservation.STATE_FILE
        reservation.parent.mkdir(parents=True)
        _ = reservation.write_text(json.dumps({phase_reservation.HELD_FOR_TICKET: old_first}))
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET reservation_session_dir=?,reservation_phase='fixture' WHERE id=?",
                                   (str(reservation_run), old_first))
        staff_before = staff.snapshot().rows

        self.assertEqual(ledger.migrate_staff_ids(references=(reference,), stop_after_first=True), (str(reference),))
        with closing(sqlite3.connect(ledger.database)) as connection:
            rows = cast(list[tuple[str]], connection.execute("SELECT id FROM tickets").fetchall())
            self.assertEqual({row[0] for row in rows}, {old_first, old_second})
        with self.assertRaisesRegex(style_ledger.LedgerError, "legacy ticket ids remain"):
            _ = ledger.next_ticket_id()
        self.assertEqual(len(ledger.migrate_staff_ids(references=(reference,))), 3)

        payload = cast(dict[str, object], json.loads(reference.read_text()))
        ticket_ids = cast(list[str], payload["tickets"])
        self.assertEqual(len(set(ticket_ids)), 2)
        self.assertTrue(all(identity.isdecimal() for identity in ticket_ids))
        self.assertEqual(payload["keep"], old_first + "-extra")
        active, = ledger.ticket_open(str(first.id))
        queued, = ledger.queued_tickets(str(second.id))
        self.assertEqual((active["id"], queued["id"]), tuple(ticket_ids))
        self.assertFalse(bulk.exists())
        moved_bulk = bulk.with_stem(active["id"])
        self.assertEqual(json.loads(moved_bulk.read_text()), {"ticket": active["id"]})
        self.assertEqual(json.loads(reservation.read_text()), {phase_reservation.HELD_FOR_TICKET: active["id"]})
        self.assertEqual(ledger.ticket_batch_owner(active["id"]), style_ledger.BatchOwner("migration-batch"))
        held, = ledger.named_held((finding.finding_id,))
        self.assertEqual((held.ticket, held.build_ticket),
                         (active["id"], style_ledger.BuildTicket(active["id"])))
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT DISTINCT ticket FROM judgments").fetchall(), [(active["id"],)])
            self.assertEqual(connection.execute("SELECT ticket,unit FROM rule_candidates").fetchall(),
                             [(active["id"], str(first.id))])
            self.assertEqual(connection.execute("SELECT DISTINCT ticket FROM ticket_yields").fetchall(), [(active["id"],)])
            self.assertEqual(connection.execute("SELECT waived_by FROM held_findings WHERE finding_id=?",
                                                (finding.finding_id,)).fetchall(), [(active["id"],)])
        self.assertEqual([wait.unit for wait in ledger.sync_waits()], [str(first.id)])
        self.assertEqual(ledger.open_ticket_reservation(active).paths, {files[0]})
        before = (ledger.database.read_bytes(), reference.read_bytes(), reference.stat().st_mtime_ns,
                  moved_bulk.read_bytes(), moved_bulk.stat().st_mtime_ns, reservation.read_bytes())
        self.assertEqual(ledger.migrate_staff_ids(references=(reference,)), ())
        self.assertEqual((ledger.database.read_bytes(), reference.read_bytes(), reference.stat().st_mtime_ns,
                          moved_bulk.read_bytes(), moved_bulk.stat().st_mtime_ns, reservation.read_bytes()), before)
        self.assertEqual(staff.snapshot().rows, staff_before)

    def test_migration_keeps_an_unknown_owner_and_allows_known_owners_to_continue(self) -> None:
        first, second = self.fixed_style_units()
        rule = self.rule("read")
        ledger = self.ledger()
        for identity, row in (("14", first), ("15", second)):
            ledger.ticket_add(identity, str(row.id), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
            ledger.record_candidate(identity, self.sources[0], 1, "Keep the name clear.")
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET id='known-unit-1',unit=? WHERE id='14'", (first.name,))
            _ = connection.execute("UPDATE tickets SET id='missing-unit-1',unit='missing' WHERE id='15'")
            _ = connection.execute("UPDATE rule_candidates SET ticket='known-unit-1',unit=? WHERE ticket='14'", (first.name,))
            _ = connection.execute("UPDATE rule_candidates SET ticket='missing-unit-1',unit='missing' WHERE ticket='15'")
        reference = self.root / "references.json"
        _ = reference.write_text('["known-unit-1", "missing-unit-1"]\n')
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertTrue(ledger.migrate_staff_ids(references=(reference,)))
        self.assertEqual(sum(line.startswith("anomaly:") for line in output.getvalue().splitlines()), 1)
        self.assertIn("missing", output.getvalue())
        known, unknown = cast(list[str], json.loads(reference.read_text()))
        self.assertEqual(ledger.ticket_get(known)["unit"], str(first.id))
        self.assertEqual(ledger.ticket_get(unknown)["unit"], "missing")
        identity = ledger.next_ticket_id()
        ledger.ticket_add(identity, str(first.id), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        before = (ledger.database.read_bytes(), ledger.database.stat().st_mtime_ns,
                  reference.read_bytes(), reference.stat().st_mtime_ns)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(ledger.migrate_staff_ids(references=(reference,)), ())
        self.assertEqual((ledger.database.read_bytes(), ledger.database.stat().st_mtime_ns,
                          reference.read_bytes(), reference.stat().st_mtime_ns), before)
        output = io.StringIO()
        with redirect_stdout(output):
            style_proposals.candidates(ledger)
        self.assertEqual(output.getvalue().count("anomaly:"), 1)
        self.assertIn(f"{known} ({first.name})", output.getvalue())

    def test_migration_normalizes_each_workspace_group_after_member_order_changes(self) -> None:
        first, second = self.fixed_style_units()
        rule = self.rule("read")
        ledger = self.ledger()
        for identity, row in (("1", first), ("2", second)):
            ledger.ticket_add(identity, str(row.id), "read", "names", ".", list(self.sources[:2]), [rule])
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET kind='proposal',state='checkpointed',base=?,branch='refs/heads/main',checkpoint=?",
                                   (self.initial_tip, self.initial_tip))
            _ = connection.execute("UPDATE tickets SET id='a-unit-1',created_at='2026-02-02' WHERE id='1'")
            _ = connection.execute("UPDATE tickets SET id='z-unit-1',created_at='2026-02-01' WHERE id='2'")
            _ = connection.executemany("INSERT INTO bulk_workspace_tickets VALUES (?, 'a-unit-1')", [("a-unit-1",), ("z-unit-1",)])
            _ = connection.execute("UPDATE ticket_counter SET value=0")
        reference = self.root / "group.json"
        _ = reference.write_text('["a-unit-1", "z-unit-1"]')
        self.assertTrue(ledger.migrate_staff_ids(references=(reference,)))
        self.assertEqual(json.loads(reference.read_text()), ["2", "1"])
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT ticket,batch FROM bulk_workspace_tickets ORDER BY ticket").fetchall(),
                             [("1", "1"), ("2", "1")])
        ledger.bulk_share_checkpoint(("1", "2"))
        before = (ledger.database.read_bytes(), ledger.database.stat().st_mtime_ns, reference.stat().st_mtime_ns)
        self.assertEqual(ledger.migrate_staff_ids(references=(reference,)), ())
        self.assertEqual((ledger.database.read_bytes(), ledger.database.stat().st_mtime_ns, reference.stat().st_mtime_ns), before)

    def test_fixed_ticket_owners_ignore_same_names_in_other_productions(self) -> None:
        first, _ = self.fixed_style_units()
        other_parent = fixture_member("showrunner", name="other-style")
        second = fixture_member("unit", name=first.name, parent=other_parent.id)
        rule = self.rule("read")
        ledger = self.ledger()
        for identity, row in (("1", first), ("2", second)):
            ledger.ticket_add(identity, str(row.id), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        self.assertEqual([ticket["id"] for ticket in ledger.queued_tickets(str(first.id))], ["1"])
        self.assertEqual([ticket["id"] for ticket in ledger.queued_tickets(str(second.id))], ["2"])
        with self.assertRaises(style_ledger.LedgerError):
            _ = ledger.ticket_open(first.name)
        with self.assertRaises(style_ledger.LedgerError):
            _ = ledger.ticket_open(str(first.current_session))

    def test_ticket_command_uses_its_worktree_production_without_a_kind_field(self) -> None:
        first, _ = self.fixed_style_units()
        other_parent = fixture_member("showrunner", name="other-style")
        second = fixture_member("unit", name=first.name, parent=other_parent.id,
            worktree=staff.PresentWorktree(remote.local_machine(), self.root / "other-names"))
        ledger = self.ledger()
        with mock.patch("scripts.agents.remote.local_machine", return_value=remote.local_machine()):
            for row in (first, second):
                self.assertIsInstance(row.worktree, staff.PresentWorktree)
                assert isinstance(row.worktree, staff.PresentWorktree)
                with mock.patch.object(ledger, "repo", row.worktree.path):
                    self.assertEqual(style_ledger.command_ticket_holder(first.name, ledger).id, row.id)


    def test_staff_id_migration_rechecks_ownership_after_clear_and_keeps_the_fixed_key(self) -> None:
        first = self.fixed_style_units()[0]
        rule = self.rule("read")
        ledger = self.ledger()
        ledger.ticket_add("14", str(first.id), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET unit=?", (first.name,))
        before = staff.snapshot()
        cleared = replace(first, current_session=staff.native_id(fixture_runtime_id("migration-clear")))
        after = staff.StaffSnapshot(tuple(cleared if row.id == first.id else row for row in before.rows))
        with mock.patch.object(staff, "snapshot", side_effect=[before, after]) as snapshots:
            self.assertEqual(ledger.migrate_staff_ids(), (str(ledger.database),))
        self.assertEqual(snapshots.call_count, 2)
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT id,unit FROM tickets").fetchall(), [("14", str(first.id))])
        self.assertEqual(staff.snapshot().rows, before.rows)

    def test_bulk_tickets_share_the_showrunner_without_unit_predecessors(self) -> None:
        ledger, rule, first = self.site_fixture()
        holder = ledger.bulk_holder()
        second = ledger.hold(rule, self.sources[1], 1, "another site", "type", "u32", "u64",
                             self.blob(rule), "outside")
        decision = self.root / "second-decision.md"
        ledger.file_held(second.finding_id, decision)
        for identity, finding, proposal in (("14", first, self.root / "decision.md"), ("15", second, decision)):
            ledger.ticket_add(identity, str(holder.id), "proposal", "names", ".", [finding.path], [rule],
                proposal=str(proposal), finding_ids=(finding.finding_id,),
                batch_owner=style_ledger.BatchOwner("shared-batch"))
            ledger.ticket_assign(identity, "main")
        self.assertEqual({ticket["id"] for ticket in ledger.ticket_open(str(holder.id))}, {"14", "15"})
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT * FROM ticket_predecessors").fetchall(), [])
        self.assertEqual({ledger.ticket_get(identity)["unit"] for identity in ("14", "15")}, {str(holder.id)})

    def test_legacy_bulk_label_migrates_to_the_style_showrunner(self) -> None:
        ledger, rule, finding = self.site_fixture()
        holder = ledger.bulk_holder()
        ledger.ticket_add("14", str(holder.id), "proposal", "names", ".", [finding.path], [rule],
            proposal=str(self.root / "decision.md"), finding_ids=(finding.finding_id,),
            batch_owner=style_ledger.BatchOwner("legacy-batch"))
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET unit='unrecorded-bulk-label' WHERE id='14'")
        before = staff.snapshot()
        self.assertEqual(ledger.migrate_staff_ids(), (str(ledger.database),))
        self.assertEqual(ledger.ticket_get("14")["unit"], str(holder.id))
        self.assertEqual(ledger.ticket_batch_owner("14"), style_ledger.BatchOwner("legacy-batch"))
        finished = ledger.database.read_bytes()
        self.assertEqual(ledger.migrate_staff_ids(), ())
        self.assertEqual(ledger.database.read_bytes(), finished)
        self.assertEqual(staff.snapshot(), before)

    def refusal_ticket(self, *, secondary: bool = False) -> tuple[style_ledger.Ledger, Path, tuple[str, ...]]:
        """An assigned approved ticket with three findings, optionally from two decisions."""
        ledger, issue = self.widen_ticket()
        ledger.ticket_drop("1")
        ledger.set_tip(self.initial_tip, "main")
        first = ledger.proposal_findings(issue)[0]
        extra = ledger.hold(first.rule, first.path, 22, "another binding", "rename", "another", "fresh_name",
                            first.rule_blob, "outside")
        ledger.file_held(extra.finding_id, issue)
        findings = ledger.proposal_findings(issue)
        ids = tuple(finding.finding_id for finding in findings)
        decisions: tuple[Path, ...] = ()
        if secondary:
            other = self.root / "secondary.md"
            _ = other.write_text(issue.read_text())
            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                _ = connection.execute("UPDATE held_findings SET proposal=? WHERE finding_id=?", (str(other), ids[1]))
            decisions = (other,)
        ledger.ticket_add("2", ticket_owner_id("names"), "proposal", "names", "crates/alpha", list(self.sources[:2]),
                          [findings[0].rule], proposal=str(issue), proposals=decisions, finding_ids=ids)
        ledger.ticket_assign("2", "main")
        return ledger, issue, ids

    def test_ticket_refuse_keeps_other_findings_and_the_approved_gate_in_both_active_states(self) -> None:
        ledger, issue, ids = self.refusal_ticket()
        with closing(sqlite3.connect(ledger.database)) as connection, closing(sqlite3.connect(":memory:")) as pristine:
            connection.backup(pristine)
            for state in ("assigned", "checkpointed"):
                with self.subTest(state=state):
                    if state == "checkpointed":
                        ledger.ticket_checkpoint("2", self.initial_tip)
                    before = ledger.ticket_open(ticket_owner_id("names"))[0]
                    # All membership/ownership writes remain in the existing release operation.
                    with mock.patch.object(style_ledger.Ledger, "bulk_release", autospec=True,
                                           side_effect=style_ledger.Ledger.bulk_release) as release:
                        result = self.cli("ticket", "refuse", "--id", "2", "--finding", ids[0],
                                          "--by", "Nate", "--reason", "would shadow an enclosing binding")
                    release.assert_called_once()
                    self.assertEqual(len(result.stdout.splitlines()), 1)
                    origin = ledger.ticket_origin("2")
                    self.assertIsInstance(origin, style_ledger.ApprovedProposal)
                    assert isinstance(origin, style_ledger.ApprovedProposal)
                    approved = style_plan.approved_ticket(ledger, "2", origin)
                    self.assertEqual({finding.finding_id for finding in approved.findings}, set(ids[1:]))
                    released, = ledger.named_held((ids[0],))
                    self.assertEqual((released.state, released.build_ticket),
                                     (style_ledger.Filed(issue), style_ledger.NoBuildTicket()))
                    row, = ledger.bulk_refusals("2")
                    self.assertEqual((row.finding_id, row.reason), (ids[0], "would shadow an enclosing binding"))
                    after = ledger.ticket_open(ticket_owner_id("names"))[0]
                    self.assertEqual((after["state"], after["checkpoint"], after["base"], after["files"], after["rules"]),
                                     (before["state"], before["checkpoint"], before["base"], before["files"], before["rules"]))
                    pristine.backup(connection)

    def test_ticket_refuse_removes_an_already_waived_finding_and_the_gate_passes(self) -> None:
        ledger, _, ids = self.refusal_ticket()
        ledger.waive_held(ids[0], style_ledger.WaiveByPerson("Nate"))
        waived, = ledger.named_held((ids[0],))
        _ = self.cli("ticket", "refuse", "--id", "2", "--finding", ids[0],
                     "--by", "Nate", "--reason", "would shadow")
        released, = ledger.named_held((ids[0],))
        self.assertEqual(released, replace(waived, build_ticket=style_ledger.NoBuildTicket()))
        origin = ledger.ticket_origin("2")
        assert isinstance(origin, style_ledger.ApprovedProposal)
        self.assertEqual({finding.finding_id for finding in style_plan.approved_ticket(ledger, "2", origin).findings},
                         set(ids[1:]))

    def test_ticket_refuse_releases_multiple_named_findings_in_one_request(self) -> None:
        ledger, _, ids = self.refusal_ticket()
        _ = self.cli("ticket", "refuse", "--id", "2", "--finding", ids[0], "--finding", ids[1],
                     "--by", "Nate", "--reason", "would shadow")
        origin = ledger.ticket_origin("2")
        assert isinstance(origin, style_ledger.ApprovedProposal)
        self.assertEqual(origin.finding_ids, (ids[2],))
        self.assertEqual({row.finding_id for row in ledger.bulk_refusals("2")}, set(ids[:2]))
        self.assertEqual(len(style_plan.approved_ticket(ledger, "2", origin).findings), 1)

    def test_ticket_refuse_rejects_unknown_and_foreign_ids_before_any_write(self) -> None:
        ledger, _, ids = self.refusal_ticket()
        finding, = ledger.named_held(ids[:1])
        foreign = ledger.hold(finding.rule, self.sources[2], 1, "other finding", "rename", "old", "new",
                              finding.rule_blob, "outside")
        for identity, message in (("unknown", "unknown held finding"), (foreign.finding_id, "does not belong to ticket")):
            with self.subTest(finding=identity):
                before = self.ledger_contents(ledger)
                result = self.cli("ticket", "refuse", "--id", "2", "--finding", ids[0], "--finding", identity,
                                  "--by", "Nate", "--reason", "would shadow", success=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)
                self.assertEqual(self.ledger_contents(ledger), before)

    def test_ticket_refuse_preserves_every_contributing_issue_rule(self) -> None:
        ledger, _, ids = self.refusal_ticket(secondary=True)
        # Either primary or secondary losing its last finding must refuse the whole request.
        for removing in ((ids[0], ids[2]), (ids[1],)):
            with self.subTest(findings=removing):
                finding, = ledger.named_held(removing[:1])
                assert isinstance(finding.state, style_ledger.Filed)
                before = self.ledger_contents(ledger)
                arguments = [part for identity in removing for part in ("--finding", identity)]
                result = self.cli("ticket", "refuse", "--id", "2", *arguments,
                                  "--by", "Nate", "--reason", "would shadow", success=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn(f"issue {finding.state.proposal} without a finding of its rule", result.stderr)
                self.assertEqual(self.ledger_contents(ledger), before)

    def test_ticket_refuse_requires_a_kept_finding_of_the_issue_rule(self) -> None:
        ledger, issue, ids = self.refusal_ticket()
        _ = issue.write_text(issue.read_text().replace("style_rule:", "style_rule: unrelated\nprevious_rule:"))
        before = self.ledger_contents(ledger)
        result = self.cli("ticket", "refuse", "--id", "2", "--finding", ids[0],
                          "--by", "Nate", "--reason", "would shadow", success=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn(f"issue {issue} without a finding of its rule unrelated", result.stderr)
        self.assertEqual(self.ledger_contents(ledger), before)


    def test_ticket_refuse_rerun_is_one_line_and_changes_no_records(self) -> None:
        ledger, _, ids = self.refusal_ticket()
        arguments = ("ticket", "refuse", "--id", "2", "--finding", ids[0], "--finding", ids[0],
                     "--by", "Nate", "--reason", "would shadow")
        first = self.cli(*arguments)
        before = self.ledger_contents(ledger)
        repeated = self.cli(*arguments)
        self.assertEqual(repeated.stdout, first.stdout)
        self.assertEqual(len(repeated.stdout.splitlines()), 1)
        self.assertEqual(self.ledger_contents(ledger), before)

    def test_ticket_refuse_rejects_tickets_that_cannot_hold_unmerged_edits(self) -> None:
        ledger, _, ids = self.refusal_ticket()
        with closing(sqlite3.connect(ledger.database)) as connection, closing(sqlite3.connect(":memory:")) as pristine:
            connection.backup(pristine)
            for state in ("queued", "merged", "dropped"):
                with self.subTest(state=state):
                    _ = connection.execute("UPDATE tickets SET state=? WHERE id='2'", (state,))
                    connection.commit()
                    before = self.ledger_contents(ledger)
                    result = self.cli("ticket", "refuse", "--id", "2", "--finding", ids[0],
                                      "--by", "Nate", "--reason", "would shadow", success=False)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("refusal requires an assigned or checkpointed proposal ticket", result.stderr)
                    self.assertEqual(self.ledger_contents(ledger), before)
                    pristine.backup(connection)

    def test_restored_restructure_findings_keep_their_merged_owner_after_rule_changes(self) -> None:
        ledger, _, issue, ids, checkpoint = self.withdrawn_checkpointed_ticket()
        # The incident's durable records contain restructure findings with no automatic applied check.
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.executemany("UPDATE held_findings SET kind='restructure' WHERE finding_id=?",
                                       [(identity,) for identity in ids])
        ledger.ticket_restore_checkpoint("1")
        self.assertEqual(len(merged_not_built(ledger.ticket_merge("1"))), len(ids))
        self.assertEqual(self.ticket_row("1")[0], "merged")
        rule_file = self.rule_dir / "decision.md"
        _ = rule_file.write_text(rule_file.read_text() + "New requirement after merge.\n")
        definitions = {item.rule_id: item for item in rules.load_rules(self.repo)}
        withdrawal = ledger.withdraw_superseded(definitions)
        self.assertEqual(withdrawal.withdrawn, ())
        self.assertEqual({item.finding.finding_id for item in withdrawal.kept}, set(ids))
        for finding in ledger.named_held(ids):
            self.assertEqual((finding.state, finding.build_ticket),
                             (style_ledger.Filed(issue), style_ledger.BuildTicket("1")))
        completed = ledger.mark_built_at_merge(ids, checkpoint, style_ledger.ReadByPerson("reviewer"))
        self.assertEqual(len(completed), len(ids))
        self.assertTrue(all(isinstance(finding.state, style_ledger.Built) for finding in ledger.named_held(ids)))

    def test_rule_change_keeps_checkpointed_findings_for_their_normal_merge(self) -> None:
        ledger, _, issue, ids, checkpoint = self.checkpointed_decision_ticket()
        rule_file = self.rule_dir / "decision.md"
        _ = rule_file.write_text(rule_file.read_text() + "New requirement.\n")
        definitions = {item.rule_id: item for item in rules.load_rules(self.repo)}
        result = ledger.withdraw_superseded(definitions)
        self.assertEqual(result.withdrawn, ())
        self.assertEqual({item.finding.finding_id for item in result.kept}, set(ids))
        self.assertEqual([(ticket["state"], ticket["checkpoint"]) for ticket in ledger.ticket_open(ticket_owner_id("names"))],
                         [("checkpointed", checkpoint)])
        for finding in ledger.named_held(ids):
            self.assertEqual((finding.state, finding.build_ticket), (style_ledger.Filed(issue), style_ledger.BuildTicket("1")))
        self.assertEqual(ledger.ticket_merge("1"), ())
        self.assertTrue(all(isinstance(finding.state, style_ledger.Built) for finding in ledger.named_held(ids)))
        self.assertEqual(ledger.withdraw_superseded(definitions).withdrawn, ())

    def test_rule_change_still_drops_assigned_and_queued_tickets(self) -> None:
        ledger, rule, finding = self.site_fixture()
        issue = self.root / "decision.md"
        ledger.ticket_add("19001", ticket_owner_id("build"), "proposal", "names", "crates/alpha", [finding.path], [rule],
                          proposal=str(issue), finding_ids=(finding.finding_id,))
        ledger.ticket_assign("19001", "main")
        ledger.ticket_add("20001", ticket_owner_id("queued"), "read", "names", "crates/beta", [self.sources[2]], [rule])
        rule_file = self.rule_dir / "site-rule.md"
        _ = rule_file.write_text(rule_file.read_text() + "New requirement.\n")
        _ = ledger.withdraw_superseded({item.rule_id: item for item in rules.load_rules(self.repo)})
        self.assertEqual(ledger.ticket_open(ticket_owner_id("build")), ())
        self.assertEqual(self.ticket_row("20001")[0], "dropped")
        self.assertIsInstance(ledger.named_held((finding.finding_id,))[0].state, style_ledger.Withdrawn)

    def test_rule_change_cannot_drop_a_checkpointed_successor_or_cancel_through_it(self) -> None:
        ledger, _, _, ids, checkpoint = self.checkpointed_decision_ticket()
        rule = self.rule("ancestor")
        ledger.ticket_add("16001", ticket_owner_id("ancestor"), "read", "names", "crates/beta", [self.sources[2]], [rule])
        ledger.ticket_assign("16001", "main")
        ledger.ticket_add("32001", ticket_owner_id("later"), "read", "names", "crates/beta", [self.sources[3]], [rule])
        # A persisted dependency must not turn a checkpoint into cancellable work.
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.executemany("INSERT INTO ticket_predecessors VALUES (?,?)",
                                       [("1", "16001"), ("32001", "1")])
        rule_file = self.rule_dir / "ancestor.md"
        _ = rule_file.write_text(rule_file.read_text() + "New requirement.\n")
        # The later ticket pins the current body; only the dependency could cancel it.
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET rule_blobs=? WHERE id='32001'", (json.dumps({rule: self.blob(rule)}),))
        _ = ledger.withdraw_superseded({item.rule_id: item for item in rules.load_rules(self.repo)})
        self.assertEqual(ledger.ticket_open(ticket_owner_id("ancestor")), ())
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names"))[0]["checkpoint"], checkpoint)
        self.assertEqual(self.ticket_row("32001")[0], "queued")
        self.assertTrue(all(isinstance(finding.build_ticket, style_ledger.BuildTicket) for finding in ledger.named_held(ids)))

    def test_restore_withdrawn_checkpoint_returns_its_findings_for_normal_merge(self) -> None:
        ledger, _, issue, ids, checkpoint = self.withdrawn_checkpointed_ticket()
        _ = self.cli("ticket", "restore-checkpoint", "--id", "1")
        self.assertEqual((ledger.ticket_open(ticket_owner_id("names"))[0]["state"], ledger.ticket_open(ticket_owner_id("names"))[0]["checkpoint"]),
                         ("checkpointed", checkpoint))
        for finding in ledger.named_held(ids):
            self.assertEqual((finding.state, finding.build_ticket), (style_ledger.Filed(issue), style_ledger.BuildTicket("1")))
        self.assertEqual(ledger.ticket_merge("1"), ())
        self.assertTrue(all(isinstance(finding.state, style_ledger.Built) for finding in ledger.named_held(ids)))

    def test_restore_checkpoint_refuses_unproved_ticket_or_finding_without_writes(self) -> None:
        ledger, _, _, ids, _ = self.withdrawn_checkpointed_ticket()
        faults = (
            ("UPDATE tickets SET checkpoint='' WHERE id='1'", (), "checkpoint"),
            ("UPDATE tickets SET state='assigned' WHERE id='1'", (), "dropped"),
            ("UPDATE tickets SET kind='read' WHERE id='1'", (), "proposal"),
            ("UPDATE tickets SET finding_ids='[]' WHERE id='1'", (), "findings"),
            ("DELETE FROM held_findings WHERE finding_id=?", (ids[1],), "finding"),
            ("DELETE FROM rule_body_withdrawals WHERE finding_id=?", (ids[1],), "withdrawal"),
            ("UPDATE held_findings SET updated_at='other-time' WHERE finding_id=?", (ids[1],), "withdrawal"),
            ("UPDATE held_findings SET build_ticket='another-ticket' WHERE finding_id=?", (ids[1],), "withdrawal"),
            ("UPDATE held_findings SET proposal='other-decision' WHERE finding_id=?", (ids[1],), "decision"),
            ("UPDATE held_findings SET state='built' WHERE finding_id=?", (ids[1],), "withdrawal"),
            ("UPDATE held_findings SET withdrawn_by=1 WHERE finding_id=?", (ids[1],), "withdrawal"),
            ("UPDATE held_findings SET duplicate_of='duplicate' WHERE finding_id=?", (ids[1],), "withdrawal"),
            ("UPDATE held_findings SET declaration_gone_at='gone' WHERE finding_id=?", (ids[1],), "withdrawal"),
            ("UPDATE held_findings SET built_at='built-before' WHERE finding_id=?", (ids[1],), "withdrawal"),
            ("UPDATE held_findings SET path='unrecorded.rs' WHERE finding_id=?", (ids[1],), "recorded files"),
        )
        with closing(sqlite3.connect(ledger.database)) as connection, closing(sqlite3.connect(":memory:")) as pristine:
            connection.backup(pristine)
            for sql, parameters, reason in faults:
                with self.subTest(fault=sql):
                    _ = connection.execute(sql, parameters)
                    connection.commit()
                    before = self.ledger_contents(ledger)
                    result = self.cli("ticket", "restore-checkpoint", "--id", "1", success=False)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(reason, result.stderr)
                    self.assertEqual(self.ledger_contents(ledger), before)
                    # Restore the same historical fixture before testing the next independent refusal.
                    pristine.backup(connection)

    def test_restore_checkpoint_restores_unchanged_members_released_in_the_same_cancellation(self) -> None:
        ledger, _, _, ids, _ = self.withdrawn_checkpointed_ticket()
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET state='filed' WHERE finding_id=?", (ids[1],))
            _ = connection.execute("DELETE FROM rule_body_withdrawals WHERE finding_id=?", (ids[1],))
        _ = self.cli("ticket", "restore-checkpoint", "--id", "1")
        self.assertEqual(ledger.ticket_merge("1"), ())
        self.assertTrue(all(isinstance(finding.state, style_ledger.Built) for finding in ledger.named_held(ids)))

    def test_restore_checkpoint_refuses_a_drop_without_any_rule_withdrawal_evidence(self) -> None:
        ledger, _, _, _, _ = self.withdrawn_checkpointed_ticket()
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET state='filed'")
        before = self.ledger_contents(ledger)
        result = self.cli("ticket", "restore-checkpoint", "--id", "1", success=False)
        self.assertIn("no findings prove rule-body withdrawal", result.stderr)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.ledger_contents(ledger), before)

    def test_restore_checkpoint_refuses_to_reopen_a_unit_with_new_work(self) -> None:
        ledger, rule, _, _, _ = self.withdrawn_checkpointed_ticket()
        ledger.ticket_add("2", ticket_owner_id("names"), "read", "names", "crates/beta", [self.sources[2]], [rule])
        before = self.ledger_contents(ledger)
        result = self.cli("ticket", "restore-checkpoint", "--id", "1", success=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("unit has open tickets", result.stderr)
        self.assertEqual(self.ledger_contents(ledger), before)

    def test_restore_checkpoint_rolls_back_findings_if_the_ticket_write_fails(self) -> None:
        ledger, _, _, _, _ = self.withdrawn_checkpointed_ticket()
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("CREATE TRIGGER stop_restore BEFORE UPDATE OF state ON tickets "
                                   + "BEGIN SELECT RAISE(ABORT,'stop restore'); END")
        before = self.ledger_contents(ledger)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "stop restore"):
            ledger.ticket_restore_checkpoint("1")
        self.assertEqual(self.ledger_contents(ledger), before)

    def test_restore_checkpoint_requires_the_saved_plan_and_checks_checkpoint_edits(self) -> None:
        ledger, rule, _, _, _ = self.withdrawn_checkpointed_ticket()
        extra = self.sources[2]
        add_saved_reservation_path(ledger, "1", extra, style_ledger.ReservationRole.CHECKPOINT_EDIT)
        ledger.ticket_add("2", ticket_owner_id("judging"), "read", "names", "crates/beta", [extra], [rule])
        ledger.ticket_assign("2", "main")
        with self.subTest(plan="conflict"):
            before = self.ledger_contents(ledger)
            with self.assertRaisesRegex(style_ledger.LedgerError, f"overlap: {extra} held by ticket 2"):
                ledger.ticket_restore_checkpoint("1")
            self.assertEqual(self.ledger_contents(ledger), before)
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("DELETE FROM ticket_reservations WHERE ticket='1'")
        with self.subTest(plan="missing"):
            before = self.ledger_contents(ledger)
            with self.assertRaisesRegex(style_ledger.LedgerError, "missing saved reservation"):
                ledger.ticket_restore_checkpoint("1")
            self.assertEqual(self.ledger_contents(ledger), before)

    def test_proposal_migration_preserves_generations_and_backfills_legacy_decisions(self) -> None:
        ledger, rule, finding = self.site_fixture()
        issue = self.root / "decision.md"
        ledger.ticket_add("31001", ticket_owner_id("legacy"), "proposal", "names", "crates/alpha", [finding.path], [rule],
                          proposal=str(issue), finding_ids=(finding.finding_id,))
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("DROP TABLE ticket_proposals")
            remove_finding_anchor_schema(connection)
            _ = connection.execute("UPDATE schema_version SET version=30")
            generations = connection.execute("SELECT * FROM rule_generations").fetchall()
            judgments = connection.execute("SELECT * FROM active_judgments").fetchall()
        for _ in range(2):
            with style_ledger.Ledger(self.repo, ledger.database) as upgraded:
                self.assertEqual(upgraded.ticket_proposals("31001"), (issue,))
                self.assertEqual(upgraded.ticket_proposals("4001"), ())
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT version FROM schema_version").fetchone(), (max(style_ledger.MIGRATIONS),))
            self.assertEqual(connection.execute("SELECT * FROM ticket_proposals").fetchall(), [("31001", str(issue))])
            self.assertEqual(connection.execute("SELECT * FROM rule_generations").fetchall(), generations)
            self.assertEqual(connection.execute("SELECT * FROM active_judgments").fetchall(), judgments)

    def test_explicitly_cancelled_checkpoint_reservation_is_retried_after_reopening(self) -> None:
        session = self.held_reservation("3001")
        self.checkpointed_structure_ticket("3001", "--session-dir", str(session), "--phase", "7")
        with self.ledger() as ledger:
            ticket, = ledger.ticket_open(ticket_owner_id("modules"))
            definition = next(item for item in rules.load_rules(self.repo) if item.rule_id == ticket["rules"][0])
            _ = definition.path.write_text(definition.path.read_text() + "Changed body.\n")
            _ = ledger.withdraw_superseded({item.rule_id: item for item in rules.load_rules(self.repo)})
            self.assertEqual(self.ticket_row("3001"), ("checkpointed", str(session), "7"))
            # Stop after the ledger commits the drop and before the first release attempt.
            with (mock.patch.object(style_ledger.Ledger, "_drop_ticket_phases", side_effect=OSError("interrupted")),
                  self.assertRaisesRegex(OSError, "interrupted")):
                ledger.ticket_drop("3001")
        self.assertEqual(self.ticket_row("3001"), ("dropped", str(session), "7"))
        self.write("README.md", "Move off the held checkpoint.\n")
        _ = self.commit("Reservation release must wait")
        with self.ledger() as reopened:
            changes = reopened.reconcile("main", "main")
        self.assertTrue(any("reservation r1 stays held" in line for line in changes), changes)
        self.assertEqual(self.ticket_row("3001"), ("dropped", str(session), "7"))
        _ = self.git("reset", "-q", "--hard", self.initial_tip)
        with self.ledger() as reopened:
            self.assertIn("ticket 3001: phase 7: released reservation r1", reopened.reconcile("main", "main"))
            self.assertEqual(self.ticket_row("3001"), ("dropped", "", ""))
            calls = self.berth_calls()
            _ = reopened.reconcile("main", "main")
            self.assertEqual(self.berth_calls(), calls)
        self.assertFalse((session / "phases/7/delegated_phase_reservation_state.json").exists())

    def test_removed_judgment_rechecks_cancellation_after_its_git_proof(self) -> None:
        ledger, rule, _ = self.removed_ticket()
        path = self.sources[1]
        (self.repo / path).unlink()
        deleting = self.commit("Ticket deletes the file")
        original = style_ledger._cell_scope  # pyright: ignore[reportPrivateUsage]

        def cancel_then_scope(definition: rules.Rule, cell: str, tip: style_ledger.RepositoryTip) -> style_ledger.CellInputScope:
            with self.ledger() as other:
                other.ticket_drop("1")
            return original(definition, cell, tip)

        with (mock.patch.object(style_ledger, "_cell_scope", side_effect=cancel_then_scope),
              self.assertRaisesRegex(style_ledger.LedgerError, "cannot judge from dropped")):
            ledger.record(rule, path, deleting, self.blob(rule), "removed", ticket="1", worker="test")
        self.assertEqual(self.cell_rows(ledger, path), [])

    def test_old_body_ticket_cannot_add_or_record_before_or_after_cancellation(self) -> None:
        rule = self.rule("changed")
        with self.ledger() as ledger:
            ledger.set_tip(self.initial_tip, "main")
            ledger.ticket_add("9001", ticket_owner_id("reader"), "read", "names", "crates/alpha", [self.sources[0]], [rule])
            ledger.ticket_assign("9001", "main")
            old_blob = self.blob(rule)
            rule_file = self.rule_dir / "changed.md"
            _ = rule_file.write_text(rule_file.read_text() + "New body.\n")
            for cancelled in (False, True):
                if cancelled:
                    _ = ledger.withdraw_superseded({item.rule_id: item for item in rules.load_rules(self.repo)})
                for blob in (old_blob, self.blob(rule)):
                    with self.subTest(cancelled=cancelled, blob=blob):
                        with self.assertRaises(style_ledger.LedgerError):
                            _ = ledger.hold(rule, self.sources[0], 1, "change", "rename", "old", "new", blob, "9001")
                        with self.assertRaises(style_ledger.LedgerError):
                            ledger.record(rule, self.sources[0], self.initial_tip, blob, "clean", ticket="9001")
            self.assertEqual(ledger.held_findings(style_ledger.AllHeldFindings()), ())
            self.assertEqual(ledger.latest_ticket_judgments("9001"), ())
            self.assertEqual(ledger.ticket_open(ticket_owner_id("reader")), ())

    def test_batch_owner_migration_reruns_after_process_loss_before_version_write(self) -> None:
        ledger, rule, finding = self.site_fixture()
        ledger.ticket_add("31001", ticket_owner_id("legacy"), "read", "names", ".", [finding.path], [rule])
        with closing(sqlite3.connect(ledger.database)) as older_reader:
            _ = older_reader.execute("DROP TABLE ticket_batch_owners")
            remove_generation_schema(older_reader)
            _ = older_reader.execute("UPDATE schema_version SET version=27")
            older_reader.commit()
            before = list(older_reader.iterdump())
            tickets = older_reader.execute("SELECT * FROM tickets").fetchall()
            connect = sqlite3.connect

            def migrating(database: Path, *, timeout: float) -> sqlite3.Connection:
                connection = connect(database, timeout=timeout)

                def stop(statement: str) -> None:
                    # CREATE TABLE has executed, but neither it nor the version is committed.
                    if statement == "DELETE FROM schema_version":
                        os._exit(73)

                connection.set_trace_callback(stop)
                return connection

            child = os.fork()
            if child == 0:
                try:
                    with mock.patch.object(sqlite3, "connect", migrating):
                        with style_ledger.Ledger(self.repo, ledger.database):
                            pass
                finally:
                    os._exit(74)
            _, status = os.waitpid(child, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 73)
            self.assertEqual(list(older_reader.iterdump()), before)
            with style_ledger.Ledger(self.repo, ledger.database) as upgraded:
                self.assertEqual(upgraded.ticket_batch_owner("31001"), style_ledger.UNBATCHED_TICKET)
            # The pre-upgrade reader's queries still work; no existing table changed shape or data.
            self.assertEqual(older_reader.execute("SELECT * FROM tickets").fetchall(), tickets)
            self.assertEqual(older_reader.execute("SELECT version FROM schema_version").fetchone(),
                             (max(style_ledger.MIGRATIONS),))

    def test_batch_claim_owner_and_finding_claim_commit_or_roll_back_together(self) -> None:
        ledger, rule, finding = self.site_fixture()
        owner = style_ledger.BatchOwner("durable-intent")
        for target in ("ticket_batch_owners", "held_findings"):
            with self.subTest(fault=target):
                event = "INSERT" if target == "ticket_batch_owners" else "UPDATE"
                with closing(sqlite3.connect(ledger.database)) as connection:
                    _ = connection.execute(
                        f"CREATE TRIGGER stop_claim BEFORE {event} ON {target} "
                        + "BEGIN SELECT RAISE(ABORT, 'claim fault'); END",
                    )
                    connection.commit()
                before = self.ledger_contents(ledger)
                with self.assertRaisesRegex(sqlite3.IntegrityError, "claim fault"):
                    ledger.ticket_add("37001", ticket_owner_id("batch"), "proposal", "names", ".", [finding.path], [rule],
                                      proposal=str(self.root / "decision.md"), finding_ids=(finding.finding_id,),
                                      batch_owner=owner)
                self.assertEqual(self.ledger_contents(ledger), before)
                with closing(sqlite3.connect(ledger.database)) as connection:
                    _ = connection.execute("DROP TRIGGER stop_claim")
                    connection.commit()
        ledger.ticket_add("37001", ticket_owner_id("batch"), "proposal", "names", ".", [finding.path], [rule],
                          proposal=str(self.root / "decision.md"), finding_ids=(finding.finding_id,), batch_owner=owner)
        with style_ledger.Ledger(self.repo, ledger.database) as reader:
            self.assertEqual(reader.ticket_batch_owner("37001"), owner)
            self.assertEqual(reader.named_held((finding.finding_id,))[0].build_ticket, style_ledger.BuildTicket("37001"))

    def test_repeated_claim_cannot_replace_or_remove_its_batch_owner(self) -> None:
        ledger, rule, finding = self.site_fixture()
        owner = style_ledger.BatchOwner("original-intent")
        for requested in (owner, owner, style_ledger.BatchOwner("another-intent"), style_ledger.UNBATCHED_TICKET):
            with self.subTest(requested=requested):
                before = self.ledger_contents(ledger)

                def add() -> None:
                    ledger.ticket_add("37001", ticket_owner_id("batch"), "proposal", "names", ".", [finding.path], [rule],
                                      proposal=str(self.root / "decision.md"), finding_ids=(finding.finding_id,),
                                      batch_owner=requested)

                if requested == owner:
                    add()
                else:
                    with self.assertRaisesRegex(style_ledger.LedgerError, "different batch owner"):
                        add()
                    self.assertEqual(self.ledger_contents(ledger), before)
                self.assertEqual(ledger.ticket_batch_owner("37001"), owner)

    def test_batch_recovery_keeps_unbatched_and_foreign_claims(self) -> None:
        ledger, rule, finding = self.site_fixture()
        recovery_owner = style_ledger.BatchOwner("recovering-intent")
        for number, actual in enumerate((style_ledger.UNBATCHED_TICKET, style_ledger.BatchOwner("foreign-intent")), 1):
            with self.subTest(owner=actual):
                ticket = f"{37000 + number}"
                ledger.ticket_add(ticket, ticket_owner_id("batch"), "proposal", "names", ".", [finding.path], [rule],
                                  proposal=str(self.root / "decision.md"), finding_ids=(finding.finding_id,),
                                  batch_owner=actual)
                before = self.ledger_contents(ledger)
                with self.assertRaises(style_ledger.TicketBatchMismatch):
                    ledger.ticket_drop_batch(ticket, recovery_owner)
                self.assertEqual(self.ledger_contents(ledger), before)
                ledger.ticket_drop(ticket)
        ledger.ticket_add("37003", ticket_owner_id("batch"), "proposal", "names", ".", [finding.path], [rule],
                          proposal=str(self.root / "decision.md"), finding_ids=(finding.finding_id,),
                          batch_owner=recovery_owner)
        ledger.ticket_drop_batch("37003", recovery_owner)
        self.assertEqual(ledger.proposal_tickets()[-1]["state"], "dropped")
        self.assertEqual(ledger.named_held((finding.finding_id,))[0].build_ticket, style_ledger.NoBuildTicket())


    def git_read_failure(self) -> style_ledger.GitReadFailed:
        return style_ledger.GitReadFailed(("git", "-C", str(self.repo), "rev-parse"), 128, "fatal: PRIVATE GIT STDERR")

    def assert_git_refusal(self, ledger: style_ledger.Ledger, context: str, operation: Callable[[], object]) -> None:
        before = self.ledger_contents(ledger)
        with self.assertRaises(style_ledger.LedgerError) as refused:
            _ = operation()
        self.assertIn(context, str(refused.exception))
        self.assertNotIn("PRIVATE GIT STDERR", str(refused.exception))
        self.assertNotIn("fatal:", str(refused.exception))
        self.assertIsInstance(refused.exception.__cause__, style_ledger.GitReadFailed)
        self.assertEqual(self.ledger_contents(ledger), before, "failed proof must roll back all rows and reservations")

    def test_reader_failures_use_the_prerequisite_refusal_without_ledger_writes(self) -> None:
        settings = self.root / "style_reader.conf"
        executable = self.root / "failed-reader"
        read_tip = cast(Callable[[Path, str], style_ledger.RepositoryTip], vars(style_ledger)["_tip"])
        with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root)}):
            _ = settings.write_text("reader=python\nselection=python\nmembership=python\n")
            cache = style_ledger.GitReadCache(self.repo)
            _ = cache.tip(self.initial_tip)
            _ = settings.write_text("reader=rust\nselection=python\nmembership=python\n")
            for failure, command in (("exit", "exit 7"), ("reply", "printf 'invalid JSON\\n'")):
                _ = executable.write_text(f"#!/bin/sh\n{command}\n")
                executable.chmod(0o700)
                with (mock.patch.object(style_config, "refill_reader", return_value=style_config.ReaderSource.RUST),
                      style_reader.use_client(style_reader.ReaderClient(executable)),
                      style_ledger.Ledger(self.repo, self.root / "reader-failure.sqlite", git_cache=cache) as ledger):
                    before = self.ledger_contents(ledger)
                    operations: tuple[tuple[str, Callable[[], object]], ...] = (
                        ("tip", lambda: read_tip(self.repo, self.initial_tip)),
                        ("entries", lambda: style_ledger.tree_entries(self.repo, "HEAD")),
                        ("names", lambda: ledger.files_naming(self.initial_tip, "fn")),
                    )
                    for operation, read in operations:
                        with self.subTest(failure=failure, operation=operation):
                            with self.assertRaisesRegex(style_ledger.CheckCouldNotRun, "style reader:") as refused:
                                _ = read()
                            self.assertIsInstance(refused.exception.__cause__, style_reader.ReaderError)
                            self.assertEqual(self.ledger_contents(ledger), before)

    def test_git_boundary_checkpoint_restamp_failure_is_contextual_and_atomic(self) -> None:
        ledger = self.checkpointed_read_transition()
        ledger.ticket_add("5001", ticket_owner_id("other"), "read", "names", "crates/beta", [self.sources[2]], [self.rule("read")])
        ledger.ticket_assign("5001", "main")
        _ = ledger.ticket_base("5001")
        self.record(self.rule("read"), self.sources[2], self.initial_tip, ticket="5001")
        ledger._ancestors.clear()  # pyright: ignore[reportPrivateUsage]
        original = mock.Mock(wraps=subprocess.run)

        def fail_ancestry(command: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if "merge-base" in command:
                return subprocess.CompletedProcess(command, 128, b"", b"fatal: PRIVATE GIT STDERR")
            return cast(subprocess.CompletedProcess[bytes], original(command, **kwargs))

        with mock.patch.object(subprocess, "run", side_effect=fail_ancestry):
            self.assert_git_refusal(ledger, "ticket 5001 checkpoint:",
                                    lambda: ledger.ticket_checkpoint("5001", self.initial_tip, "held-run", "7"))
        failure = self.git_read_failure()
        with mock.patch.object(style_ledger, "_git", side_effect=failure):
            # The catch inside checkpoint_restamps must propagate, rather than silently omit verdicts.
            with self.assertRaises(style_ledger.GitReadFailed):
                _ = ledger.checkpoint_restamps(ledger.ticket_open(ticket_owner_id("other"))[0], self.initial_tip)

    def test_git_boundary_restamp_judgment_read_is_not_silently_skipped(self) -> None:
        ledger = self.checkpointed_read_transition()
        rule = self.rule("restamp")
        ledger.ticket_add("26001", ticket_owner_id("restamp"), "read", "names", "crates/beta",
                          list(self.sources[2:]), [rule])
        ledger.ticket_assign("26001", "main")
        _ = ledger.ticket_base("26001")
        for path in self.sources[2:]:
            self.record(rule, path, self.initial_tip, ticket="26001")
        self.write("README.md", "a later checkpoint\n")
        checkpoint = self.commit("Advance checkpoint")
        original = mock.Mock(wraps=subprocess.run)

        def fail_history(command: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if "--full-history" in command:
                return subprocess.CompletedProcess(command, 128, b"", b"fatal: PRIVATE GIT STDERR")
            return cast(subprocess.CompletedProcess[bytes], original(command, **kwargs))

        with mock.patch.object(subprocess, "run", side_effect=fail_history):
            self.assert_git_refusal(ledger, "ticket 26001 checkpoint:",
                                    lambda: ledger.ticket_checkpoint("26001", checkpoint, "held-run", "5"))

    def test_git_boundary_pending_pipeline_writes_roll_back_for_each_transition(self) -> None:
        ledger = self.checkpointed_read_transition()
        rule = ledger.ticket_open(ticket_owner_id("read"))[0]["rules"][0]
        ledger.ticket_add("1002", ticket_owner_id("read"), "read", "names", "crates/beta", [self.sources[2]], [rule])
        original = mock.Mock(wraps=subprocess.run)

        def fail_changed_paths(command: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if "log" in command and "--name-only" in command:
                return subprocess.CompletedProcess(command, 128, b"", b"fatal: PRIVATE GIT STDERR")
            return cast(subprocess.CompletedProcess[bytes], original(command, **kwargs))

        with mock.patch.object(subprocess, "run", side_effect=fail_changed_paths):
            self.assert_git_refusal(ledger, "ticket 1002 assign:", lambda: ledger.ticket_assign("1002", "main"))
        ledger.ticket_assign("1002", "main")
        self.record(rule, self.sources[2], self.initial_tip, ticket="1002")
        with mock.patch.object(subprocess, "run", side_effect=fail_changed_paths):
            self.assert_git_refusal(ledger, "ticket 1002 resume check:", lambda: ledger.check_ticket_pipeline("1002"))
            self.assert_git_refusal(ledger, "ticket 1002 checkpoint:",
                                    lambda: ledger.ticket_checkpoint("1002", self.initial_tip, "held-run", "8"))
        with mock.patch.object(ledger, "_check_ticket_pipelines", side_effect=self.git_read_failure()):
            self.assert_git_refusal(ledger, "ticket 1002 drop:", lambda: ledger.ticket_drop("1002"))

    def test_git_boundary_widen_callback_and_pending_writes_keep_reservations(self) -> None:
        ledger, _ = self.widen_ticket()
        original = mock.Mock(wraps=subprocess.run)

        def fail_callback(command: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if "cat-file" in command:
                return subprocess.CompletedProcess(command, 128, b"", b"fatal: PRIVATE GIT STDERR")
            return cast(subprocess.CompletedProcess[bytes], original(command, **kwargs))

        def approved() -> frozenset[str]:
            _ = unit_files.file_text(self.repo, "HEAD", "decision.md")
            return frozenset()

        with mock.patch.object(subprocess, "run", side_effect=fail_callback):
            self.assert_git_refusal(ledger, "ticket 1 widen:",
                lambda: ledger.ticket_widen("1", ("extra.rs",), "reference", "worker", approved))
        with mock.patch.object(ledger, "_check_ticket_pipelines", side_effect=self.git_read_failure()):
            self.assert_git_refusal(ledger, "ticket 1 widen:",
                lambda: ledger.ticket_widen("1", ("extra.rs",), "reference", "worker", lambda: frozenset()))

    def test_git_boundary_all_public_operations_keep_typed_failure_context(self) -> None:
        ledger = self.checkpointed_read_transition()
        rule = self.rule("new")
        ledger.ticket_add("28001", ticket_owner_id("new"), "read", "names", "crates/beta",
                          list(self.sources[2:]), [rule])
        ledger.ticket_assign("28001", "main")
        with mock.patch.object(style_ledger, "_git", side_effect=self.git_read_failure()):
            self.assert_git_refusal(ledger, "ticket 28001 base:", lambda: ledger.ticket_base("28001"))
            self.assert_git_refusal(ledger, "ticket 1001 merge:", lambda: ledger.ticket_merge("1001"))
        with mock.patch.object(ledger, "_yielded_findings", side_effect=self.git_read_failure()):
            self.assert_git_refusal(ledger, "ticket 28001 yield:", lambda: ledger.ticket_yield("28001", self.sources[0]))
        _ = ledger.ticket_merge("1001")
        with closing(sqlite3.connect(ledger.database)) as connection:
            _ = connection.execute("UPDATE tickets SET reservation_session_dir='held-run',reservation_phase='3' WHERE id='1001'")
            connection.commit()
        with mock.patch.object(style_ledger, "_git", side_effect=self.git_read_failure()):
            self.assert_git_refusal(ledger, "ticket 1001 release:", lambda: ledger.release_held_reservation("1001"))

    def test_git_boundary_later_reconcile_failure_preserves_prior_commits_and_nested_context(self) -> None:
        ledger = self.checkpointed_read_transition()
        ledger.ticket_add("5001", ticket_owner_id("other"), "read", "names", "crates/beta",
                          list(self.sources[2:]), [self.rule("other")])
        ledger.ticket_assign("5001", "missing-branch")
        # other sorts before read; reconcile commits its drop before a later 1001 merge fails.
        with mock.patch.object(ledger, "_load_rules", side_effect=self.git_read_failure()):
            with self.assertRaisesRegex(style_ledger.LedgerError, r"ticket 1001 reconcile \(merge\): git rev-parse failed") as refused:
                _ = ledger.reconcile("main", "main")
        self.assertNotIn("PRIVATE GIT STDERR", str(refused.exception))
        self.assertFalse(ledger.ticket_open(ticket_owner_id("other")))
        self.assertEqual(ledger.ticket_open(ticket_owner_id("read"))[0]["state"], "checkpointed")
        with mock.patch.object(style_ledger, "_git", side_effect=self.git_read_failure()):
            self.assert_git_refusal(ledger, "reconcile refs/heads/main:", lambda: ledger.reconcile("main", "main"))

    def test_git_boundary_proof_catches_preserve_failures_and_negative_git_answers(self) -> None:
        ledger = self.checkpointed_read_transition()
        original = mock.Mock(wraps=subprocess.run)

        def negative(command: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if "merge-base" in command or "grep" in command:
                return subprocess.CompletedProcess(command, 1, b"", b"")
            return cast(subprocess.CompletedProcess[bytes], original(command, **kwargs))

        with mock.patch.object(subprocess, "run", side_effect=negative):
            self.assertFalse(ledger._is_ancestor("missing", "other"))  # pyright: ignore[reportPrivateUsage]
            self.assertFalse(ledger.files_naming(self.initial_tip, "absent_name"))
        tip = ledger._tip(self.initial_tip)  # pyright: ignore[reportPrivateUsage]
        with mock.patch.object(ledger, "_tip", side_effect=self.git_read_failure()):
            with self.assertRaises(style_ledger.GitReadFailed):
                _ = ledger._judgment_inputs_match(  # pyright: ignore[reportPrivateUsage]
                    style_ledger.Judgment("blob", "different", self.initial_tip, "clean", style_ledger.CellInputScope.CRATE,
                                          style_ledger.DeclaredInputScope.RULE),
                    tip, style_ledger.CellInputScope.CRATE, self.sources[0], "modules")
        outside = style_ledger.GitReadFailed(("git", "rev-parse", "--show-toplevel"), 128,
                                            "fatal: not a git repository: PRIVATE GIT STDERR")
        self.assertIn("not a git repository", str(outside))
        self.assertNotIn("PRIVATE GIT STDERR", str(outside))
        self.assertNotIn("fatal:", str(outside))


    def test_widen_records_each_path_with_its_reason_name_and_time(self) -> None:
        ledger, issue = self.widen_ticket()
        extra, more = "crates/alpha/src/extra.rs", "crates/alpha/src/more.rs"
        result, output = self.widen(extra, more)
        self.assertEqual(result, 0, output)
        ledger.ticket_assign("1", "main")
        opened, = (cast(style_ledger.TicketRecord, json.loads(line))
                   for line in self.cli("ticket", "open", "--unit", "names").stdout.splitlines())
        widened = opened["widened"]
        self.assertEqual([(item["path"], item["reason"], item["widened_by"]) for item in widened],
                         [(path, "the move needs a new file", "showrunner") for path in (extra, more)])
        at = widened[0]["widened_at"]
        self.assertEqual(datetime.fromisoformat(at).utcoffset(), timezone.utc.utcoffset(None))
        self.assertEqual(output, "".join(f"widened: {path} — the move needs a new file (showrunner, {at})\n"
                                         for path in (extra, more)))
        self.assertEqual(ledger.ticket_origin("1"), style_ledger.ApprovedProposal(
            issue, style_unit_id("names"), tuple(opened["finding_ids"]), (extra, more)))
        rows = self.widened_rows(ledger)
        self.assertEqual(self.widen(extra), (0, output))
        self.assertEqual(self.widened_rows(ledger), rows)

    def test_widen_refuses_paths_another_unit_widened_or_plans_to_create(self) -> None:
        ledger, _ = self.widen_ticket()
        ledger.set_tip(self.initial_tip)
        ledger.ticket_assign("1", "main")
        rule = self.rule("other-build")
        issue = self.root / "second.md"
        old, new, extra = "crates/beta/src/to_rename.rs", "crates/beta/src/moved.rs", "crates/alpha/src/extra.rs"
        self.write(old, "pub fn helper() {}\n")
        ledger.set_tip(self.commit("Add a file for the other ticket"))
        finding = ledger.hold(rule, old, 1, "rename", "rename", "to_rename.rs", "Rename to_rename.rs to moved.rs.",
                              self.blob(rule), "outside")
        ledger.file_held(finding.finding_id, issue)
        ledger.ticket_add("2", ticket_owner_id("proposal"), "proposal", "names", "crates/beta", [old], [rule],
                          proposal=str(issue), finding_ids=(finding.finding_id,))
        ledger.ticket_assign("2", "main")
        allowed = frozenset[str]
        _ = ledger.ticket_widen("1", (extra,), "add a test", "worker one", allowed)
        for ticket, path, holder in (("2", extra, "1"), ("1", new, "2"), ("1", old, "2")):
            with self.subTest(ticket=ticket, path=path), self.assertRaisesRegex(
                style_ledger.LedgerError, rf"overlap: {re.escape(path)}.*ticket {holder}",
            ):
                _ = ledger.ticket_widen(ticket, (path,), "move the code", "worker two", allowed)
        self.assertEqual([(ticket, path) for ticket, path, *_ in self.widened_rows(ledger)], [("1", extra)])

    def test_widen_refuses_paths_held_by_queued_tickets_of_other_units(self) -> None:
        ledger, _ = self.widen_ticket()
        extra, new = "crates/alpha/src/extra.rs", "crates/alpha/src/moved.rs"
        _ = ledger.ticket_widen("1", (extra,), "add a test", "worker one", frozenset[str])
        rule = self.rule("other-build")
        issue = self.root / "second.md"
        old = self.sources[1]
        finding = ledger.hold(rule, old, 1, "rename", "rename", "other.rs", "Rename other.rs to moved.rs.",
                              self.blob(rule), "outside")
        ledger.file_held(finding.finding_id, issue)
        ledger.ticket_add("2", ticket_owner_id("proposal"), "proposal", "names", "crates/alpha", [old], [rule],
                          proposal=str(issue), finding_ids=(finding.finding_id,))
        for ticket, path, holder in (("2", extra, "1"), ("1", new, "2"), ("1", old, "2")):
            with self.subTest(ticket=ticket, path=path), self.assertRaisesRegex(
                style_ledger.LedgerError, rf"overlap: {re.escape(path)}.*ticket {holder}",
            ):
                _ = ledger.ticket_widen(ticket, (path,), "move the code", "worker two", frozenset[str])
        self.assertEqual([(ticket, path) for ticket, path, *_ in self.widened_rows(ledger)], [("1", extra)])

    def test_assignment_leaves_a_ticket_queued_when_another_unit_plans_its_destination(self) -> None:
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip)
        new = "crates/alpha/src/shared.rs"
        plans: tuple[tuple[str, str, str, style_ledger.FindingKind, str], ...] = (
            ("1", "names", self.sources[1], "rename", "Rename other.rs to shared.rs."),
            ("2", "proposal", self.sources[0], "restructure", "Move tests into shared.rs."),
        )
        for ticket, unit, old, kind, after in plans:
            rule = self.rule(f"rename-{ticket}")
            issue = self.root / f"{ticket}.md"
            finding = ledger.hold(rule, old, 1, "move", kind, Path(old).name, after, self.blob(rule), "outside")
            ledger.file_held(finding.finding_id, issue)
            ledger.ticket_add(ticket, ticket_owner_id(unit), "proposal", "names", "crates/alpha", [old], [rule],
                              proposal=str(issue), finding_ids=(finding.finding_id,))
        ledger.ticket_assign("1", "main")
        with self.assertRaisesRegex(style_ledger.LedgerError, rf"overlap: .*{re.escape(new)}.*ticket 1"):
            ledger.ticket_assign("2", "main")
        self.assertEqual(ledger.ticket_get("2")["state"], "queued")
        ledger.ticket_drop("1")
        ledger.ticket_assign("2", "main")

    def test_widen_refuses_tickets_paths_and_reasons_it_cannot_record(self) -> None:
        ledger, issue = self.widen_ticket()
        self.add_ticket("1001", [self.rule("read")])
        extra, more = "crates/alpha/src/extra.rs", "crates/alpha/src/more.rs"
        approved = issue.read_text()
        (self.repo / "linked").symlink_to(self.root, target_is_directory=True)
        refusals: tuple[tuple[str, tuple[str, ...], dict[str, str], str], ...] = (
            ("unknown ticket", (extra,), {"ticket": "9"}, "unknown ticket 9"),
            ("coverage ticket", (extra,), {"ticket": "1001"},
             "1001: only a proposal ticket widens; this is a read ticket"),
            ("empty reason", (extra,), {"reason": "  "}, "1: widen requires a reason"),
            ("empty name", (extra,), {"by": " "}, "1: widen requires --by"),
            ("absolute path", ("/etc/hosts",), {}, "path must be relative to the repository: /etc/hosts"),
            ("parent path", ("crates/../extra.rs",), {}, "path must be relative to the repository: crates/../extra.rs"),
            ("linked path", ("linked/extra.rs",), {}, "1: invalid authorized path: 'linked/extra.rs'"),
            ("line break", ("new\nextra.rs",), {}, "1: invalid authorized path: 'new\\nextra.rs'"),
            ("allowed path", (self.sources[0],), {},
             f"1: {self.sources[0]} is already allowed by the approved findings"),
        )
        for name, paths, options, message in refusals:
            with self.subTest(name):
                result, output = self.widen(*paths, **options)
                self.assertEqual((result, output), (2, f"style_plan: {message}\n"))
                self.assertEqual(self.widened_rows(ledger), [])
        with self.subTest("decision not approved"):
            _ = issue.write_text(approved.replace("status: open", "status: closed"))
            self.assertEqual(self.widen(extra), (2, "style_plan: proposal approval or filed findings changed\n"))
            self.assertEqual(self.widened_rows(ledger), [])
            _ = issue.write_text(approved)
        with self.subTest("another reason"):
            self.assertEqual(self.widen(extra)[0], 0)
            rows = self.widened_rows(ledger)
            self.assertEqual(self.widen(extra, reason="another reason"), (
                2, f"style_plan: 1: {extra} is already widened for another reason: the move needs a new file\n"))
            self.assertEqual(self.widened_rows(ledger), rows)
        with self.subTest("merged ticket"):
            with closing(sqlite3.connect(ledger.database)) as connection:
                _ = connection.execute("UPDATE tickets SET state='merged' WHERE id='1'")
                connection.commit()
            self.assertEqual(self.widen(more), (2, "style_plan: 1: cannot widen a merged ticket\n"))
            with closing(sqlite3.connect(ledger.database)) as connection:
                _ = connection.execute("UPDATE tickets SET state='queued' WHERE id='1'")
                connection.commit()
        with self.subTest("dropped ticket"):
            ledger.ticket_drop("1")
            self.assertEqual(self.widen(more), (2, "style_plan: 1: cannot widen a dropped ticket\n"))
        self.assertEqual([row[1] for row in self.widened_rows(ledger)], [extra])

    def test_seen_tip_refreshes_listed_sites_after_rule_edit_without_another_sync(self) -> None:
        rule_id = self.rule(
            "listed", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
            + "  kind: regex\n  pattern: first_marker\n  surface: whole\n",
        )
        self.write(self.sources[0], "pub fn first_marker() {}\n")
        self.write(self.sources[2], "pub fn second_marker() {}\n")
        tip = self.commit("Candidate markers")
        self.set_tip(tip)
        _ = self.cli("tip", "done", "--tip", tip)
        self.assertEqual(self.cli("tip", "seen", "--tip", tip).stdout.strip(), "seen")
        self.assertEqual({site.path for site in self.ledger().listed_sites(rule_id)}, {self.sources[0]})
        path = self.rule_dir / "listed.md"
        _ = path.write_text(path.read_text().replace("first_marker", "second_marker"))
        self.assertEqual(self.cli("tip", "seen", "--tip", tip).stdout.strip(), "seen")
        self.assertEqual({site.path for site in self.ledger().listed_sites(rule_id)}, {self.sources[2]})
        self.assertEqual({cell.path for cell in self.ledger().cells(rule_id)}, {self.sources[2]})

    def test_sync_without_style_branch_keeps_unmerged_judgments_awaiting_merge(self) -> None:
        rule_id = self.rule("read")
        _ = self.cli("set-tip", "--tip", self.initial_tip, "--style-branch", "style/main")
        _ = self.git("checkout", "-qb", "style/main")
        self.write(self.sources[0], "pub fn corrected() {}\n")
        checked = self.commit("Correct style source")
        self.record(rule_id, self.sources[0], checked, "fixed")
        _ = self.git("checkout", "main")
        self.write("README.md", "Unrelated parent change\n")
        synced = self.commit("Advance parent")
        self.set_tip(synced)
        self.assertEqual(self.states(rule_id)[self.sources[0]], "awaiting merge")

    def test_status_refreshes_changed_generator_at_the_same_tip(self) -> None:
        rule_id = self.rule(
            "listed", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
            + "  kind: regex\n  pattern: first_marker\n  surface: whole\n",
        )
        self.write(self.sources[0], "pub fn first_marker() {}\n")
        self.write(self.sources[2], "pub fn second_marker() {}\n")
        tip = self.commit("Add distinct candidate markers")
        self.set_tip(tip)
        self.record(rule_id, self.sources[0], tip)
        ledger = self.ledger()
        self.assertEqual({site.path for site in ledger.listed_sites(rule_id)}, {self.sources[0]})
        rule_path = self.rule_dir / "listed.md"
        _ = rule_path.write_text(rule_path.read_text().replace("first_marker", "second_marker"))

        status = cast(LedgerStatus, json.loads(self.cli("status", "--json").stdout))

        self.assertEqual([(cell["rule"], cell["path"], cell["state"]) for cell in status["cells"]],
                         [(rule_id, self.sources[2], "open")])
        self.assertEqual({site.path for site in ledger.listed_sites(rule_id)}, {self.sources[2]})
        self.assertEqual({cell.path for cell in ledger.cells()}, {self.sources[2]})

    def test_same_tip_refresh_adds_newly_classified_rules_and_removes_legacy_sites(self) -> None:
        rule_id = self.rule("legacy", "mechanism: llm\ncandidates:\n  kind: regex\n  pattern: value\n")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        self.assertEqual(ledger.listed_sites(rule_id), ())
        self.assertEqual(list(ledger.cells()), [])
        _ = self.rule(
            "legacy", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
            + "  kind: regex\n  pattern: value\n  surface: whole\n",
        )

        status = cast(LedgerStatus, json.loads(self.cli("status", "--json").stdout))

        self.assertEqual({cell["path"] for cell in status["cells"]}, set(self.sources))
        self.assertEqual(status["unclassified_rules"], [])
        self.assertEqual({site.path for site in ledger.listed_sites(rule_id)}, set(self.sources))
        _ = self.rule("legacy", "mechanism: llm\ncandidates:\n  kind: regex\n  pattern: value\n")
        self.assertEqual(ledger.listed_sites(rule_id), ())
        self.assertEqual(list(ledger.cells()), [])

    def test_zero_site_markers_survive_repeated_reads_and_refresh_to_new_sites(self) -> None:
        rule_id = self.rule(
            "empty", "tier: B\nfamily: names\ncandidates:\n  kind: regex\n"
            + "  pattern: absent_marker\n  surface: whole\n",
        )
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        for _ in range(2):
            self.assertEqual(ledger.listed_sites(rule_id), ())
            progress, = ledger.rule_counts(style_ledger.WholeRepository())
            self.assertTrue(progress.complete)
        with closing(sqlite3.connect(ledger.database)) as connection:
            markers = cast(list[tuple[str, str, str]], connection.execute(
                "SELECT rule,rule_blob,tip FROM listed_rules",
            ).fetchall())
        self.assertEqual(markers, [(rule_id, self.blob(rule_id), self.initial_tip)])

        rule_path = self.rule_dir / "empty.md"
        _ = rule_path.write_text(rule_path.read_text().replace("absent_marker", "value"))

        self.assertEqual({site.path for site in ledger.listed_sites(rule_id)}, set(self.sources))
        progress, = ledger.rule_counts(style_ledger.WholeRepository())
        self.assertFalse(progress.complete)

    def test_pre_filter_also_reads_non_rust_files_named_by_other_listed_rules(self) -> None:
        _ = self.rule(
            "scripts", "tier: B\nfamily: values\ncandidates:\n  kind: regex\n"
            + "  pattern: cargo test\n  globs: ['*.sh']\n  surface: whole\n",
        )
        words = self.rule("words", "tier: B\nfamily: names\npre_filter: banned\n")
        self.write("check.sh", "cargo test # banned\n")
        self.write("unlisted.md", "banned\n")
        self.set_tip(self.commit("Add non-Rust word hits"))

        self.assertEqual([(site.path, site.line) for site in self.ledger().listed_sites(words)], [("check.sh", 1)])
        self.assertEqual(self.states(words), {"check.sh": "open"})

    def test_version_two_migration_preserves_judgments_and_fills_listed_sites(self) -> None:
        read_rule = self.rule("read")
        listed = self.rule(
            "listed", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
            + "  kind: regex\n  pattern: value\n  surface: whole\n",
        )
        state_file = self.root / "state/sample/ledger.sqlite"
        state_file.parent.mkdir(parents=True)
        with closing(sqlite3.connect(state_file)) as connection:
            _ = connection.executescript(style_ledger.MIGRATIONS[1])
            _ = connection.executescript(style_ledger.MIGRATIONS[2])
            _ = connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (2)")
            _ = connection.execute("INSERT INTO sync VALUES (1, ?, ?)", (self.initial_tip, "refs/heads/style/main"))
            _ = connection.execute(
                'INSERT INTO judgments(rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,verdict_detail,ticket,worker,recorded_at) '
                + 'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (read_rule, self.blob(read_rule), "file", self.git("rev-parse", f"{self.initial_tip}:{self.sources[0]}"),
                 self.sources[0], self.initial_tip, "clean", "", "old-ticket", "worker", "2026-10-16T00:00:00+00:00"),
            )
            connection.commit()

        ledger = self.ledger()

        self.assertEqual({cell.path: cell.state for cell in ledger.cells(read_rule)}, {
            self.sources[0]: "current", **dict.fromkeys(self.sources[1:], "open"),
        })
        self.assertEqual({site.path for site in ledger.listed_sites(listed)}, set(self.sources))
        with closing(sqlite3.connect(state_file)) as connection:
            versions = cast(list[tuple[int]], connection.execute("SELECT version FROM schema_version").fetchall())
            sync = cast(list[tuple[str, str]], connection.execute("SELECT tip,style_branch FROM sync").fetchall())
        self.assertEqual(versions, [(max(style_ledger.MIGRATIONS),)])
        self.assertEqual(sync, [(self.initial_tip, "refs/heads/style/main")])

    def test_file_judgment_becomes_stale_only_for_changed_committed_file(self) -> None:
        rule_id = self.rule("read")
        self.set_tip(self.initial_tip)
        for path in self.sources:
            self.record(rule_id, path, self.initial_tip)
        self.assertEqual(self.states(rule_id), dict.fromkeys(self.sources, "current"))
        ledger = self.ledger()
        progress, = ledger.rule_counts(style_ledger.WholeRepository())
        self.assertTrue(progress.complete)
        self.assertEqual((progress.current, progress.total), (4, 4))

        self.write(self.sources[0], "pub fn value() -> u32 { 2 }\n")
        tip = self.commit("Change alpha source")
        self.set_tip(tip)

        self.assertEqual(self.states(rule_id), {**dict.fromkeys(self.sources, "current"), self.sources[0]: "stale"})
        self.record(rule_id, self.sources[0], tip)
        self.assertEqual(self.states(rule_id), dict.fromkeys(self.sources, "current"))

    def test_crate_scope_stales_sibling_files_but_not_the_other_crate(self) -> None:
        rule_id = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        self.set_tip(self.initial_tip)
        for path in self.sources:
            self.record(rule_id, path, self.initial_tip)
        self.write(self.sources[0], "pub fn value() -> u32 { 2 }\n")
        self.set_tip(self.commit("Change one alpha file"))

        self.assertEqual(self.states(rule_id), {
            self.sources[0]: "stale", self.sources[1]: "stale",
            self.sources[2]: "current", self.sources[3]: "current",
        })

    def test_manifest_scope_ignores_source_changes_and_tracks_every_workspace_manifest(self) -> None:
        rule_id = self.rule("manifests", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        self.set_tip(self.initial_tip)
        for crate in ("crates/alpha", "crates/beta"):
            self.record(rule_id, crate, self.initial_tip)
        self.write(self.sources[0], "pub fn value() -> u32 { 3 }\n")
        self.set_tip(self.commit("Change source only"))
        self.assertEqual(self.states(rule_id), {"crates/alpha": "current", "crates/beta": "current"})

        manifest = self.repo / "crates" / "beta" / "Cargo.toml"
        _ = manifest.write_text(manifest.read_text() + '\n[features]\nextra = []\n')
        self.set_tip(self.commit("Change beta manifest"))
        self.assertEqual(self.states(rule_id), {"crates/alpha": "stale", "crates/beta": "stale"})

    def test_record_fingerprints_git_objects_even_with_dirty_working_files(self) -> None:
        rule_id = self.rule("read")
        self.set_tip(self.initial_tip)
        self.write(self.sources[0], "pub fn uncommitted() {}\n")

        self.record(rule_id, self.sources[0], self.initial_tip)

        self.assertEqual(self.states(rule_id)[self.sources[0]], "current")
        self.set_tip(self.commit("Commit previously dirty file"))
        self.assertEqual(self.states(rule_id)[self.sources[0]], "stale")

    def test_crate_and_manifest_fingerprints_ignore_dirty_working_inputs(self) -> None:
        crate_rule = self.rule("crate", "tier: C\nfamily: types\ninput_scope: crate\n")
        manifest_rule = self.rule("manifest", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        self.set_tip(self.initial_tip)
        self.write(self.sources[0], "pub fn uncommitted() {}\n")
        manifest = self.repo / "crates" / "beta" / "Cargo.toml"
        _ = manifest.write_text(manifest.read_text() + '\n[features]\nextra = []\n')

        self.record(crate_rule, self.sources[0], self.initial_tip)
        self.record(manifest_rule, "crates/alpha", self.initial_tip)

        self.assertEqual(self.states(crate_rule)[self.sources[0]], "current")
        self.assertEqual(self.states(manifest_rule)["crates/alpha"], "current")
        self.set_tip(self.commit("Commit changed crate and manifest"))
        self.assertEqual(self.states(crate_rule)[self.sources[0]], "stale")
        self.assertEqual(self.states(manifest_rule)["crates/alpha"], "stale")

    def test_rustfmt_ignored_files_are_excluded_and_unowned_sources_use_root_crate(self) -> None:
        rule_id = self.rule("read")
        self.write("rustfmt.toml", 'ignore = ["crates/alpha/src/other.rs"]\n')
        self.write("tools/check.rs", "fn main() {}\n")
        self.set_tip(self.commit("Add ignored source and standalone tool"))

        cells = self.cells(rule_id)

        self.assertEqual({cell.path for cell in cells}, {
            self.sources[0], self.sources[2], self.sources[3], "tools/check.rs",
        })
        self.assertEqual({cell.crate for cell in cells if cell.path == "tools/check.rs"}, {"."})

    def test_member_structure_rule_has_only_its_member_files(self) -> None:
        local_dir = self.repo / "docs" / "alpha" / "style"
        local_dir.mkdir(parents=True)
        _ = (local_dir / "structure.md").write_text("---\ntier: D\nfamily: modules\n---\n# Structure\n")
        local_id = "local:docs/alpha/style/structure.md"
        self.set_tip(self.initial_tip)

        self.assertEqual(self.states(local_id), dict.fromkeys(self.sources[:2], "open"))
        for path in self.sources[:2]:
            self.record(local_id, path, self.initial_tip)
        self.assertEqual(self.states(local_id), dict.fromkeys(self.sources[:2], "current"))

    def test_rule_edit_stales_all_its_cells_and_old_supplied_blob_cannot_refresh_them(self) -> None:
        rule_id = self.rule("read")
        old_blob = self.blob(rule_id)
        self.set_tip(self.initial_tip)
        for path in self.sources:
            self.record(rule_id, path, self.initial_tip, rule_blob=old_blob)
        path = self.rule_dir / "read.md"
        _ = path.write_text(path.read_text() + "Additional rule requirement\n")

        self.assertEqual(self.states(rule_id), dict.fromkeys(self.sources, "stale"))
        refused = self.cli("record", "--rule", rule_id, "--path", self.sources[0], "--commit", self.initial_tip,
                           "--rule-blob", old_blob, "--verdict", "clean", "--ticket", "27001", "--worker", "test", success=False)
        self.assertIn("rule body changed", refused.stderr)
        self.assertEqual(self.states(rule_id)[self.sources[0]], "stale")
        self.record(rule_id, self.sources[0], self.initial_tip)
        self.assertEqual(self.states(rule_id)[self.sources[0]], "current")

    def test_exception_held_and_waived_expire_when_their_input_changes(self) -> None:
        rule_id = self.rule("read")
        self.set_tip(self.initial_tip)
        _ = self.ledger().hold(rule_id, self.sources[1], 1, "Required rename", "rename", "value", "amount", self.blob(rule_id), "outside")
        for path, verdict in zip(self.sources, ("exception", "held", "waived")):
            self.record(rule_id, path, self.initial_tip, verdict, detail="Reviewed decision")
        self.assertEqual(self.states(rule_id), {
            **dict.fromkeys(self.sources[:3], "current"), self.sources[3]: "open",
        })
        for path in self.sources[:3]:
            self.write(path, "pub fn changed() {}\n")
        self.set_tip(self.commit("Change reviewed inputs"))
        self.assertEqual(self.states(rule_id), {
            **dict.fromkeys(self.sources[:3], "stale"), self.sources[3]: "open",
        })

    def test_style_branch_judgment_awaits_merge_then_becomes_current(self) -> None:
        rule_id = self.rule("read")
        _ = self.cli("set-tip", "--tip", self.initial_tip, "--style-branch", "style/main")
        _ = self.git("checkout", "-q", "-b", "style/main")
        self.write(self.sources[0], "pub fn corrected() {}\n")
        style_tip = self.commit("Correct source on style branch")
        self.record(rule_id, self.sources[0], style_tip, "fixed", detail=style_tip)

        self.assertEqual(self.states(rule_id)[self.sources[0]], "awaiting merge")

        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "--ff-only", "style/main")
        self.set_tip(style_tip)
        self.assertEqual(self.states(rule_id)[self.sources[0]], "current")

    def test_pending_judgment_expires_when_style_branch_inputs_change_again(self) -> None:
        rule_id = self.rule("read")
        _ = self.cli("set-tip", "--tip", self.initial_tip, "--style-branch", "style/main")
        _ = self.git("checkout", "-q", "-b", "style/main")
        self.write(self.sources[0], "pub fn corrected() {}\n")
        checked_tip = self.commit("Correct source on style branch")
        self.record(rule_id, self.sources[0], checked_tip, "fixed", detail=checked_tip)
        self.assertEqual(self.states(rule_id)[self.sources[0]], "awaiting merge")

        self.write(self.sources[0], "pub fn subsequently_changed() {}\n")
        _ = self.commit("Change checked source again")

        self.assertEqual(self.states(rule_id)[self.sources[0]], "stale")

    def test_pending_judgment_uses_explicit_style_branch_instead_of_worker_ref(self) -> None:
        rule_id = self.rule("read")
        _ = self.git("checkout", "-q", "-b", "style/main")
        _ = self.cli("set-tip", "--tip", self.initial_tip, "--style-branch", "style/main")
        self.write(self.sources[0], "pub fn corrected() {}\n")
        checked = self.commit("Correct source")
        _ = self.git("branch", "worker", checked)
        self.write(self.sources[0], "pub fn changed_again() {}\n")
        advanced = self.commit("Advance style branch")
        self.record(rule_id, self.sources[0], checked, "fixed")

        self.assertEqual(self.states(rule_id)[self.sources[0]], "stale")
        self.record(rule_id, self.sources[0], advanced, "fixed")
        self.assertEqual(self.states(rule_id)[self.sources[0]], "awaiting merge")

    def test_unmerged_judgment_without_configured_style_branch_is_stale(self) -> None:
        rule_id = self.rule("read")
        self.set_tip(self.initial_tip)
        _ = self.git("checkout", "-q", "-b", "style/main")
        self.write(self.sources[0], "pub fn corrected() {}\n")
        checked = self.commit("Correct source")
        self.record(rule_id, self.sources[0], checked)

        self.assertEqual(self.states(rule_id)[self.sources[0]], "stale")

    def test_implicit_dependency_member_has_its_own_crate_and_fingerprint(self) -> None:
        rule_id = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        manifest = self.repo / "crates/alpha/Cargo.toml"
        _ = manifest.write_text(manifest.read_text() + '\n[dependencies]\nhelper = { path = "../helper" }\n')
        self.write("crates/helper/Cargo.toml", '[package]\nname = "helper"\nversion = "0.1.0"\n')
        source = "crates/helper/src/lib.rs"
        self.write(source, "pub fn helper() {}\n")
        tip = self.commit("Add implicit member")
        self.set_tip(tip)
        self.record(rule_id, source, tip)

        self.assertEqual({cell.crate for cell in self.cells(rule_id) if cell.path == source}, {"crates/helper"})
        self.write(self.sources[0], "pub fn changed() {}\n")
        self.set_tip(self.commit("Change another member"))
        self.assertEqual(self.states(rule_id)[source], "current")

    def test_record_at_head_resolves_new_commit_on_an_open_ledger(self) -> None:
        rule_id = self.rule("read")
        ledger = self.ledger()
        blob = self.blob(rule_id)
        ledger.set_tip("HEAD")
        ledger.record(rule_id, self.sources[0], "HEAD", blob, "clean")
        self.write(self.sources[0], "pub fn changed() {}\n")
        _ = self.commit("Move HEAD")
        ledger.set_tip("HEAD")
        ledger.record(rule_id, self.sources[0], "HEAD", blob, "clean")

        self.assertEqual({cell.state for cell in ledger.cells(rule_id) if cell.path == self.sources[0]}, {"current"})

    def test_rerecording_older_ticket_selects_its_newest_verdict(self) -> None:
        rule_id = self.rule("read")
        self.set_tip(self.initial_tip)
        _ = self.hold_finding(rule_id, 1, ticket="A")
        self.record(rule_id, self.sources[0], self.initial_tip, "held", ticket="A")
        self.record(rule_id, self.sources[0], self.initial_tip, "exception", ticket="B", detail="Reviewed exception")
        self.record(rule_id, self.sources[0], self.initial_tip, "held", ticket="A")

        row = next(line.split("\t") for line in self.cli("status").stdout.splitlines() if line.startswith(rule_id + "\t"))
        self.assertEqual(row[5], "1")

    def test_manifest_cells_ignore_vendored_excluded_and_fixture_manifests(self) -> None:
        rule_id = self.rule("manifests", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        self.write("Cargo.toml", '[workspace]\nmembers = ["crates/*"]\nexclude = ["crates/excluded"]\n')
        paths = ("vendor/library/Cargo.toml", "crates/excluded/Cargo.toml", "fixtures/example/Cargo.toml")
        for path in paths:
            self.write(path, '[package]\nname = "outside"\nversion = "0.1.0"\n')
        tip = self.commit("Add manifests outside workspace")
        self.set_tip(tip)
        self.record(rule_id, "crates/alpha", tip)
        for path in paths:
            with self.subTest(manifest=path):
                self.write(path, '[package]\nname = "outside"\nversion = "0.2.0"\n')
                self.set_tip(self.commit("Change unrelated manifest"))
                self.assertEqual(self.states(rule_id)["crates/alpha"], "current")

    def test_root_crate_fingerprint_excludes_member_files(self) -> None:
        rule_id = self.rule("read", "tier: C\nfamily: types\ninput_scope: crate\n")
        manifest = self.repo / "Cargo.toml"
        _ = manifest.write_text('[package]\nname = "root"\nversion = "0.1.0"\n' + manifest.read_text())
        self.write("src/lib.rs", "pub fn root() {}\n")
        tip = self.commit("Add root package")
        self.set_tip(tip)
        self.record(rule_id, "src/lib.rs", tip)
        self.write(self.sources[0], "pub fn changed_member() {}\n")
        self.set_tip(self.commit("Change member source"))

        self.assertEqual(self.states(rule_id)["src/lib.rs"], "current")
        self.write("src/lib.rs", "pub fn changed_root() {}\n")
        self.set_tip(self.commit("Change root source"))
        self.assertEqual(self.states(rule_id)["src/lib.rs"], "stale")

    def test_repeated_record_and_set_tip_preserve_coverage_after_reopening(self) -> None:
        rule_id = self.rule("read")
        for _ in range(2):
            self.set_tip(self.initial_tip)
            self.record(rule_id, self.sources[0], self.initial_tip, ticket="unit-repeat")
        status = cast(LedgerStatus, json.loads(self.cli("status", "--json").stdout))

        self.assertEqual(len(status["cells"]), len(self.sources))
        self.assertEqual(status["unclassified_rules"], [])
        self.assertEqual(self.states(rule_id), {
            self.sources[0]: "current", **dict.fromkeys(self.sources[1:], "open"),
        })
        state_file = self.root / "state" / "sample" / "ledger.sqlite"
        self.assertTrue(state_file.is_file())
        with closing(sqlite3.connect(state_file)) as connection:
            rows = cast(list[tuple[int]], connection.execute("SELECT COUNT(*) FROM judgments").fetchall())
        self.assertEqual(rows, [(1,)])

    def test_migration_preserves_judgments_and_requires_an_explicit_style_branch(self) -> None:
        rule_id = self.rule("read")
        blob = self.blob(rule_id)
        _ = self.git("checkout", "-q", "-b", "style/main")
        self.write(self.sources[0], "pub fn corrected() {}\n")
        checked = self.commit("Correct source")
        state_file = self.root / "state/sample/ledger.sqlite"
        state_file.parent.mkdir(parents=True)
        with closing(sqlite3.connect(state_file)) as connection:
            _ = connection.executescript(style_ledger.MIGRATIONS[1])
            _ = connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (1)")
            _ = connection.execute("INSERT INTO sync VALUES (1, ?)", (self.initial_tip,))
            _ = connection.execute(
                'INSERT INTO judgments(rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,verdict_detail,ticket,worker,recorded_at,branch) '
                + 'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (rule_id, blob, "file", self.git("rev-parse", f"{checked}:{self.sources[0]}"), self.sources[0], checked,
                 "fixed", checked, "old-ticket", "worker", "2026-10-16T00:00:00+00:00", "refs/heads/style/main"),
            )
            connection.commit()

        ledger = self.ledger()

        self.assertEqual({cell.state for cell in ledger.cells(rule_id) if cell.path == self.sources[0]}, {"stale"})
        ledger.set_tip(self.initial_tip, style_branch="style/main")
        self.assertEqual({cell.state for cell in ledger.cells(rule_id) if cell.path == self.sources[0]}, {"awaiting merge"})
        ledger.set_tip(checked)
        self.assertEqual({cell.state for cell in ledger.cells(rule_id) if cell.path == self.sources[0]}, {"current"})

    def test_lint_records_hash_tool_configuration_and_replace_repeated_runs(self) -> None:
        rule_id = self.rule("lint", "tier: A\nmechanism: clippy\n")
        self.set_tip(self.initial_tip)
        self.lint(self.initial_tip, "clippy", True, {})
        state_file = self.root / "state" / "sample" / "ledger.sqlite"
        with closing(sqlite3.connect(state_file)) as connection:
            initial = cast(list[tuple[str]], connection.execute(
                "SELECT config_hash FROM lint_runs WHERE tool = 'clippy'",
            ).fetchall())
        for relative, content in (
            ("clippy.toml", 'disallowed-names = ["placeholder"]\n'),
            ("Cargo.toml", '[workspace]\nmembers = ["crates/alpha", "crates/beta"]\n'
             + '[workspace.lints.clippy]\nall = "warn"\n'),
        ):
            with self.subTest(config=relative):
                self.write(relative, content)
                tip = self.commit("Change lint configuration")
                self.set_tip(tip)
                self.assertEqual(self.states(rule_id), dict.fromkeys(self.sources, "stale"))
                self.lint(tip, "clippy", True, {})
                self.lint(tip, "clippy", True, {})
                with closing(sqlite3.connect(state_file)) as connection:
                    runs = cast(list[tuple[str, str]], connection.execute(
                        "SELECT tip, config_hash FROM lint_runs WHERE tool = 'clippy' ORDER BY id",
                    ).fetchall())
                matching = [config_hash for run_tip, config_hash in runs if run_tip == tip]
                self.assertEqual(len(matching), 1)
                self.assertNotEqual(matching[0], initial[-1][0])
                initial = [(matching[0],)]
                self.assertEqual(self.states(rule_id), dict.fromkeys(self.sources, "current"))

    def test_tier_a_requires_success_and_uses_only_its_own_tools_diagnostics(self) -> None:
        rule_id = self.rule("lint", "tier: A\nmechanism: clippy\n")
        self.set_tip(self.initial_tip)
        self.assertEqual(self.states(rule_id), dict.fromkeys(self.sources, "open"))
        self.lint(self.initial_tip, "mend", True, {})
        self.assertEqual(self.states(rule_id), dict.fromkeys(self.sources, "open"))
        self.lint(self.initial_tip, "clippy", False, {})
        self.assertEqual(self.states(rule_id), dict.fromkeys(self.sources, "stale"))
        self.lint(self.initial_tip, "clippy", True, {self.sources[0]: 1})
        self.assertEqual(self.states(rule_id), {
            self.sources[0]: "stale", **dict.fromkeys(self.sources[1:], "current"),
        })
        self.lint(self.initial_tip, "clippy", True, {})
        self.assertEqual(self.states(rule_id), dict.fromkeys(self.sources, "current"))
        self.lint(self.initial_tip, "clippy", False, {})
        self.assertEqual(self.states(rule_id), dict.fromkeys(self.sources, "stale"))

    def test_lint_run_matches_tree_across_empty_commits_and_expires_on_source_change(self) -> None:
        rule_id = self.rule("format", "tier: A\nmechanism: rustfmt\n")
        self.set_tip(self.initial_tip)
        self.lint(self.initial_tip, "rustfmt", True, {})
        _ = self.git("commit", "--allow-empty", "-q", "-m", "Same tree")
        self.set_tip(self.git("rev-parse", "HEAD"))
        self.assertEqual(self.states(rule_id), dict.fromkeys(self.sources, "current"))

        self.write(self.sources[0], "pub fn reformatted() {}\n")
        self.set_tip(self.commit("Change linted tree"))
        self.assertEqual(self.states(rule_id), dict.fromkeys(self.sources, "stale"))

    def test_all_legacy_catalog_has_no_cells_or_done_rules_and_names_the_action(self) -> None:
        legacy = self.rule("old", "mechanism: llm\ncandidates:\n  kind: regex\n  pattern: word\n")
        tool = self.rule("old-tool", "mechanism: clippy\n")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()

        self.assertEqual(list(ledger.cells()), [])
        self.assertEqual(list(ledger.rule_counts(style_ledger.WholeRepository())), [])
        self.assertEqual(set(ledger.unclassified_rules()), {legacy, tool})
        self.assertIn("unclassified: 2 rules — pull nate_style", self.cli("status").stdout)
        status = cast(LedgerStatus, json.loads(self.cli("status", "--json").stdout))
        self.assertEqual(status["cells"], [])
        self.assertEqual(set(status["unclassified_rules"]), {legacy, tool})
        refusal = self.cli(
            "record", "--rule", legacy, "--path", self.sources[0], "--commit", self.initial_tip,
            "--rule-blob", self.blob(legacy), "--verdict", "clean", "--ticket", "27001",
            "--worker", "test-worker", success=False,
        )
        self.assertEqual(refusal.returncode, 2)
        self.assertIn(legacy, refusal.stderr)
        self.assertEqual(len(refusal.stderr.splitlines()), 1)

    def test_mixed_catalog_does_not_turn_legacy_rules_into_current_or_done(self) -> None:
        legacy = self.rule("old", "mechanism: llm\n")
        classified = self.rule("read")
        self.set_tip(self.initial_tip)
        for path in self.sources:
            self.record(classified, path, self.initial_tip)
        ledger = self.ledger()

        self.assertEqual({cell.rule for cell in ledger.cells()}, {classified})
        self.assertEqual(ledger.unclassified_rules(), (legacy,))
        progress, = ledger.rule_counts(style_ledger.WholeRepository())
        self.assertEqual(progress.rule_id, classified)
        self.assertTrue(progress.complete)
        self.assertIn("unclassified: 1 rules — pull nate_style", self.cli("status").stdout)

    def test_same_stem_global_and_member_rules_have_independent_cells_and_record_reach(self) -> None:
        global_id = self.rule("shared")
        local_dir = self.repo / "docs" / "alpha" / "style"
        local_dir.mkdir(parents=True)
        _ = (local_dir / "shared.md").write_text("---\ntier: C\nfamily: names\ninput_scope: file\n---\n# Local\n")
        local_id = "local:docs/alpha/style/shared.md"
        self.set_tip(self.initial_tip)

        self.assertEqual(self.states(global_id), dict.fromkeys(self.sources, "open"))
        self.assertEqual(self.states(local_id), dict.fromkeys(self.sources[:2], "open"))
        self.record(local_id, self.sources[0], self.initial_tip)
        self.assertEqual(self.states(global_id), dict.fromkeys(self.sources, "open"))
        self.assertEqual(self.states(local_id)[self.sources[0]], "current")
        for invalid_id, path in ((local_id, self.sources[2]), ("shared", self.sources[0]), ("global:rust/absent.md", self.sources[0])):
            with self.subTest(rule=invalid_id, path=path):
                refusal = self.cli(
                    "record", "--rule", invalid_id, "--path", path, "--commit", self.initial_tip,
                    "--rule-blob", self.blob(local_id), "--verdict", "clean", "--ticket", "27001",
                    "--worker", "test-worker", success=False,
                )
                self.assertEqual(refusal.returncode, 2)
                self.assertIn(invalid_id, refusal.stderr)
                self.assertEqual(len(refusal.stderr.splitlines()), 1)
        filtered = cast(LedgerStatus, json.loads(self.cli(
            "status", "--rule", local_id, "--crate", "crates/alpha", "--json",
        ).stdout))
        self.assertEqual({(cell["rule"], cell["path"]) for cell in filtered["cells"]}, {
            (local_id, path) for path in self.sources[:2]
        })

    def test_checkpoint_restamps_own_family_verdicts_after_only_ticket_edits(self) -> None:
        rule = self.rule("read")
        path = self.sources[0]
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        ledger.ticket_assign("1", "main")
        self.assertEqual(ledger.ticket_base("1"), self.initial_tip)
        self.record(rule, path, self.initial_tip, "fixed", ticket="1")
        self.record(rule, path, self.initial_tip, ticket="another-ticket")
        self.write(path, "pub fn renamed() -> u32 { 1 }\n")
        _ = self.commit("Ticket renames the function")
        self.write(path, "pub fn renamed() -> u32 { 2 }\n")
        checkpoint = self.commit("Ticket checkpoint")

        ledger.ticket_checkpoint("1", checkpoint)
        _ = ledger.ticket_merge("1")
        ledger.set_tip(checkpoint, "main")
        self.assertEqual(self.states(rule)[path], "current")
        with closing(sqlite3.connect(ledger.database)) as connection:
            rows = cast(list[tuple[str, str]], connection.execute(
                'SELECT "commit",verdict FROM judgments WHERE ticket=? ORDER BY id', ("1",)).fetchall())
            other_commits = cast(list[tuple[str]], connection.execute(
                'SELECT "commit" FROM judgments WHERE ticket=?', ("another-ticket",)).fetchall())
        self.assertEqual(rows, [(self.initial_tip, "fixed"), (checkpoint, "fixed")])
        self.assertEqual(other_commits, [(self.initial_tip,)])


    def test_checkpoint_starts_again_when_its_judgments_change_before_the_lock(self) -> None:
        ledger, checkpoint, load = self.judge_while_loading_rules(1)
        ledger.ticket_checkpoint("1", checkpoint)
        self.assertEqual(load.call_count, 2)
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names"))[0]["checkpoint"], checkpoint)
        self.assertEqual({judgment.commit for judgment in ledger.latest_ticket_judgments("1")}, {checkpoint})

    def test_checkpoint_refuses_after_its_judgments_change_on_every_attempt(self) -> None:
        ledger, checkpoint, load = self.judge_while_loading_rules(5)
        configuration = self.root / "config/style_ledger.conf"
        with mock.patch.dict(os.environ, config_environment(configuration.parent)):
            for limit in (3, 2):
                with self.subTest(limit=limit):
                    _ = write_config_fixture(configuration, f"# whole: 1..\nwrite.lock_attempts={limit}\n")
                    load.reset_mock()
                    with self.assertRaisesRegex(style_ledger.ChangedBeforeLock,
                                                "1: the ticket changed while it became checkpointed; rerun"):
                        ledger.ticket_checkpoint("1", checkpoint)
                    self.assertEqual(load.call_count, limit)
                    self.assertEqual(ledger.ticket_open(ticket_owner_id("names"))[0]["state"], "assigned")

    def test_checkpoint_refuses_when_the_write_attempt_limit_is_unusable(self) -> None:
        ledger, checkpoint, load = self.judge_while_loading_rules(0)
        configuration = self.root / "config/style_ledger.conf"
        _ = write_config_fixture(configuration, "# whole: 1..\nwrite.lock_attempts=0\n")
        with (mock.patch.dict(os.environ, config_environment(configuration.parent)),
              self.assertRaisesRegex(style_ledger.LedgerError, r"write\.lock_attempts.*no usable committed value")):
            ledger.ticket_checkpoint("1", checkpoint)
        load.assert_not_called()
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names"))[0]["state"], "assigned")

    def test_checkpoint_keeps_verdicts_stale_when_an_outside_commit_changed_the_path(self) -> None:
        rule = self.rule("read")
        path = self.sources[0]
        self.record(rule, path, self.initial_tip, ticket="1")
        self.write(path, "pub fn outside_change() {}\n")
        base = self.commit("Outside edit before ticket starts")
        ledger = self.ledger()
        ledger.set_tip(base, "main")
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        ledger.ticket_assign("1", "main")
        self.assertEqual(ledger.ticket_base("1"), base)
        self.write(path, "pub fn ticket_change() {}\n")
        checkpoint = self.commit("Ticket checkpoint")

        ledger.ticket_checkpoint("1", checkpoint)
        _ = ledger.ticket_merge("1")
        ledger.set_tip(checkpoint, "main")
        self.assertEqual(self.states(rule)[path], "stale")

    def test_checkpoint_does_not_restamp_a_path_changed_on_a_merged_outside_branch(self) -> None:
        rule = self.rule("read")
        path = self.sources[0]
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        ledger.ticket_assign("1", "main")
        self.assertEqual(ledger.ticket_base("1"), self.initial_tip)
        self.record(rule, path, self.initial_tip, ticket="1")
        _ = self.git("checkout", "-q", "-b", "outside")
        self.write(path, "pub fn outside_change() {}\n")
        _ = self.commit("Outside branch edit")
        _ = self.git("checkout", "-q", "main")
        self.write("README.md", "Ticket work\n")
        _ = self.commit("Ticket work")
        _ = self.git("merge", "--no-ff", "-q", "outside", "-m", "Bring in outside work")
        checkpoint = self.git("rev-parse", "HEAD")
        ledger.ticket_checkpoint("1", checkpoint)
        ledger.set_tip(checkpoint, "main")
        self.assertEqual(self.states(rule)[path], "stale")

    def test_removed_cell_keeps_the_deleting_commit_and_closes_the_cell_without_a_verdict_on_code(self) -> None:
        ledger, rule, _ = self.removed_ticket()
        kept, removed = self.sources[:2]
        self.record(rule, kept, self.initial_tip, ticket="1")
        self.record(rule, removed, self.initial_tip, ticket="22001")
        (self.repo / removed).unlink()
        deleting = self.commit("Ticket deletes the file")
        self.write("README.md", "Ticket work after the delete\n")
        checkpoint = self.commit("Ticket checkpoint")
        self.assertEqual(ledger.unjudged_ticket_cells("1", "HEAD", self.in_worktree), (style_ledger.UnjudgedTicketCell(rule, removed),))

        self.record_removed(ledger, rule, removed, checkpoint)

        state = f"removed by ticket 1 at {deleting[:7]}"
        expected = style_ledger.RemovedCell(rule=rule, path=removed, commit=deleting, state=state)
        opened = cast(dict[str, object], json.loads(self.cli("ticket", "open", "--unit", "names").stdout))
        self.assertEqual(opened["removed"], [dict(expected)])
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names"))[0]["removed"], (expected,))
        self.assertIn(f"{rule} {removed}: {state}",
                      coverage_report.ticket_line(ledger.ticket_open(ticket_owner_id("names"))[0], "names").splitlines())
        self.assertEqual(ledger.unjudged_ticket_cells("1", "HEAD", self.in_worktree), ())

        ledger.ticket_checkpoint("1", checkpoint)
        _ = ledger.ticket_merge("1")
        ledger.set_tip(checkpoint, "main")
        # The restamp carries the kept verdict to the checkpoint and leaves the removed row at its deleting commit.
        self.assertEqual(self.cell_rows(ledger, removed), [(self.initial_tip, "clean"), (deleting, "removed")])
        self.assertEqual(self.cell_rows(ledger, kept), [(self.initial_tip, "clean"), (checkpoint, "clean")])
        self.assertEqual(self.states(rule), {kept: "current", self.sources[2]: "open", self.sources[3]: "open"})

        # A file at the same path later is a new cell: the verdict of the file before the delete does not judge it.
        self.write(removed, "pub fn value() -> u32 { 1 }\n")
        ledger.set_tip(self.commit("Bring the file back"), "main")
        self.assertEqual(self.states(rule)[removed], "open")

    def test_checkpoint_names_a_cell_neither_recorded_nor_removed(self) -> None:
        ledger, rule, _ = self.removed_ticket()
        for path in self.sources[:2]:
            (self.repo / path).unlink()
        checkpoint = self.commit("Ticket deletes both files")
        self.record_removed(ledger, rule, self.sources[0], checkpoint)
        # The style branch holds the delete and the synced tip does not, so the cell awaits merge; it is not current.
        self.assertEqual({path: self.states(rule)[path] for path in self.sources[:2]},
                         {self.sources[0]: "awaiting merge", self.sources[1]: "open"})
        counts = next(row for row in ledger.rule_counts(style_ledger.WholeRepository()) if row.rule_id == rule)
        self.assertEqual((counts.current, counts.awaiting_merge, counts.held), (0, 1, 0))
        refused = self.cli("ticket", "checkpoint", "--id", "1", "--commit", checkpoint, success=False)
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertEqual(refused.stderr.strip(), f"style_ledger: 1: unjudged cells: {rule} {self.sources[1]}")
        self.record_removed(ledger, rule, self.sources[1], checkpoint)
        ledger.ticket_checkpoint("1", checkpoint)
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names"))[0]["state"], "checkpointed")

    def test_a_verdict_recorded_after_a_removal_on_an_older_commit_does_not_judge_the_file_brought_back(self) -> None:
        ledger, rule, _ = self.removed_ticket()
        path = self.sources[1]
        original = (self.repo / path).read_text()
        (self.repo / path).unlink()
        deleting = self.commit("Ticket deletes the file")
        self.record_removed(ledger, rule, path, deleting)
        # The late verdict judges the file before the delete; the order of recording does not move the removal.
        self.record(rule, path, self.initial_tip, ticket="22001")
        self.write(path, original)
        ledger.set_tip(self.commit("Bring the same file back"), "main")
        self.assertEqual(self.states(rule)[path], "open")

    def test_removed_keeps_the_deleting_commit_and_not_a_later_merge_of_other_work(self) -> None:
        ledger, rule, base = self.removed_ticket()
        path = self.sources[1]
        (self.repo / path).unlink()
        deleting = self.commit("Ticket deletes the file")
        _ = self.git("checkout", "-q", "-b", "side", base)
        self.write("README.md", "Side work\n")
        _ = self.commit("Side work keeps the file")
        _ = self.git("checkout", "-q", "main")
        # The merge differs from its second parent at the path, but its diff against its first parent deletes nothing.
        _ = self.git("merge", "--no-ff", "-q", "side", "-m", "Bring in side work")
        self.record_removed(ledger, rule, path, "HEAD")
        self.assertEqual(self.cell_rows(ledger, path), [(deleting, "removed")])

    def test_removed_records_an_own_delete_of_a_file_that_merged_in_work_edited_and_prints_its_line(self) -> None:
        ledger, rule, base = self.removed_ticket()
        path = self.sources[1]
        _ = self.git("checkout", "-q", "-b", "outside", base)
        self.write(path, "pub fn edited_outside() {}\n")
        _ = self.commit("Outside work edits the file")
        _ = self.git("checkout", "-q", "main")
        # The normal sync: a first-parent merge brings the outside edit onto the ticket branch.
        _ = self.git("merge", "--no-ff", "-q", "outside", "-m", "Bring in outside work")
        (self.repo / path).unlink()
        deleting = self.commit("Ticket deletes the file")
        recorded = self.cli("record", "--rule", rule, "--path", path, "--commit", "HEAD", "--rule-blob", self.blob(rule),
                            "--verdict", "removed", "--ticket", "1", "--worker", "test-worker")
        self.assertEqual(recorded.stdout, f"{rule} {path}: removed by ticket 1 at {deleting[:7]}\n")
        self.assertEqual(self.cell_rows(ledger, path), [(deleting, "removed")])

    def test_checkpoint_names_a_removed_cell_whose_file_is_back(self) -> None:
        ledger, rule, _ = self.removed_ticket()
        kept, path = self.sources[:2]
        self.record(rule, kept, self.initial_tip, ticket="1")
        original = (self.repo / path).read_text()
        (self.repo / path).unlink()
        deleting = self.commit("Ticket deletes the file")
        self.record_removed(ledger, rule, path, deleting)
        self.write(path, original)
        restored = self.commit("Ticket brings the file back")
        self.assertEqual(ledger.unjudged_ticket_cells("1", "HEAD", self.in_worktree), (style_ledger.UnjudgedTicketCell(rule, path),))
        with self.assertRaisesRegex(style_ledger.LedgerError, f"^1: unjudged cells: {re.escape(rule)} {re.escape(path)}$"):
            ledger.ticket_checkpoint("1", restored)
        self.record(rule, path, restored, ticket="1")
        ledger.ticket_checkpoint("1", restored)
        self.assertEqual(ledger.ticket_open(ticket_owner_id("names"))[0]["state"], "checkpointed")

    def test_checkpoint_does_not_count_a_verdict_of_the_ticket_on_a_commit_before_its_removal(self) -> None:
        ledger, rule, _ = self.removed_ticket()
        kept, path = self.sources[:2]
        self.record(rule, kept, self.initial_tip, ticket="1")
        original = (self.repo / path).read_text()
        (self.repo / path).unlink()
        deleting = self.commit("Ticket deletes the file")
        self.record_removed(ledger, rule, path, deleting)
        # The ticket's newest row judges the file before the delete, so coverage reads the file brought back as open.
        self.record(rule, path, self.initial_tip, ticket="1")
        self.write(path, original)
        restored = self.commit("Ticket brings the file back")
        ledger.set_tip(restored, "main")
        self.assertEqual(self.states(rule)[path], "open")
        with self.assertRaisesRegex(style_ledger.LedgerError, f"^1: unjudged cells: {re.escape(rule)} {re.escape(path)}$"):
            ledger.ticket_checkpoint("1", restored)

    def test_checkpoint_counts_a_removal_by_another_ticket(self) -> None:
        ledger, rule, path, restored = self.removed_by_another_ticket()
        ledger.set_tip(restored, "main")
        self.assertEqual(self.states(rule)[path], "open")
        with self.assertRaisesRegex(style_ledger.LedgerError, f"^1: unjudged cells: {re.escape(rule)} {re.escape(path)}$"):
            ledger.ticket_checkpoint("1", restored)

    def test_restamp_does_not_carry_a_verdict_across_a_removal_by_another_ticket(self) -> None:
        ledger, rule, path, restored = self.removed_by_another_ticket()
        self.record(rule, path, restored, ticket="1")
        # The ticket's newest row judges the file before the other ticket's delete.
        self.record(rule, path, self.initial_tip, ticket="1")
        self.write(path, "fn edited() {}\n")
        checkpoint = self.commit("Ticket edits the file brought back")
        ledger.ticket_checkpoint("1", checkpoint)
        ledger.set_tip(checkpoint, "main")
        self.assertEqual(self.states(rule)[path], "stale")

    def test_restamp_rechecks_a_removal_recorded_before_the_write_lock(self) -> None:
        ledger, rule, _ = self.removed_ticket()
        kept, path = self.sources[:2]
        self.record(rule, kept, self.initial_tip, ticket="1")
        ledger.ticket_add("8001", ticket_owner_id("other-names"), "read", "names", "crates/alpha", [path], [rule])
        with legacy_overlapping_tickets():
            ledger.ticket_assign("8001", "main")
        _ = ledger.ticket_base("8001")
        original = (self.repo / path).read_text()
        (self.repo / path).unlink()
        deleting = self.commit("Another ticket deletes the file")
        self.write(path, original)
        restored = self.commit("The file comes back")
        self.record(rule, path, restored, ticket="1")
        # The ticket's newest row judges the file before the delete, which no ticket has recorded yet.
        self.record(rule, path, self.initial_tip, ticket="1")
        self.write(path, "fn edited() {}\n")
        checkpoint = self.commit("Ticket edits the file brought back")
        prepared = style_ledger.Ledger.checkpoint_restamps
        other = self.ledger()

        def remove_after_prepare(owner: style_ledger.Ledger, ticket: style_ledger.TicketRecord,
                                 commit: str) -> style_ledger.CheckpointRestamps | style_ledger.NoRestamps:
            restamps = prepared(owner, ticket, commit)
            if (deleting, "removed") not in self.cell_rows(other, path):
                self.record_removed(other, rule, path, deleting, ticket="8001")
            return restamps

        with mock.patch.object(style_ledger.Ledger, "checkpoint_restamps", autospec=True, side_effect=remove_after_prepare):
            ledger.ticket_checkpoint("1", checkpoint)
        # The checkpoint passes by the verdict on the restored file, and the verdict before the delete does not carry.
        ledger.set_tip(checkpoint, "main")
        self.assertEqual(self.states(rule)[path], "stale")

    def test_restamp_rechecks_a_removal_that_takes_the_id_of_a_yielded_one(self) -> None:
        ledger, rule, _ = self.removed_ticket()
        kept, path = self.sources[:2]
        self.record(rule, kept, self.initial_tip, ticket="1")
        for ticket, unit in (("8001", "other-names"), ("21001", "third-names")):
            ledger.ticket_add(ticket, ticket_owner_id(unit), "read", "names", "crates/alpha", [path], [rule])
            with legacy_overlapping_tickets():
                ledger.ticket_assign(ticket, "main")
            _ = ledger.ticket_base(ticket)
        original = (self.repo / path).read_text()
        (self.repo / path).unlink()
        first = self.commit("Another ticket deletes the file")
        self.write(path, original)
        restored = self.commit("The file comes back")
        (self.repo / path).unlink()
        second = self.commit("A third ticket deletes the file")
        self.write(path, original)
        restored_again = self.commit("The file comes back again")
        self.record(rule, path, restored_again, ticket="1")
        # The ticket's newest row judges the file between the two deletes.
        self.record(rule, path, restored, ticket="1")
        # The first removal is the newest row, so the next row can take its id once the yield deletes it.
        self.record_removed(ledger, rule, path, first, ticket="8001")
        self.write(path, "fn edited() {}\n")
        checkpoint = self.commit("Ticket edits the file brought back")
        prepared = style_ledger.Ledger.checkpoint_restamps
        other = self.ledger()

        def swap_after_prepare(owner: style_ledger.Ledger, ticket: style_ledger.TicketRecord,
                               commit: str) -> style_ledger.CheckpointRestamps | style_ledger.NoRestamps:
            restamps = prepared(owner, ticket, commit)
            if (second, "removed") not in self.cell_rows(other, path):
                _ = other.ticket_yield("8001", path)
                self.record_removed(other, rule, path, second, ticket="21001")
            return restamps

        with mock.patch.object(style_ledger.Ledger, "checkpoint_restamps", autospec=True, side_effect=swap_after_prepare):
            ledger.ticket_checkpoint("1", checkpoint)
        # The checkpoint passes by the verdict after the second delete, and the verdict before it does not carry.
        ledger.set_tip(checkpoint, "main")
        self.assertEqual(self.states(rule)[path], "stale")

    def test_removed_refuses_a_file_still_present_outside_the_ticket_or_its_start(self) -> None:
        self.write("README.md", "Work before the ticket\n")
        _ = self.commit("Work before the ticket")
        ledger, rule, base = self.removed_ticket()
        path = self.sources[1]
        with self.assertRaisesRegex(style_ledger.LedgerError, f"^{re.escape(path)}: still in the tree at {base[:7]}$"):
            self.record_removed(ledger, rule, path, base)
        self.write(path, "pub fn changed() {}\n")
        edited = self.commit("Ticket edits the file")
        with self.assertRaisesRegex(style_ledger.LedgerError, f"^{re.escape(path)}: still in the tree at {edited[:7]}$"):
            self.record_removed(ledger, rule, path, edited)
        (self.repo / self.sources[2]).unlink()
        outside = self.commit("Delete a file outside the ticket")
        with self.assertRaisesRegex(style_ledger.LedgerError, f"^1: {re.escape(rule)} {re.escape(self.sources[2])} is outside ticket cells$"):
            self.record_removed(ledger, rule, self.sources[2], outside)
        _ = self.git("checkout", "-q", "-b", "side", self.initial_tip)
        (self.repo / path).unlink()
        side = self.commit("Delete on a branch not under the start")
        _ = self.git("checkout", "-q", "main")
        with self.assertRaisesRegex(style_ledger.LedgerError, f"^1: {side[:7]} is not under the ticket's start {base[:7]}$"):
            self.record_removed(ledger, rule, path, side)
        with self.assertRaisesRegex(style_ledger.LedgerError, "^removed: --reads requires clean, exception or held$"):
            ledger.record(rule, path, side, "", "removed", ticket="1", worker="test-worker", reads=(self.sources[0],))
        ledger.ticket_add("2", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        with self.assertRaisesRegex(style_ledger.LedgerError, "^2: no start commit, so its own commits are not known$"):
            self.record_removed(ledger, rule, path, outside, ticket="2")
        with self.assertRaisesRegex(style_ledger.LedgerError, "^unknown ticket 5001$"):
            self.record_removed(ledger, rule, path, outside, ticket="5001")
        self.assertEqual(self.cell_rows(ledger, path), [])

    def test_removed_refuses_a_file_that_a_merged_in_commit_deleted(self) -> None:
        ledger, rule, _ = self.removed_ticket()
        path = self.sources[1]
        _ = self.git("checkout", "-q", "-b", "outside")
        (self.repo / path).unlink()
        _ = self.commit("Outside branch deletes the file")
        _ = self.git("checkout", "-q", "main")
        self.write("README.md", "Ticket work\n")
        _ = self.commit("Ticket work")
        _ = self.git("merge", "--no-ff", "-q", "outside", "-m", "Bring in outside work")
        merge = self.git("rev-parse", "HEAD")
        # The merge's diff against its first parent deletes the path, so the delete is not the ticket's.
        with self.assertRaisesRegex(style_ledger.LedgerError, f"^{re.escape(path)}: merge {merge[:7]} deletes it, not a commit of 1's own$"):
            self.record_removed(ledger, rule, path, "HEAD")
        self.assertEqual(self.cell_rows(ledger, path), [])

    def test_removed_closes_a_file_deleted_before_the_ticket_start(self) -> None:
        rule = self.rule("read")
        path = self.sources[1]
        (self.repo / path).unlink()
        base = self.commit("Delete before the ticket starts")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        ledger.ticket_assign("1", "main")
        self.assertEqual(ledger.ticket_base("1"), base)
        # A cell read at a synced tip before the delete closes; the row keeps the commit under the start that deleted it.
        self.record_removed(ledger, rule, path, base)
        self.assertEqual(self.cell_rows(ledger, path), [(base, "removed")])
        self.assertEqual(ledger.unjudged_ticket_cells("1", "HEAD", self.in_worktree), ())
        never = "crates/alpha/src/never.rs"
        ledger.ticket_add("2", ticket_owner_id("values"), "read", "names", "crates/alpha", [never], [rule])
        ledger.ticket_assign("2", "main")
        self.assertEqual(ledger.ticket_base("2"), base)
        with self.assertRaisesRegex(style_ledger.LedgerError, f"^{re.escape(never)}: not a file at the ticket's start {base[:7]}, and no commit deletes it$"):
            self.record_removed(ledger, rule, never, base, ticket="2")
        # A structure ticket's crate cell is a folder, so its removal is out of scope.
        ledger.ticket_add("3001", ticket_owner_id("modules"), "structure", "names", "crates/alpha", [], [rule])
        with legacy_overlapping_tickets():
            ledger.ticket_assign("3001", "main")
        self.assertEqual(ledger.ticket_base("3001"), base)
        with self.assertRaisesRegex(style_ledger.LedgerError, f"^crates/alpha: not a file at the ticket's start {base[:7]}$"):
            self.record_removed(ledger, rule, "crates/alpha", base, ticket="3001")

    def test_removed_refuses_a_path_yielded_before_the_write_lock(self) -> None:
        ledger, rule, _ = self.removed_ticket()
        path = self.sources[1]
        (self.repo / path).unlink()
        deleting = self.commit("Ticket deletes the file")
        original = style_ledger._cell_scope  # pyright: ignore[reportPrivateUsage]

        def yield_then_scope(definition: rules.Rule, cell: str, tip: style_ledger.RepositoryTip) -> style_ledger.CellInputScope:
            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                _ = connection.execute("INSERT INTO ticket_yields VALUES (?,?,?)", ("1", path, "now"))
            return original(definition, cell, tip)

        with (mock.patch.object(style_ledger, "_cell_scope", side_effect=yield_then_scope),
              self.assertRaisesRegex(style_ledger.LedgerError, f"^1: {re.escape(path)} was yielded$")):
            self.record_removed(ledger, rule, path, deleting)
        self.assertEqual(self.cell_rows(ledger, path), [])

    def test_names_checkpoint_leaves_values_judgments_stale_on_the_edited_path(self) -> None:
        names = self.rule("read")
        values = self.rule("file-values", "tier: C\nfamily: values\ninput_scope: file\n")
        path = self.sources[0]
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [names, values])
        ledger.ticket_assign("1", "main")
        self.assertEqual(ledger.ticket_base("1"), self.initial_tip)
        # Record the verdict for both families before the edit.
        for rule in (names, values):
            self.record(rule, path, self.initial_tip, ticket="1")
        self.write(path, "// The file has a new comment.\npub fn renamed() {}\n")
        checkpoint = self.commit("Names checkpoint adds a comment")
        ledger.ticket_checkpoint("1", checkpoint)
        _ = ledger.ticket_merge("1")
        ledger.set_tip(checkpoint, "main")
        self.assertEqual(self.states(names)[path], "current")
        self.assertEqual(self.states(values)[path], "stale")

    def test_structure_checkpoint_requires_every_rule_and_accepts_any_verdict_at_head(self) -> None:
        first = self.rule("structure-first", "tier: D\nfamily: modules\n")
        missing = self.rule("structure-last", "tier: D\nfamily: modules\n")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("3001", ticket_owner_id("modules"), "structure", "modules", "crates/alpha", [], [missing, first])
        ledger.ticket_assign("3001", "main")
        _ = ledger.hold(first, "crates/alpha", 1, "Split crate", "restructure", "before", "after", self.blob(first), "3001")
        self.record(first, "crates/alpha", self.initial_tip, "held", ticket="3001")

        refused = self.cli("ticket", "checkpoint", "--id", "3001", "--commit", "HEAD", success=False)
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertEqual(refused.stderr.strip(), f"style_ledger: 3001: unjudged cells: {missing} crates/alpha")
        self.assertNotIn(f"{first} crates/alpha", refused.stderr)
        self.assertEqual(ledger.ticket_open(ticket_owner_id("modules"))[0]["state"], "assigned")

        self.record(missing, "crates/alpha", self.initial_tip, "waived", detail="accepted", ticket="3001")
        for _ in range(2):
            _ = self.cli("ticket", "checkpoint", "--id", "3001", "--commit", "HEAD")
        checkpointed, = ledger.ticket_open(ticket_owner_id("modules"))
        self.assertEqual((checkpointed["state"], checkpointed["checkpoint"]), ("checkpointed", self.initial_tip))
        with mock.patch.object(ledger, "unjudged_ticket_cells", side_effect=AssertionError("rechecked an idempotent checkpoint")):
            ledger.ticket_checkpoint("3001", self.initial_tip)
        _ = self.cli("ticket", "merge", "--id", "3001")
        self.assertEqual(ledger.ticket_open(ticket_owner_id("modules")), ())

    def test_a_style_checkpoint_keeps_its_reservation_until_ticket_merge_releases_it(self) -> None:
        session = self.held_reservation("3001")
        half = self.cli("ticket", "checkpoint", "--id", "3001", "--commit", "HEAD", "--session-dir", str(session),
                        success=False)
        self.assertEqual(half.returncode, 2)
        self.assertIn("ticket checkpoint takes --session-dir and --phase together", half.stderr)
        self.checkpointed_structure_ticket("3001", "--session-dir", str(session), "--phase", "7")
        self.assertEqual(self.berth_calls(), [])
        self.assertEqual(self.cli("ticket", "merge", "--id", "3001").stdout,
                         "ticket 3001: phase 7: released reservation r1\n")
        self.assertIn(["release", "r1", "--json"], self.berth_calls())
        self.assertFalse((session / "phases/7/delegated_phase_reservation_state.json").exists())
        self.assertEqual(self.ticket_row("3001"), ("merged", "", ""))
        calls = self.berth_calls()
        self.assertEqual(self.cli("ticket", "merge", "--id", "3001").stdout, "")
        self.assertEqual(self.berth_calls(), calls)

    def test_a_checkpoint_stores_its_reservation_in_the_same_write_as_its_state(self) -> None:
        session = self.held_reservation("3001")
        self.assigned_structure_ticket("3001")
        with closing(sqlite3.connect(style_ledger.ledger_location(self.repo).database)) as connection:
            _ = connection.execute("CREATE TRIGGER lost_reservation BEFORE UPDATE OF reservation_session_dir ON tickets "
                                   + "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
            connection.commit()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "disk full"):
            self.ledger().ticket_checkpoint("3001", "HEAD", str(session), "7")
        self.assertEqual(self.ticket_row("3001"), ("assigned", "", ""))
        with closing(sqlite3.connect(style_ledger.ledger_location(self.repo).database)) as connection:
            _ = connection.execute("DROP TRIGGER lost_reservation")
            connection.commit()
        self.ledger().ticket_checkpoint("3001", "HEAD", str(session), "7")
        self.assertEqual(self.ticket_row("3001"), ("checkpointed", str(session), "7"))

    def test_a_repeat_checkpoint_stores_a_missing_reservation_and_refuses_another(self) -> None:
        session = self.held_reservation("3001")
        self.checkpointed_structure_ticket("3001")
        self.ledger().ticket_checkpoint("3001", "HEAD", str(session), "7")
        self.assertEqual(self.ticket_row("3001"), ("checkpointed", str(session), "7"))
        with self.assertRaisesRegex(style_ledger.LedgerError, f"checkpointed holding the reservation of phase 7 in {re.escape(str(session))}"):
            self.ledger().ticket_checkpoint("3001", "HEAD", str(session), "8")
        self.ledger().ticket_checkpoint("3001", "HEAD")
        self.assertEqual(self.ticket_row("3001"), ("checkpointed", str(session), "7"))

    def test_a_checkpoint_that_names_no_reservation_record_merges_as_before(self) -> None:
        session = self.held_reservation("3001")
        state = (session / "phases/7/delegated_phase_reservation_state.json").read_bytes()
        self.checkpointed_structure_ticket("3001")
        self.assertEqual(self.cli("ticket", "merge", "--id", "3001").stdout, "")
        self.assertEqual(self.berth_calls(), [])
        self.assertEqual((session / "phases/7/delegated_phase_reservation_state.json").read_bytes(), state)

    def test_a_reservation_ticket_merge_cannot_release_stays_held_until_a_rerun(self) -> None:
        session = self.held_reservation("3001")
        self.checkpointed_structure_ticket("3001", "--session-dir", str(session), "--phase", "7")
        self.write("README.md", "moved on\n")
        moved = self.commit("Move the unit worktree off its checkpoint")
        refused = self.cli("ticket", "merge", "--id", "3001", success=False)
        self.assertEqual(refused.returncode, 2)
        self.assertIn(f"style_ledger: ticket 3001: phase_reservation: {self.repo} is at {moved[:7]}, not checkpoint "
                      + f"{self.initial_tip[:7]}; reservation r1 stays held; rerun ticket merge", refused.stderr)
        self.assertEqual(self.ledger().ticket_open(ticket_owner_id("modules")), ())
        self.assertNotIn("release", [call[0] for call in self.berth_calls()])
        # Only a merged ticket releases its reservation.
        self.checkpointed_structure_ticket("3002", "--session-dir", str(session), "--phase", "7")
        with self.assertRaisesRegex(style_ledger.LedgerError, "released at ticket merge, not in state checkpointed"):
            _ = self.ledger().release_held_reservation("3002")
        _ = self.git("reset", "-q", "--hard", self.initial_tip)
        self.assertEqual(self.cli("ticket", "merge", "--id", "3001").stdout,
                         "ticket 3001: phase 7: released reservation r1\n")

    def test_reconcile_retries_a_merged_ticket_reservation_until_its_release_is_confirmed(self) -> None:
        session = self.held_reservation("3001")
        self.checkpointed_structure_ticket("3001", "--session-dir", str(session), "--phase", "7")
        self.write("README.md", "moved on\n")
        moved = self.commit("Move the unit worktree off its checkpoint")
        changes = self.ledger().reconcile("main", "main")
        self.assertIn("ticket 3001: checkpointed -> merged", changes)
        self.assertIn(f"ticket 3001: phase_reservation: {self.repo} is at {moved[:7]}, not checkpoint "
                      + f"{self.initial_tip[:7]}; reservation r1 stays held", changes)
        self.assertEqual(self.ticket_row("3001"), ("merged", str(session), "7"))
        _ = self.git("reset", "-q", "--hard", self.initial_tip)
        self.assertIn("ticket 3001: phase 7: released reservation r1", self.ledger().reconcile("main", "main"))
        self.assertEqual(self.ticket_row("3001"), ("merged", "", ""))
        calls = self.berth_calls()
        self.assertEqual(self.ledger().reconcile("main", "main"), ())
        self.assertEqual(self.berth_calls(), calls)

    def test_ticket_merge_takes_a_release_at_a_later_merge_once_the_style_branch_contains_it(self) -> None:
        session = self.held_reservation("3001")
        self.checkpointed_structure_ticket("3001", "--session-dir", str(session), "--phase", "7")
        # The unit merges style/main after its checkpoint and berth releases there (cargo-liner ticket 90).
        _ = self.git("checkout", "-q", "-b", "unit")
        self.write("README.md", "merged style/main\n")
        later = self.commit("Merge style/main into the unit")
        _ = (self.root / "board.json").write_text(json.dumps({"r1": {"status": "released_after_checkpoint", "protected_tip": later}}))
        refused = self.cli("ticket", "merge", "--id", "3001", success=False)
        self.assertEqual(refused.returncode, 2)
        self.assertIn(f"or at a later commit that {self.initial_tip[:7]} contains; it stays held; rerun ticket merge", refused.stderr)
        self.assertEqual(self.ticket_row("3001"), ("merged", str(session), "7"))
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "-q", "--ff-only", "unit")
        self.assertEqual(self.cli("ticket", "merge", "--id", "3001").stdout,
                         "ticket 3001: phase 7: released reservation r1\n")
        self.assertEqual(self.ticket_row("3001"), ("merged", "", ""))
        self.assertEqual({call[0] for call in self.berth_calls()}, {"board"})

    def test_read_checkpoint_names_only_the_missing_rule_and_file_pair(self) -> None:
        first, last = self.rule("read-first"), self.rule("read-last")
        self.set_tip(self.initial_tip)
        self.add_ticket("1001", [last, first])
        _ = self.cli("ticket", "assign", "--id", "1001", "--branch", "main")
        complete = ((first, self.sources[0]), (first, self.sources[1]), (last, self.sources[0]))
        for rule, path in complete:
            self.record(rule, path, self.initial_tip, ticket="1001")

        refused = self.cli("ticket", "checkpoint", "--id", "1001", "--commit", "HEAD", success=False)
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertIn(f"{last} {self.sources[1]}", refused.stderr)
        for rule, path in complete:
            self.assertNotIn(f"{rule} {path}", refused.stderr)
        self.assertEqual(self.ledger().ticket_open(ticket_owner_id("read"))[0]["state"], "assigned")
        self.assertEqual(self.ledger().unjudged_ticket_cells("1001", "HEAD", self.in_worktree),
                         (style_ledger.UnjudgedTicketCell(last, self.sources[1]),))

    def test_judgments_without_the_owned_ticket_do_not_complete_its_cells(self) -> None:
        rule = self.rule("read")
        self.set_tip(self.initial_tip)
        self.add_ticket("1001", [rule])
        self.add_ticket("5001", [rule], unit="other")
        _ = self.cli("ticket", "assign", "--id", "1001", "--branch", "main")
        for ticket in ("", "5001"):
            with self.subTest(judged_under=ticket):
                for path in self.sources[:2]:
                    self.record(rule, path, self.initial_tip, ticket=ticket)
                refused = self.cli("ticket", "checkpoint", "--id", "1001", "--commit", "HEAD", success=False)
                self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
                self.assertEqual(refused.stderr.strip(),
                                 f"style_ledger: 1001: unjudged cells: {rule} {self.sources[0]}, {rule} {self.sources[1]}")
                self.assertEqual(self.ledger().ticket_open(ticket_owner_id("read"))[0]["state"], "assigned")

    def test_listed_checkpoint_requires_a_verdict_for_each_file_of_its_rule(self) -> None:
        rule = self.rule("listed", "tier: B\nfamily: names\ninput_scope: file\npre_filter: value\n")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("6001", ticket_owner_id("listed"), "listed", "names", "crates/alpha", list(self.sources[:2]), [rule], rule)
        ledger.ticket_assign("6001", "main")
        self.record(rule, self.sources[0], self.initial_tip, ticket="6001")
        refused = self.cli("ticket", "checkpoint", "--id", "6001", "--commit", "HEAD", success=False)
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertIn(f"{rule} {self.sources[1]}", refused.stderr)
        self.assertNotIn(f"{rule} {self.sources[0]}", refused.stderr)
        self.record(rule, self.sources[1], self.initial_tip, ticket="6001")
        _ = self.cli("ticket", "checkpoint", "--id", "6001", "--commit", "HEAD")

    def test_yielded_read_file_returns_to_open_and_does_not_block_checkpoint(self) -> None:
        first, last = self.rule("read-first"), self.rule("read-last")
        self.set_tip(self.initial_tip)
        self.add_ticket("1001", [last, first])
        _ = self.cli("ticket", "assign", "--id", "1001", "--branch", "main")
        before = {rule: self.states(rule)[self.sources[0]] for rule in (first, last)}
        for rule in (first, last):
            for path in self.sources[:2]:
                self.record(rule, path, self.initial_tip, ticket="1001")
        self.assertTrue(all(self.states(rule)[self.sources[0]] == "current" for rule in (first, last)))

        _ = self.cli("ticket", "yield", "--id", "1001", "--path", self.sources[0])

        self.assertEqual({rule: self.states(rule)[self.sources[0]] for rule in (first, last)}, before)
        self.assertEqual(self.ledger().unjudged_ticket_cells("1001", "HEAD", self.in_worktree), ())
        _ = self.cli("ticket", "checkpoint", "--id", "1001", "--commit", "HEAD")
        self.assertEqual(self.ledger().ticket_open(ticket_owner_id("read"))[0]["state"], "checkpointed")

    def test_yield_removes_only_its_own_verdicts_and_unfiled_findings_on_that_file(self) -> None:
        rule = self.rule("read")
        self.set_tip(self.initial_tip)
        self.add_ticket("1001", [rule])
        self.add_ticket("5001", [rule], unit="other")
        _ = self.cli("ticket", "assign", "--id", "1001", "--branch", "main")
        self.record(rule, self.sources[0], self.initial_tip, "waived", ticket="5001")
        removed = self.hold_finding(rule, 1, ticket="1001")
        self.record(rule, self.sources[0], self.initial_tip, "held", ticket="1001")
        self.record(rule, self.sources[1], self.initial_tip, ticket="1001")
        filed = self.hold_finding(rule, 2, ticket="1001")
        waived = self.hold_finding(rule, 3, ticket="1001")
        other = self.hold_finding(rule, 4, ticket="5001")
        ledger = self.ledger()
        proposal = self.root / "issues/filed.md"
        ledger.file_held(filed, proposal)
        ledger.waive_held(waived, style_ledger.WaiveByPerson("nate"))
        untouched = ledger.hold(rule, self.sources[1], 5, "other file", "rename", "old", "new",
                                self.blob(rule), "1001")

        _ = self.cli("ticket", "yield", "--id", "1001", "--path", self.sources[0])

        with closing(sqlite3.connect(ledger.database)) as connection:
            judgments = cast(list[tuple[str, str, str]], connection.execute(
                "SELECT ticket,path,verdict FROM judgments ORDER BY ticket,path",
            ).fetchall())
        self.assertEqual(judgments, [("1001", self.sources[1], "clean"), ("5001", self.sources[0], "waived")])
        findings = {finding.finding_id: finding for finding in ledger.held_findings(style_ledger.AllHeldFindings())}
        self.assertNotIn(removed, findings)
        self.assertEqual(set(findings), {filed, waived, other, untouched.finding_id})
        self.assertEqual(findings[filed].state, style_ledger.Filed(proposal))
        self.assertIsInstance(findings[waived].state, style_ledger.Waived)
        self.assertIsInstance(findings[other].state, style_ledger.Unfiled)
        self.assertIsInstance(findings[untouched.finding_id].state, style_ledger.Unfiled)

    def test_yield_refuses_nonassigned_and_nonfile_tickets_and_outside_paths(self) -> None:
        rule = self.rule("read")
        structure = self.rule("structure", "tier: D\nfamily: modules\n")
        self.set_tip(self.initial_tip)
        self.add_ticket("1001", [rule])
        ledger = self.ledger()
        ledger.ticket_add("3001", ticket_owner_id("modules"), "structure", "modules", "crates/beta", [], [structure])
        ledger.ticket_assign("3001", "main")
        finding = self.hold_finding(rule, 1)
        issue = self.root / "issues/approved.md"
        ledger.file_held(finding, issue)
        ledger.ticket_add("7001", ticket_owner_id("proposal"), "proposal", "names", "crates/alpha",
                          [self.sources[0]], [rule], proposal=str(issue), finding_ids=(finding,))
        ledger.ticket_assign("7001", "main")
        cases = (("1001", self.sources[0], "cannot yield from queued"),
                 ("3001", self.sources[0], "cannot yield a structure ticket"),
                 ("7001", self.sources[0], f"{self.sources[0]} holds every finding the ticket has left; "
                  + "drop the ticket with style_ledger.py ticket drop"))
        for ticket, path, reason in cases:
            with self.subTest(ticket=ticket):
                refused = self.cli("ticket", "yield", "--id", ticket, "--path", path, success=False)
                self.assertEqual(refused.returncode, 2)
                self.assertEqual(refused.stderr.strip(), f"style_ledger: {ticket}: {reason}")
        ledger.ticket_drop("7001")
        ledger.ticket_assign("1001", "main")
        refused = self.cli("ticket", "yield", "--id", "1001", "--path", self.sources[2], success=False)
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(refused.stderr.strip(), f"style_ledger: 1001: {self.sources[2]} is not in ticket files")
        for path in self.sources[:2]:
            self.record(rule, path, self.initial_tip, ticket="1001")
        ledger.ticket_checkpoint("1001", self.initial_tip)
        refused = self.cli("ticket", "yield", "--id", "1001", "--path", self.sources[0], success=False)
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(refused.stderr.strip(), "style_ledger: 1001: cannot yield from checkpointed")
        self.assertEqual(self.states(rule)[self.sources[0]], "current")
        self.assertEqual(ledger.held_findings(style_ledger.AllHeldFindings())[0].state, style_ledger.Filed(issue))

    def test_yield_by_finding_keeps_independent_work_in_the_same_crate(self) -> None:
        kept, named, issue = self.yield_proposal((self.sources[0], "rename", "Outcome::Old", "Outcome::New"),
                                                (self.sources[1], "type", "u8", "u16"))
        ledger = self.ledger()
        refused = self.cli("ticket", "yield", "--id", "7001", "--path", self.sources[1], success=False)
        self.assertIn("a kept finding can need a finding", refused.stderr)
        yielded = self.cli("ticket", "yield", "--id", "7001", "--finding", named)
        self.assertEqual(yielded.stdout, f"yielded {named}: named\n")
        self.assertEqual(ledger.ticket_get("7001")["finding_ids"], [kept])
        self.assertEqual(ledger.named_held((named,))[0].build_ticket, style_ledger.NoBuildTicket())

        self.write(self.sources[0], "enum Outcome { New }\n")
        checkpoint = self.commit("Build the kept finding")
        ledger.set_tip(checkpoint, "main")
        ledger.ticket_checkpoint("7001", checkpoint)
        self.assertEqual(ledger.ticket_merge("7001"), ())
        self.assertEqual(ledger.named_held((kept,))[0].state, style_ledger.Built(issue))
        self.assertEqual(ledger.named_held((named,))[0].state, style_ledger.Filed(issue))

    def test_yield_by_finding_releases_transitive_dependencies_and_repeats_without_changes(self) -> None:
        kept, named, _ = self.yield_proposal(
            (self.sources[3], "type", "u8", "u16"), (self.sources[0], "type", "u8", "u16"),
            companions=((self.sources[1], "type", "u8", "u16"), (self.sources[2], "type", "u8", "u16")),
        )
        ledger = self.ledger()
        by_path = {item.path: item.finding_id for item in ledger.named_held(ledger.ticket_get("7001")["finding_ids"])}
        neighbor, follower = by_path[self.sources[1]], by_path[self.sources[2]]
        shared = "shared.rs"
        ledger.finding_need(named, shared)
        ledger.finding_need(neighbor, shared)
        ledger.finding_need(follower, self.sources[1])
        command = ("ticket", "yield", "--id", "7001")
        yielded = self.cli(*command, "--finding", named)
        self.assertEqual(yielded.stdout.splitlines(), [
            f"yielded {named}: named", f"yielded {neighbor}: coupled through {shared}",
            f"yielded {follower}: coupled through {self.sources[1]}",
        ])
        ticket = ledger.ticket_get("7001")
        self.assertEqual(ticket["finding_ids"], [kept])
        findings = ledger.named_held((named, neighbor, follower))
        self.assertTrue(all(isinstance(item.build_ticket, style_ledger.NoBuildTicket) for item in findings))
        self.assertEqual(self.cli(*command, "--finding", named, "--finding", follower).stdout, "")
        self.assertEqual(ledger.ticket_get("7001"), ticket)
        self.assertEqual(ledger.named_held((named, neighbor, follower)), findings)

    def test_yield_by_finding_refuses_to_release_every_finding(self) -> None:
        kept, named, _ = self.yield_proposal((self.sources[0], "type", "u8", "u16"),
                                            (self.sources[0], "type", "u32", "u64"))
        ledger = self.ledger()
        ticket = ledger.ticket_get("7001")
        refused = self.cli("ticket", "yield", "--id", "7001", "--finding", named, success=False)
        self.assertIn("drop the ticket", refused.stderr)
        self.assertEqual(ledger.ticket_get("7001"), ticket)
        self.assertTrue(all(item.build_ticket == style_ledger.BuildTicket("7001")
                            for item in ledger.named_held((kept, named))))

    def test_yield_by_finding_reads_again_when_a_need_changes_before_the_lock(self) -> None:
        kept, named, _ = self.yield_proposal((self.sources[0], "type", "u8", "u16"),
                                            (self.sources[1], "type", "u32", "u64"))
        ledger = self.ledger()
        original = style_plan.finding_edit_paths
        reads: list[str] = []

        def add_need(reader: style_ledger.Ledger, base: str, tip: str,
                     findings: tuple[style_ledger.HeldFinding, ...]) -> dict[str, tuple[str, ...]]:
            paths = original(reader, base, tip, findings)
            reads.append(tip)
            if len(reads) == 1:
                ledger.finding_need(kept, self.sources[1])
            return paths

        with mock.patch.object(style_plan, "finding_edit_paths", side_effect=add_need):
            with self.assertRaisesRegex(style_ledger.LedgerError, "drop the ticket"):
                _ = ledger.ticket_yield_findings("7001", (named,))
        self.assertEqual(len(reads), 2)
        self.assertEqual(set(ledger.ticket_get("7001")["finding_ids"]), {kept, named})

    def test_yield_by_finding_couples_blocked_needs_without_reserving_the_path(self) -> None:
        kept, named, _ = self.yield_proposal((self.sources[0], "type", "u8", "u16"),
                                            (self.sources[1], "type", "u32", "u64"),
                                            companions=((self.sources[2], "type", "u8", "u32"),))
        ledger = self.ledger()
        ticket = ledger.ticket_get("7001")
        companion, = set(ticket["finding_ids"]) - {kept, named}
        path = self.sources[3]
        ledger.ticket_add("7002", ticket_owner_id("names"), "read", "names", "crates/beta", [path], ticket["rules"])
        ledger.ticket_assign("7002", "main")
        ledger.finding_need(named, path)
        ledger.finding_need(companion, path)
        self.assertNotIn(path, ledger.open_ticket_reservation(ticket).paths)
        self.assertEqual({item.finding_id for item in ledger.ticket_yield_findings("7001", (named,))}, {named, companion})
        self.assertEqual(ledger.ticket_get("7001")["finding_ids"], [kept])
        self.assertEqual(ledger.finding_needs(named), (path,))
        ledger.ticket_checkpoint("7001", "HEAD")

    def test_yield_by_finding_reads_references_added_after_the_ticket_base(self) -> None:
        kept, named, _ = self.yield_proposal((self.sources[0], "rename", "Outcome::Old", "Outcome::New"),
                                            (self.sources[1], "type", "u8", "u16"))
        ledger = self.ledger()
        _ = ledger.ticket_base("7001")
        self.write(self.sources[1], "fn added() { use crate::Outcome::Old; }\n")
        ledger.set_tip(self.commit("Add a reference to the old name"))
        with self.assertRaisesRegex(style_ledger.LedgerError, "drop the ticket"):
            _ = ledger.ticket_yield_findings("7001", (named,))
        self.assertEqual(set(ledger.ticket_get("7001")["finding_ids"]), {kept, named})

    def test_yield_by_finding_refuses_when_the_synced_tip_is_unreadable(self) -> None:
        kept, named, _ = self.yield_proposal((self.sources[0], "type", "u8", "u16"),
                                            (self.sources[1], "type", "u32", "u64"))
        ledger = self.ledger()
        _ = ledger.ticket_base("7001")
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE sync SET tip=?", ("1" * 40,))
        with self.assertRaisesRegex(style_ledger.LedgerError, "git .* failed"):
            _ = ledger.ticket_yield_findings("7001", (named,))
        self.assertEqual(set(ledger.ticket_get("7001")["finding_ids"]), {kept, named})

    def test_a_proposal_yield_keeps_the_yielded_finding_filed_and_free_for_a_later_ticket(self) -> None:
        kept, freed, issue = self.yield_proposal((self.sources[3], "rename", "Outcome::Old", "Outcome::New"),
                                                 (self.sources[1], "rename", "Shape::Round", "Shape::Square"))
        ledger = self.ledger()
        need = "crates/tui_pane/src/lib.rs"
        ticket_before = ledger.ticket_get("7001")
        findings_before = ledger.named_held((kept, freed))
        self.assertEqual(self.cli("held", "need", "--finding", freed, "--path", need).stdout, "")
        with closing(sqlite3.connect(ledger.database)) as connection:
            needs_before = cast(list[tuple[str, str, str]], connection.execute("SELECT * FROM finding_needs").fetchall())
        self.assertEqual(self.cli("held", "need", "--finding", freed, "--path", need).stdout, "")
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT * FROM finding_needs").fetchall(), needs_before)
        self.assertEqual(ledger.ticket_get("7001"), ticket_before)
        self.assertEqual(ledger.named_held((kept, freed)), findings_before)
        refused = self.cli("held", "need", "--finding", "not-held", "--path", need, success=False)
        self.assertEqual(refused.stderr.strip(), "style_ledger: unknown held finding not-held")
        self.assertIn(need, ledger.pipeline_footprint(ticket_before, frozenset({ledger.synced_commit()})))
        refused = self.cli("ticket", "yield", "--id", "7001", "--path", self.sources[0], success=False)
        self.assertEqual(refused.stderr.strip(), f"style_ledger: 7001: no finding of the ticket is at {self.sources[0]}")
        yielded = self.cli("ticket", "yield", "--id", "7001", "--path", self.sources[1])
        self.assertEqual(yielded.stdout, f"yielded {freed}: it stays filed for a later ticket\n")
        findings = {finding.finding_id: finding for finding in ledger.held_findings(style_ledger.AllHeldFindings())}
        self.assertEqual(findings[freed].state, style_ledger.Filed(issue))
        self.assertEqual(findings[freed].build_ticket, style_ledger.NoBuildTicket())
        self.assertEqual(ledger.finding_needs(freed), (need,))
        self.assertEqual(findings[kept].build_ticket, style_ledger.BuildTicket("7001"))
        ticket = ledger.ticket_open(ticket_owner_id("proposal"))[0]
        self.assertEqual(ticket["finding_ids"], [kept])
        self.assertEqual([path["path"] for path in ticket["yielded"]], [self.sources[1]])
        self.assertEqual(self.cli("ticket", "yield", "--id", "7001", "--path", self.sources[1]).stdout, "")
        self.assertEqual(ledger.ticket_open(ticket_owner_id("proposal"))[0], ticket)
        refused = self.cli("ticket", "yield", "--id", "7001", "--path", self.sources[3], success=False)
        self.assertIn("holds every finding the ticket has left", refused.stderr)
        # The merge builds the kept finding and leaves the yielded one filed for a later ticket.
        self.write(self.sources[3], "enum Outcome { New }\n")
        checkpoint = self.commit("Build the kept finding")
        ledger.set_tip(checkpoint, "main")
        ledger.ticket_checkpoint("7001", checkpoint)
        self.assertEqual(ledger.ticket_merge("7001"), ())
        findings = {finding.finding_id: finding for finding in ledger.held_findings(style_ledger.AllHeldFindings())}
        self.assertEqual(findings[kept].state, style_ledger.Built(issue))
        self.assertEqual((findings[freed].state, findings[freed].build_ticket), (style_ledger.Filed(issue), style_ledger.NoBuildTicket()))
        ledger.ticket_add("7002", ticket_owner_id("proposal"), "proposal", "names", "crates/alpha", [self.sources[1]],
                          [findings[freed].rule], proposal=str(issue), finding_ids=(freed,))
        self.assertEqual(ledger.held_findings(style_ledger.AllHeldFindings())[1].build_ticket, style_ledger.BuildTicket("7002"))
        self.assertIn(need, ledger.pipeline_footprint(ledger.ticket_get("7002"), frozenset({checkpoint})))
        with self.subTest("record a need after the ticket drops"):
            ledger.ticket_drop("7002")
            self.assertEqual(ledger.named_held((freed,))[0].build_ticket, style_ledger.NoBuildTicket())
            dropped_ticket = ledger.ticket_get("7002")
            freed_before = ledger.named_held((freed,))
            later_need = "crates/tui_pane/src/extra.rs"
            self.assertEqual(self.cli("held", "need", "--finding", freed, "--path", later_need).stdout, "")
            self.assertEqual(ledger.finding_needs(freed), tuple(sorted((need, later_need))))
            self.assertEqual(ledger.ticket_get("7002"), dropped_ticket)
            self.assertEqual(ledger.named_held((freed,)), freed_before)
            ledger.ticket_add("7003", ticket_owner_id("proposal"), "proposal", "names", "crates/alpha", [self.sources[1]],
                              [findings[freed].rule], proposal=str(issue), finding_ids=(freed,))
            footprint = ledger.pipeline_footprint(ledger.ticket_get("7003"), frozenset({checkpoint}))
            self.assertTrue({need, later_need}.issubset(footprint))

    def test_a_proposal_yield_frees_a_file_rename_beside_an_independent_one_in_its_crate(self) -> None:
        # Mounts inside alpha, also through an inline module's folder, and one from beta to a file of no finding's
        # crate, join no finding crate to another. Alpha also mounts a beta file that holds no finding and reaches
        # no renamed module.
        mounts = {"crates/alpha/src/other.rs": self.yield_files["crates/alpha/src/other.rs"] + "#[path = \"c.rs\"]\nmod again;\n"
                  + "#[path = \".\"]\nmod folded {\n    #[path = \"c.rs\"]\n    mod again;\n}\n"
                  + "#[path = \"../../beta/src/helper.rs\"]\nmod helper;\n",
                  "crates/beta/src/helper.rs": "pub fn help() {}\n",
                  "crates/beta/src/other.rs": "#[path = \"../../../vendor/third-party/src/lib.rs\"]\nmod third;\n"}
        kept, freed, _ = self.yield_proposal(self.kept_rename, self.freed_rename, {**self.yield_files, **mounts})
        self.assertEqual(self.ledger().ticket_yield("7001", self.freed_rename[0]), (freed,))
        self.assertEqual(self.ledger().ticket_open(ticket_owner_id("proposal"))[0]["finding_ids"], [kept])

    def test_a_proposal_yield_refuses_a_kept_finding_that_can_need_the_yielded_one(self) -> None:
        library = "crates/alpha/src/lib.rs"
        reexport = {library: "mod producer; mod consumer;\npub use producer::make;\n",
                    "crates/alpha/src/producer.rs": "pub fn make() -> u32 { 1 }\n",
                    "crates/alpha/src/consumer.rs": "pub fn take() -> u32 { crate::make() }\n"}
        qualified = ("crates/alpha/src/b.rs", "rename", "Shape::Round", "Shape::Square")
        cases: tuple[tuple[str, tuple[str, str, str, str], tuple[str, str, str, str], dict[str, str], str], ...] = (
            ("a re-export carries the yielded type", ("crates/alpha/src/consumer.rs", "type", "pub fn take() -> u32", "u64"),
             ("crates/alpha/src/producer.rs", "type", "pub fn make() -> u32", "u64"), reexport,
             "{kept} is not a file rename, and crates/alpha holds a freed and a kept finding"),
            ("a qualified rename beside a file rename", self.kept_rename, qualified, {},
             "{freed} is not a file rename, and crates/alpha holds a freed and a kept finding"),
            ("the yielded file names the kept old module", self.kept_rename, self.freed_rename,
             {"crates/alpha/src/b.rs": "pub fn beta() { crate::a::alpha() }\n"},
             "crates/alpha/src/b.rs names a, a module that {kept} renames"),
            ("the yielded file names the kept new module", self.kept_rename, self.freed_rename,
             {"crates/alpha/src/b.rs": "pub fn first() {}\n"}, "crates/alpha/src/b.rs names first, a module that {kept} renames"),
            ("one new name", self.kept_rename, (*self.freed_rename[:3], "Rename src/b.rs to src/first.rs"), {},
             "{freed} and {kept} both rename to or from first"),
            ("the yielded new name is the kept old name", self.kept_rename,
             (*self.freed_rename[:3], "Rename src/b.rs to src/a.rs"), {}, "{freed} and {kept} both rename to or from a"),
            ("the kept new name is the yielded old name", (*self.kept_rename[:3], "Rename src/a.rs to src/b.rs"),
             self.freed_rename, {}, "{freed} and {kept} both rename to or from b"),
            ("a public use of a renamed module", self.kept_rename, self.freed_rename,
             {library: "mod a; mod b; mod c; mod other;\npub use a::alpha;\n"}, f"{library} re-exports a"),
            ("a glob use of the renamed modules' parent", self.kept_rename, self.freed_rename,
             {"crates/alpha/src/other.rs": "use super::*;\n"}, "crates/alpha/src/other.rs glob-imports crate"),
            ("a macro_rules item", self.kept_rename, self.freed_rename,
             {"crates/alpha/src/c.rs": "macro_rules! made { () => {} }\n"}, "crates/alpha/src/c.rs holds macro_rules"),
            ("an include call", self.kept_rename, self.freed_rename,
             {"crates/alpha/src/c.rs": "include!(\"made.rs\");\n"}, "crates/alpha/src/c.rs holds include"),
            ("a path attribute mounts the yielded file into the kept crate",
             ("crates/alpha/src/consumer.rs", "type", "pub fn take() -> u32", "u64"),
             ("crates/beta/src/producer.rs", "type", "pub fn make() -> u32", "u64"),
             {library: "#[path = \"../../beta/src/producer.rs\"]\nmod producer;\nmod consumer;\n"},
             f"{library} mounts crates/beta/src/producer.rs, a file outside crates/alpha"),
            ("a cfg_attr path attribute mounts the yielded file", ("crates/alpha/src/consumer.rs", "type", "u32", "u64"),
             ("crates/beta/src/producer.rs", "type", "u32", "u64"),
             {library: "#[cfg_attr(all(), cfg_attr(test, path = \"../../beta/src/producer.rs\"))]\nmod producer;\n"},
             f"{library} mounts crates/beta/src/producer.rs, a file outside crates/alpha"),
            ("another crate mounts the yielded file", self.kept_rename, self.freed_rename,
             {"crates/beta/src/lib.rs": "#[path = \"../../alpha/src/b.rs\"]\nmod b;\n"},
             "crates/beta/src/lib.rs mounts crates/alpha/src/b.rs, a file outside crates/beta"),
            ("a path attribute mounts a file that is not .rs", ("crates/alpha/src/consumer.rs", "type", "u32", "u64"),
             ("crates/beta/src/producer.rs", "type", "u32", "u64"),
             {library: "#[path = \"mount.inc\"]\nmod mount;\n",
              "crates/alpha/src/mount.inc": "#[path = \"../../beta/src/producer.rs\"]\nmod producer;\n"},
             f"{library} mounts crates/alpha/src/mount.inc, which is not a .rs file"),
            ("an inline module's folder is in another crate", ("crates/alpha/src/consumer.rs", "type", "u32", "u64"),
             ("crates/beta/src/producer.rs", "type", "u32", "u64"),
             {library: "#[path = \"../../beta/src\"]\nmod mounted {\n    mod producer;\n}\n"},
             f"{library} mounts crates/beta/src, a folder outside crates/alpha"),
            ("a path attribute in an inline module reads from the module's folder",
             ("crates/alpha/src/consumer.rs", "type", "u32", "u64"), ("crates/beta/src/producer.rs", "type", "u32", "u64"),
             {library: "#[path = \"a/b\"]\nmod up {\n    #[path = \"../../../../beta/src/producer.rs\"]\n    mod producer;\n}\n"},
             f"{library} mounts crates/beta/src/producer.rs, a file outside crates/alpha"),
            ("an inactive path attribute leaves the module's own folder a reading",
             ("crates/alpha/src/consumer.rs", "type", "u32", "u64"), ("crates/beta/src/producer.rs", "type", "u32", "u64"),
             {"Cargo.toml": '[workspace]\nmembers = ["crates/alpha", "crates/beta", "crates/gamma"]\nresolver = "2"\n',
              "crates/gamma/Cargo.toml": '[package]\nname = "gamma"\nversion = "0.1.0"\nedition = "2021"\n',
              "crates/gamma/src/lib.rs": "#[cfg_attr(any(), path = \".\")]\npub mod deep {\n"
              + "    #[path = \"../../../beta/src/producer.rs\"]\n    pub mod producer;\n}\n"},
             "crates/gamma/src/lib.rs mounts crates/beta/src/producer.rs, a file outside crates/gamma"),
            ("a path attribute mounts another crate's file into the yielded file",
             ("crates/beta/src/producer.rs", "type", "u32", "u64"), ("crates/alpha/src/consumer.rs", "type", "u32", "u64"),
             {"crates/alpha/src/consumer.rs": "#[path = \"../../beta/src/helper.rs\"]\nmod helper;\n"},
             "crates/alpha/src/consumer.rs mounts crates/beta/src/helper.rs, a file outside crates/alpha"),
            ("a file that the shared crate mounts re-exports a renamed module", self.kept_rename, self.freed_rename,
             {"crates/alpha/src/other.rs": "#[path = \"../../beta/src/helper.rs\"]\nmod helper;\n",
              "crates/beta/src/helper.rs": "pub use crate::a::alpha;\n"}, "crates/beta/src/helper.rs re-exports a"),
            ("a file that the shared crate mounts holds a glob use", self.kept_rename, self.freed_rename,
             {"crates/alpha/src/other.rs": "#[path = \"../../beta/src/helper.rs\"]\nmod helper;\n",
              "crates/beta/src/helper.rs": "use crate::*;\n"},
             "crates/beta/src/helper.rs holds a glob use that the scan cannot resolve"),
            ("a path attribute leaves the repository", self.kept_rename, self.freed_rename,
             {library: "mod a; mod b; mod c; mod other;\n#[path = \"../../../../outside.rs\"]\nmod outside;\n"},
             f"{library} mounts ../outside.rs, a file outside crates/alpha"),
            ("a path attribute in a macro of another crate", self.kept_rename, self.freed_rename,
             {"crates/beta/src/other.rs": "macro_rules! mount { () => { #[path = \"x.rs\"] mod x; } }\n"},
             "crates/beta/src/other.rs holds a path attribute in a macro"),
            ("a path attribute that is not a string", self.kept_rename, self.freed_rename,
             {"crates/beta/src/other.rs": "#[path = concat!(\"x\", \".rs\")]\nmod x;\n"},
             "crates/beta/src/other.rs holds a path attribute that is not a relative string"),
            ("a file that does not tokenize", self.kept_rename, self.freed_rename,
             {"crates/alpha/src/c.rs": "pub fn odd() { \\ }\n"}, "crates/alpha/src/c.rs does not tokenize"),
        )
        for name, kept, freed, files, reason in cases:
            with self.subTest(name):
                self.setUp()
                # Load the ticket before checking the legacy rules for yields by path.
                with (mock.patch.object(style_ledger.Ledger, "check_assignment_paths"),
                      mock.patch.object(style_ledger.Ledger, "_save_reservation")):
                    kept_id, freed_id, _ = self.yield_proposal(kept, freed, {**self.yield_files, **files})
                ledger = self.ledger()
                with self.assertRaises(style_ledger.LedgerError) as refused:
                    _ = ledger.ticket_yield("7001", freed[0])
                self.assertIn(f"7001: a kept finding can need a finding at {freed[0]}", str(refused.exception))
                self.assertIn(reason.format(kept=kept_id, freed=freed_id), str(refused.exception))
                ticket = ledger.ticket_open(ticket_owner_id("proposal"))[0]
                self.assertEqual((ticket["finding_ids"], ticket["yielded"]), (sorted([kept_id, freed_id]), ()))

    def test_a_proposal_yield_reads_again_when_the_synced_tip_moves_before_its_lock(self) -> None:
        _ = self.yield_proposal(self.kept_rename, self.freed_rename, self.yield_files)
        self.write("crates/alpha/src/c.rs", "macro_rules! made { () => {} }\n")
        moved = self.commit("Add a macro")
        ledger = self.ledger()
        read = style_ledger.Ledger._yielded_findings  # pyright: ignore[reportPrivateUsage]
        calls: list[str] = []

        def advancing(self: style_ledger.Ledger, ticket: style_ledger.TicketRecord, findings: tuple[style_ledger.HeldFinding, ...],
                      path: str) -> style_ledger.FileYield | style_ledger.FindingYield:
            calls.append(self.synced_commit())
            result = read(self, ticket, findings, path)
            if len(calls) == 1:
                self.set_tip(moved)
            return result

        with mock.patch.object(style_ledger.Ledger, "_yielded_findings", advancing), \
                self.assertRaises(style_ledger.LedgerError) as refused:
            _ = ledger.ticket_yield("7001", self.freed_rename[0])
        self.assertIn("crates/alpha/src/c.rs holds macro_rules", str(refused.exception))
        self.assertEqual(calls, [self.git("rev-parse", "HEAD~1"), moved])
        self.assertEqual(ledger.ticket_open(ticket_owner_id("proposal"))[0]["yielded"], ())

    def test_repeated_listed_yield_preserves_the_recorded_yield_and_remaining_ownership(self) -> None:
        rule = self.rule("listed", "tier: B\nfamily: names\ninput_scope: file\npre_filter: value\n")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("6001", ticket_owner_id("listed"), "listed", "names", "crates/alpha", list(self.sources[:2]), [rule], rule)
        ledger.ticket_assign("6001", "main")
        self.record(rule, self.sources[0], self.initial_tip, ticket="6001")
        _ = self.cli("ticket", "yield", "--id", "6001", "--path", self.sources[0])
        with closing(sqlite3.connect(ledger.database)) as connection:
            before = cast(list[tuple[str, str, str]], connection.execute("SELECT * FROM ticket_yields").fetchall())
        self.assertEqual([(ticket, path) for ticket, path, _ in before], [("6001", self.sources[0])])
        _ = self.cli("ticket", "yield", "--id", "6001", "--path", self.sources[0])
        with closing(sqlite3.connect(ledger.database)) as connection:
            after = cast(list[tuple[str, str, str]], connection.execute("SELECT * FROM ticket_yields").fetchall())
        self.assertEqual(after, before)
        self.assertEqual(ledger.unjudged_ticket_cells("6001", "HEAD", self.in_worktree), (style_ledger.UnjudgedTicketCell(rule, self.sources[1]),))

    def test_record_under_a_yielded_ticket_is_refused_without_recreating_its_verdict(self) -> None:
        rule = self.rule("read")
        self.set_tip(self.initial_tip)
        self.add_ticket("1001", [rule])
        _ = self.cli("ticket", "assign", "--id", "1001", "--branch", "main")
        _ = self.cli("ticket", "yield", "--id", "1001", "--path", self.sources[0])
        refused = self.cli("record", "--rule", rule, "--path", self.sources[0], "--commit", self.initial_tip,
                           "--rule-blob", self.blob(rule), "--verdict", "clean", "--ticket", "1001",
                           "--worker", "test-worker", success=False)
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(refused.stderr.strip(), f"style_ledger: 1001: {self.sources[0]} was yielded")
        self.assertEqual(self.states(rule)[self.sources[0]], "open")
        self.record(rule, self.sources[0], self.initial_tip, ticket="another-ticket")
        self.assertEqual(self.states(rule)[self.sources[0]], "current")

    def checkpointed_read_transition(self) -> style_ledger.Ledger:
        rule = self.rule("read")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        self.add_ticket("1001", [rule], unit="read")
        ledger.ticket_assign("1001", "main")
        _ = ledger.ticket_base("1001")
        for path in self.sources[:2]:
            self.record(rule, path, self.initial_tip, ticket="1001")
        ledger.ticket_checkpoint("1001", self.initial_tip)
        return ledger

    def successor_after_style_fast_forward(self, *, import_docs: bool = True,
                                           merge_predecessor: bool = True) -> tuple[style_ledger.Ledger, str]:
        """An assigned beta successor inherits its alpha predecessor and optional imported style work."""
        ledger = self.checkpointed_read_transition()
        _ = self.git("branch", "style/main", self.initial_tip)
        ledger.set_tip(self.initial_tip, "style/main")
        if not merge_predecessor:
            self.write(self.sources[0], "pub fn predecessor_work() {}\n")
            checkpoint = self.commit("Checkpoint predecessor before its merge")
            ledger.ticket_checkpoint("1001", checkpoint)
        rule = ledger.ticket_open(ticket_owner_id("read"))[0]["rules"][0]
        ledger.ticket_add("1002", ticket_owner_id("read"), "read", "names", "crates/beta", [self.sources[2]], [rule])
        ledger.ticket_assign("1002", "main")
        _ = ledger.ticket_base("1002")
        if merge_predecessor:
            _ = ledger.ticket_merge("1001")
        style_tip = self.initial_tip
        if import_docs:
            self.write("docs/another-unit.md", "Another unit's merged notes.\n")
            style_tip = self.commit("Other unit's style work arrives by fast-forward")
            _ = self.git("branch", "-f", "style/main", style_tip)
        return ledger, style_tip

    def test_last_issued_ticket_kind_ignores_queued_rows_and_a_late_predecessor_merge(self) -> None:
        ledger = self.checkpointed_read_transition()
        unit = ticket_owner_id("read")
        other = ticket_owner_id("modules")
        read = ledger.ticket_get("1001")["rules"][0]
        self.assertIsInstance(ledger.last_issued_ticket_kind(other), style_ledger.NoIssuedTicket)
        self.assertEqual(ledger.last_issued_ticket_kind(unit), "read")

        structure = self.rule("structure", "tier: D\nfamily: modules\ninput_scope: file\n")
        path = self.sources[2]
        ledger.ticket_add("1002", unit, "structure", "modules", "crates/beta", [path], [structure],
                          cells=((structure, path),))
        ledger.ticket_assign("1002", "main")
        _ = ledger.ticket_merge("1001")
        ledger.ticket_add("1003", unit, "read", "names", "crates/alpha", [self.sources[0]], [read])
        ledger.ticket_add("1004", other, "read", "names", "crates/beta", [self.sources[3]], [read])
        ledger.ticket_assign("1004", "main")

        self.assertEqual(ledger.last_issued_ticket_kind(unit), "structure")
        self.assertEqual(ledger.last_issued_ticket_kind(other), "read")

    def test_successor_gate_ignores_docs_imported_by_a_style_fast_forward(self) -> None:
        ledger, _ = self.successor_after_style_fast_forward()
        self.write(self.sources[2], "pub fn successor_work() {}\n")
        _ = self.commit("Successor changes only its reserved source")
        ledger.check_ticket_pipeline("1002")
        self.assertEqual(ledger.ticket_open(ticket_owner_id("read"))[0]["id"], "1002")

    def test_successor_own_commit_on_a_predecessor_path_is_refused(self) -> None:
        ledger, _ = self.successor_after_style_fast_forward(import_docs=False, merge_predecessor=False)
        self.write(self.sources[0], "pub fn overlapping_work() {}\n")
        _ = self.commit("Successor changes a path its predecessor protects")
        with self.assertRaisesRegex(style_ledger.LedgerError, "overlap:.*" + self.sources[0]):
            ledger.check_ticket_pipeline("1002")

    def test_successor_disjoint_commit_excludes_its_unmerged_predecessors_commits(self) -> None:
        ledger, _ = self.successor_after_style_fast_forward(import_docs=False, merge_predecessor=False)
        self.write(self.sources[2], "pub fn successor_work() {}\n")
        _ = self.commit("Successor builds on an unmerged predecessor with disjoint work")
        ledger.check_ticket_pipeline("1002")
        self.assertEqual({ticket["state"] for ticket in ledger.ticket_open(ticket_owner_id("read"))}, {"checkpointed", "assigned"})

    def test_set_tip_accepts_a_successor_that_imported_another_units_docs(self) -> None:
        ledger, style_tip = self.successor_after_style_fast_forward()
        ledger.set_tip(style_tip, "style/main")
        self.assertEqual(ledger.synced_commit(), style_tip)


    def repaired_read_checkpoint(self) -> tuple[style_ledger.Ledger, str]:
        ledger = self.checkpointed_read_transition()
        self.write(self.sources[0], "pub fn value() -> u32 { 2 }\nmod a; mod b; mod c; mod other;\n")
        repair = self.commit("Repair the checkpointed ticket")
        _ = self.cli("ticket", "checkpoint", "--id", "1001", "--commit", repair)
        return ledger, repair

    def test_recheckpoint_racing_merge_rechecks_repair_containment_before_writing(self) -> None:
        ledger = self.checkpointed_read_transition()
        _ = self.git("branch", "style/main", self.initial_tip)
        ledger.set_tip(self.initial_tip, "style/main")
        self.write(self.sources[0], "pub fn value() -> u32 { 2 }\nmod a; mod b; mod c; mod other;\n")
        repair = self.commit("Repair while the previous checkpoint merges")
        style_tip = ledger._style_branch_tip  # pyright: ignore[reportPrivateUsage]
        repaired = False

        def repair_after_branch_read() -> tuple[str, str]:
            nonlocal repaired
            with closing(sqlite3.connect(ledger.database)) as connection:
                # A second writer must be able to take the lock during the Git proof.
                _ = connection.execute("BEGIN IMMEDIATE")
            tip = style_tip()
            if not repaired:
                repaired = True
                ledger.ticket_checkpoint("1001", repair)
            return tip

        with mock.patch.object(ledger, "_style_branch_tip", side_effect=repair_after_branch_read):
            with self.assertRaisesRegex(style_ledger.LedgerError,
                                        f"1001: checkpoint {repair[:7]} is not on refs/heads/style/main"):
                _ = ledger.ticket_merge("1001")
        ticket, = ledger.ticket_open(ticket_owner_id("read"))
        self.assertEqual((ticket["state"], ticket["checkpoint"]), ("checkpointed", repair))
        _ = self.git("branch", "-f", "style/main", repair)
        _ = ledger.ticket_merge("1001")
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT state,checkpoint FROM tickets WHERE id='1001'").fetchone(),
                             ("merged", repair))

    def test_recheckpoint_descendant_repair_moves_checkpoint_and_restamps(self) -> None:
        ledger, repair = self.repaired_read_checkpoint()
        self.assertEqual(ledger.ticket_open(ticket_owner_id("read"))[0]["checkpoint"], repair)
        latest = ledger.latest_ticket_judgments("1001")
        self.assertEqual({(judgment.path, judgment.commit) for judgment in latest},
                         {(path, repair) for path in self.sources[:2]})
        ledger.set_tip(repair, "main")
        self.assertEqual(self.states(self.rule("read"))[self.sources[0]], "current")
        with closing(sqlite3.connect(ledger.database)) as connection:
            commits = cast(list[tuple[str, int]], connection.execute(
                'SELECT "commit",COUNT(*) FROM judgments WHERE ticket=? GROUP BY "commit"',
                ("1001",)).fetchall())
        self.assertEqual(dict(commits), {self.initial_tip: 2, repair: 2})

    def test_recheckpoint_non_descendant_keeps_checkpoint_and_restamps(self) -> None:
        ledger, repair = self.repaired_read_checkpoint()
        _ = self.git("checkout", "-q", "-b", "other", self.initial_tip)
        self.write(self.sources[0], "pub fn unrelated() {}\n")
        unrelated = self.commit("An unrelated checkpoint")
        before = self.ledger_contents(ledger)
        with self.assertRaisesRegex(style_ledger.LedgerError, f"1001: checkpointed at {repair}"):
            ledger.ticket_checkpoint("1001", unrelated)
        self.assertEqual(self.ledger_contents(ledger), before)

    def test_recheckpoint_repair_must_be_on_the_assigned_branch(self) -> None:
        ledger, repair = self.repaired_read_checkpoint()
        _ = self.git("checkout", "-q", "-b", "other")
        self.write("README.md", "Repair on another branch\n")
        other = self.commit("A descendant outside the ticket branch")
        before = self.ledger_contents(ledger)
        with self.assertRaisesRegex(style_ledger.LedgerError, f"checkpoint {other[:7]} is not on refs/heads/main"):
            ledger.ticket_checkpoint("1001", other)
        self.assertEqual(self.ledger_contents(ledger), before)
        self.assertEqual(ledger.ticket_open(ticket_owner_id("read"))[0]["checkpoint"], repair)
        _ = self.git("branch", "-f", "main", other)
        ledger.ticket_checkpoint("1001", other)
        self.assertEqual(ledger.ticket_open(ticket_owner_id("read"))[0]["checkpoint"], other)

    def test_recheckpoint_merged_repair_refuses_a_later_descendant(self) -> None:
        ledger, repair = self.repaired_read_checkpoint()
        _ = ledger.ticket_merge("1001")
        self.write("README.md", "Too late for a repair\n")
        later = self.commit("After merge")
        before = self.ledger_contents(ledger)
        with self.assertRaisesRegex(style_ledger.LedgerError, "cannot become checkpointed from merged"):
            ledger.ticket_checkpoint("1001", later)
        self.assertEqual(self.ledger_contents(ledger), before)
        with closing(sqlite3.connect(ledger.database)) as connection:
            stored = cast(tuple[str], connection.execute("SELECT checkpoint FROM tickets WHERE id='1001'").fetchone())
        self.assertEqual(stored, (repair,))


    def test_recheckpoint_repair_preserves_adds_and_refuses_reservations(self) -> None:
        ledger, repair = self.repaired_read_checkpoint()
        ledger.ticket_checkpoint("1001", repair, "held-run", "7")
        self.write("README.md", "Another repair\n")
        later = self.commit("Repair with the reservation still held")
        before = self.ledger_contents(ledger)
        with self.assertRaisesRegex(style_ledger.LedgerError, "checkpointed holding the reservation of phase 7 in held-run"):
            ledger.ticket_checkpoint("1001", later, "held-run", "8")
        self.assertEqual(self.ledger_contents(ledger), before)
        ledger.ticket_checkpoint("1001", later)
        self.assertEqual(self.ticket_row("1001"), ("checkpointed", "held-run", "7"))
        self.write("README.md", "Last repair\n")
        last = self.commit("Repair naming the same reservation")
        ledger.ticket_checkpoint("1001", last, "held-run", "7")
        self.assertEqual(ledger.ticket_open(ticket_owner_id("read"))[0]["checkpoint"], last)
        self.assertEqual(self.ticket_row("1001"), ("checkpointed", "held-run", "7"))


    def test_transition_audit_empty_first_checkpoint_is_not_an_exact_repeat(self) -> None:
        ledger = self.ledger()
        rule = self.rule("read")
        self.add_ticket("1001", [rule], unit="read")
        ledger.ticket_assign("1001", "main")
        with mock.patch.object(style_ledger, "_git", side_effect=self.git_read_failure()) as git:
            with self.assertRaisesRegex(style_ledger.LedgerError, "ticket 1001 checkpoint: git rev-parse failed"):
                ledger.ticket_checkpoint("1001", "")
            self.assertEqual(git.call_args, mock.call(self.repo, "rev-parse", "--verify", "^{commit}"))
        self.assertEqual(ledger.ticket_open(ticket_owner_id("read"))[0]["state"], "assigned")

    def test_transition_audit_queued_proposal_gate_keeps_pipeline_validation(self) -> None:
        ledger, _ = self.widen_ticket()
        with (mock.patch.object(ledger, "_check_ticket_pipelines") as proof,
              mock.patch.object(style_ledger, "_git") as git):
            ledger.check_ticket_pipeline("1")
            proof.assert_called_once_with(style_unit_id("names"))
            git.assert_not_called()


    def test_transition_audit_merge_predecessor_state_precedes_git(self) -> None:
        ledger = self.checkpointed_read_transition()
        rule = ledger.ticket_open(ticket_owner_id("read"))[0]["rules"][0]
        ledger.ticket_add("1002", ticket_owner_id("read"), "read", "names", "crates/beta", [self.sources[2]], [rule])
        ledger.ticket_assign("1002", "main")
        self.record(rule, self.sources[2], self.initial_tip, ticket="1002")
        ledger.ticket_checkpoint("1002", self.initial_tip)
        with mock.patch.object(style_ledger, "_git", side_effect=self.git_read_failure()) as git:
            with self.assertRaisesRegex(style_ledger.LedgerError, "waiting for predecessor 1001"):
                _ = ledger.ticket_merge("1002")
            git.assert_not_called()


    def test_ticket_assignment_with_an_unreadable_successor_branch_fails_closed_with_context(self) -> None:
        rule = self.rule("read")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        self.add_ticket("1001", [rule], unit="read")
        self.add_ticket("1002", [rule], unit="read")
        ledger.ticket_assign("1001", "main")
        for path in self.sources[:2]:
            self.record(rule, path, self.initial_tip, ticket="1001")
        ledger.ticket_checkpoint("1001", self.initial_tip)
        refused = self.cli("ticket", "assign", "--id", "1002", "--branch", "missing-branch", success=False)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("ticket 1002 assign: git rev-parse failed", refused.stderr)
        self.assertNotIn("fatal:", refused.stderr)
        self.assertEqual([ticket["id"] for ticket in ledger.queued_tickets(ticket_owner_id("read"))], ["1002"])
        self.assertEqual([ticket["id"] for ticket in ledger.ticket_open(ticket_owner_id("read"))], ["1001"])

    def test_ticket_resume_transitions_repeats_and_rejected_skips(self) -> None:
        rule_id = self.rule("read")
        _ = self.cli("set-tip", "--tip", self.initial_tip, "--style-branch", "main")
        self.add_ticket("1001", [rule_id], unit="read")
        self.add_ticket("1001", [rule_id], unit="read")
        self.assertEqual(self.cli("ticket", "open", "--unit", "read").stdout.strip(), "")
        skipped = self.cli("ticket", "checkpoint", "--id", "1001", "--commit", self.initial_tip, success=False)
        self.assertEqual(skipped.returncode, 2)
        self.assertIn("queued", skipped.stderr)
        for _ in range(2):
            _ = self.cli("ticket", "assign", "--id", "1001", "--branch", "sample-style-read")
        self.assertIn("1001", self.cli("ticket", "open", "--unit", "read").stdout)
        for path in self.sources[:2]:
            self.record(rule_id, path, self.initial_tip, ticket="1001")
        for _ in range(2):
            _ = self.cli("ticket", "checkpoint", "--id", "1001", "--commit", self.initial_tip)
        self.assertIn("1001", self.cli("ticket", "open", "--unit", "read").stdout)
        backward = self.cli("ticket", "assign", "--id", "1001", "--branch", "sample-style-read", success=False)
        self.assertEqual(backward.returncode, 2)
        self.assertIn("checkpointed", backward.stderr)
        for _ in range(2):
            _ = self.cli("ticket", "merge", "--id", "1001")
        self.assertEqual(self.cli("ticket", "open", "--unit", "read").stdout.strip(), "")
        dropped_final = self.cli("ticket", "drop", "--id", "1001", success=False)
        self.assertEqual(dropped_final.returncode, 2)
        self.assertIn("merged", dropped_final.stderr)


    def test_reconcile_new_style_branch_syncs_at_its_commit_before_the_branch_point(self) -> None:
        _ = self.rule("read")
        self.write("crates/beta/src/style.rs", "pub fn style_input() {}\n")
        style_tip = self.commit("Create the style branch input")
        _ = self.git("branch", "style/main")
        self.write("crates/beta/src/new.rs", "pub fn new_input() {}\n")
        branch_tip = self.commit("Advance branch point before style reconciliation")
        ledger = self.ledger()
        for previous_branch in ("", "style/previous"):
            with self.subTest(previous_branch=previous_branch):
                if previous_branch:
                    ledger.set_tip(self.initial_tip, previous_branch)
                else:
                    ledger.set_tip(self.initial_tip)

                changes = ledger.reconcile("main", "style/main")

                self.assertEqual(changes, ("style branch refs/heads/style/main",))
                self.assertEqual(ledger.summary().synced_tip, style_tip)
                paths = {cell.path for cell in ledger.cells()}
                self.assertIn("crates/beta/src/style.rs", paths)
                self.assertNotIn("crates/beta/src/new.rs", paths)
                self.assertEqual(self.git("rev-parse", "refs/heads/style/main"), style_tip)
                self.assertEqual(self.git("rev-parse", "main"), branch_tip)
                with closing(sqlite3.connect(ledger.database)) as connection:
                    stored = cast(tuple[str, str], connection.execute("SELECT tip,style_branch FROM sync").fetchone())
                self.assertEqual(stored, (style_tip, "refs/heads/style/main"))

    def test_reconcile_missing_style_branch_uses_the_branch_point_commit(self) -> None:
        _ = self.rule("read")
        self.write("crates/beta/src/new.rs", "pub fn new_input() {}\n")
        branch_tip = self.commit("Advance branch point without a style branch")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "style/previous")

        changes = ledger.reconcile("main", "style/main")

        self.assertEqual(changes, ("style branch refs/heads/style/main",))
        self.assertEqual(ledger.summary().synced_tip, branch_tip)
        self.assertIn("crates/beta/src/new.rs", {cell.path for cell in ledger.cells()})
        with closing(sqlite3.connect(ledger.database)) as connection:
            stored = cast(tuple[str, str], connection.execute("SELECT tip,style_branch FROM sync").fetchone())
        self.assertEqual(stored, (branch_tip, "refs/heads/style/main"))
        self.assertNotIn("refs/heads/style/main", self.git("for-each-ref", "--format=%(refname)"))

    def test_reconcile_uses_the_pushed_tip_when_the_style_branch_is_missing(self) -> None:
        _ = self.rule("read")
        origin = self.root / "origin.git"
        _ = self.git("init", "-q", "--bare", str(origin))
        _ = self.git("remote", "add", "origin", str(origin))
        _ = self.git("push", "-q", "origin", "main")
        self.write(self.sources[0], "pub fn unpushed() {}\n")
        _ = self.commit("Unpushed branch-point work")
        ledger = self.ledger()

        _ = ledger.reconcile("main", "style/main")

        self.assertEqual(ledger.summary().synced_tip, self.initial_tip)

    def test_origin_without_a_tracking_ref_refuses_to_use_the_local_branch_point(self) -> None:
        origin = self.root / "origin.git"
        _ = self.git("init", "-q", "--bare", str(origin))
        _ = self.git("remote", "add", "origin", str(origin))
        with self.assertRaisesRegex(style_ledger.LedgerError, "origin.*refs/remotes/origin/main.*fetch"):
            _ = self.ledger().reconcile("main", "style/main")

    def test_reconcile_matching_style_branch_preserves_an_older_synced_tip(self) -> None:
        _ = self.rule("read")
        _ = self.git("branch", "style/main")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "style/main")
        before = ledger.synced_at()
        self.write("crates/beta/src/new.rs", "pub fn new_input() {}\n")
        _ = self.commit("Advance branch point after the existing sync")

        self.assertEqual(ledger.reconcile("main", "refs/heads/style/main"), ())

        self.assertEqual(ledger.summary().synced_tip, self.initial_tip)
        self.assertEqual(ledger.synced_at(), before)
        self.assertNotIn("crates/beta/src/new.rs", {cell.path for cell in ledger.cells()})

    def test_assigned_ticket_resumes_until_its_recorded_branch_is_deleted(self) -> None:
        rule_id = self.rule("read")
        self.set_tip(self.initial_tip)
        _ = self.git("branch", "style/main")
        _ = self.git("branch", "sample-style-names")
        self.add_ticket("1", [rule_id], unit="names")
        missing = self.cli("ticket", "assign", "--id", "1", success=False)
        self.assertEqual(missing.returncode, 2)
        self.assertIn("--branch", missing.stderr)
        self.assertEqual(self.cli("ticket", "open", "--unit", "names").stdout.strip(), "")

        _ = self.cli("ticket", "assign", "--id", "1", "--branch", "sample-style-names")
        opened = self.cli("ticket", "open", "--unit", "names").stdout
        ticket = cast(style_ledger.TicketRecord, json.loads(opened))
        self.assertEqual(ticket["branch"], "refs/heads/sample-style-names")
        _ = self.cli("ticket", "assign", "--id", "1", "--branch", "refs/heads/sample-style-names")
        self.assertEqual(self.cli("ticket", "open", "--unit", "names").stdout, opened)
        refused = self.cli("ticket", "assign", "--id", "1", "--branch", "other-branch", success=False)
        self.assertEqual(refused.returncode, 2)
        self.assertIn(ticket["branch"], refused.stderr)

        alive = self.cli("reconcile", "--branch-point", "main", "--style-branch", "style/main")
        self.assertNotIn("1", alive.stdout)
        self.assertEqual(self.cli("ticket", "open", "--unit", "names").stdout, opened)
        _ = self.git("branch", "-D", "sample-style-names")
        deleted = self.cli("reconcile", "--branch-point", "main", "--style-branch", "style/main")
        self.assertIn("ticket 1: assigned -> dropped", deleted.stdout)
        self.assertEqual(self.cli("ticket", "open", "--unit", "names").stdout.strip(), "")
        with closing(sqlite3.connect(self.root / "state/sample/ledger.sqlite")) as connection:
            stored = cast(tuple[str, str], connection.execute(
                "SELECT state,branch FROM tickets WHERE id='1'",
            ).fetchone())
        self.assertEqual(stored, ("dropped", ticket["branch"]))

    def test_ticket_drop_from_each_nonfinal_state_and_repeat(self) -> None:
        rule_id = self.rule("read")
        self.set_tip(self.initial_tip)
        for index, state in enumerate(("queued", "assigned", "checkpointed"), 1):
            with self.subTest(state=state):
                unit = f"reader{index}"
                ticket = str(index)
                self.add_ticket(ticket, [rule_id], unit=unit)
                if state != "queued":
                    _ = self.cli("ticket", "assign", "--id", ticket, "--branch", f"sample-style-{unit}")
                if state == "checkpointed":
                    for path in self.sources[:2]:
                        self.record(rule_id, path, self.initial_tip, ticket=ticket)
                    _ = self.cli("ticket", "checkpoint", "--id", ticket, "--commit", self.initial_tip)
                for _ in range(2):
                    _ = self.cli("ticket", "drop", "--id", ticket)
                refused = self.cli("ticket", "assign", "--id", ticket, "--branch", f"sample-style-{unit}", success=False)
                self.assertEqual(refused.returncode, 2)
                self.assertIn("dropped", refused.stderr)
                self.assertEqual(self.cli("ticket", "open", "--unit", unit).stdout.strip(), "")

    def test_ticket_pins_rule_text_and_refuses_a_mismatched_judgment(self) -> None:
        rule_id = self.rule("read")
        self.set_tip(self.initial_tip)
        old_blob = self.blob(rule_id)
        self.add_ticket("1001", [rule_id])
        rule_path = self.rule_dir / "read.md"
        _ = rule_path.write_text(rule_path.read_text() + "New requirement\n")
        new_blob = self.blob(rule_id)
        self.add_ticket("1001", [rule_id])

        refused_old = self.cli("record", "--rule", rule_id, "--path", self.sources[0], "--commit", self.initial_tip,
                               "--rule-blob", old_blob, "--verdict", "clean", "--ticket", "1001", "--worker", "test", success=False)
        self.assertIn("rule body changed", refused_old.stderr)
        _ = self.cli(
            "record", "--rule", rule_id, "--path", self.sources[1], "--commit", self.initial_tip,
            "--verdict", "clean", "--ticket", "1001", "--worker", "test", success=False,
        )

        self.assertEqual(self.states(rule_id)[self.sources[0]], "open")
        self.assertEqual(self.states(rule_id)[self.sources[1]], "open")
        refused = self.cli(
            "record", "--rule", rule_id, "--path", self.sources[0], "--commit", self.initial_tip,
            "--rule-blob", new_blob, "--verdict", "clean", "--ticket", "1001", "--worker", "test",
            success=False,
        )
        self.assertEqual(refused.returncode, 2)
        self.assertIn(rule_id, refused.stderr)
        self.assertEqual(self.states(rule_id)[self.sources[0]], "open")
        unpinned = self.cli(
            "record", "--rule", rule_id, "--path", self.sources[2], "--commit", self.initial_tip,
            "--verdict", "clean", "--ticket", "external", "--worker", "test", success=False,
        )
        self.assertEqual(unpinned.returncode, 2)
        self.assertEqual(self.states(rule_id)[self.sources[2]], "open")
        with closing(sqlite3.connect(self.root / "state/sample/ledger.sqlite")) as connection:
            pins = cast(list[tuple[str]], connection.execute("SELECT rule_blobs FROM tickets WHERE id='1001'").fetchall())
        self.assertEqual(cast(dict[str, str], json.loads(pins[0][0])), {rule_id: old_blob})

    def test_listed_and_structure_tickets_keep_their_payloads_and_one_resume_point(self) -> None:
        write_style_units(self.repo / ".git/style-production.md",
                          tuple(replace(row, unit="listed") if row.unit == "names" else row for row in DEFAULT_STYLE_ASSIGNMENTS))
        listed = self.rule(
            "listed", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
            + "  kind: regex\n  pattern: value\n  surface: whole\n",
        )
        structure = self.rule("structure", "tier: D\nfamily: modules\n")
        self.set_tip(self.initial_tip)
        sites = [{"path": self.sources[0], "line": 1, "text": "pub fn value() -> u32 { 1 }"}]
        _ = self.cli(
            "ticket", "add", "--id", "6001", "--unit", "listed", "--kind", "listed",
            "--family", "names", "--crate", "crates/alpha", "--files", json.dumps([self.sources[0]]),
            "--rules", json.dumps([listed]), "--rule", listed, "--sites", json.dumps(sites),
        )
        _ = self.cli("ticket", "assign", "--id", "6001", "--branch", "sample-style-listed")
        self.record(listed, self.sources[0], self.initial_tip, ticket="6001")
        self.assertEqual(self.states(listed)[self.sources[0]], "current")
        self.add_ticket("6002", [structure], kind="structure", unit="listed")
        refused = self.cli("ticket", "assign", "--id", "6002", "--branch", "sample-style-structure", success=False)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("6001", refused.stderr)
        with closing(sqlite3.connect(self.root / "state/sample/ledger.sqlite")) as connection:
            stored = cast(list[tuple[str, str, str, str]], connection.execute(
                "SELECT kind,rule,files,sites FROM tickets WHERE id='6001'",
            ).fetchall())[0]
        self.assertEqual(stored[:2], ("listed", listed))
        self.assertEqual(cast(list[str], json.loads(stored[2])), [self.sources[0]])
        self.assertEqual(cast(list[dict[str, object]], json.loads(stored[3])), sites)
        _ = self.cli("ticket", "drop", "--id", "6001")
        _ = self.cli("ticket", "assign", "--id", "6002", "--branch", "sample-style-structure")
        self.assertIn("6002", self.cli("ticket", "open", "--unit", "listed").stdout)

    def test_ticket_pins_uncovered_parent_and_refuses_unknown_or_unclassified_ids(self) -> None:
        partial = self.rule(
            "partial", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
            + "  kind: regex\n  pattern: absent_marker\n  surface: partial\n  uncovered: other names\n",
        )
        legacy = self.rule("legacy", "mechanism: llm\n")
        self.set_tip(self.initial_tip)
        uncovered = partial + "#uncovered"
        self.add_ticket("1001", [uncovered])
        self.record(uncovered, self.sources[0], self.initial_tip, ticket="1001")
        self.assertEqual(self.states(uncovered)[self.sources[0]], "current")
        for invalid in (legacy, "global:rust/missing.md"):
            with self.subTest(rule=invalid):
                refused = self.cli(
                    "ticket", "add", "--id", "1002", "--unit", "read", "--kind", "read",
                    "--family", "names", "--crate", "crates/alpha", "--files", json.dumps([self.sources[0]]),
                    "--rules", json.dumps([invalid]), success=False,
                )
                self.assertEqual(refused.returncode, 2)
                self.assertIn(invalid, refused.stderr)

    def test_processed_tips_survive_reopen_without_marking_seen_as_done(self) -> None:
        self.set_tip(self.initial_tip)
        for _ in range(2):
            self.assertEqual(self.cli("tip", "seen", "--tip", self.initial_tip).stdout.strip(), "new")
        for _ in range(2):
            _ = self.cli("tip", "done", "--tip", self.initial_tip)
        self.assertEqual(self.cli("tip", "seen", "--tip", self.initial_tip).stdout.strip(), "seen")
        _ = self.git("commit", "--allow-empty", "-q", "-m", "New tip with same tree")
        self.assertEqual(self.cli("tip", "seen", "--tip", "HEAD").stdout.strip(), "new")

    def test_migration_23_preserves_processed_tips_as_linted(self) -> None:
        database = self.root / "legacy.sqlite"
        with closing(sqlite3.connect(database)) as connection, connection:
            for number, migration in sorted(style_ledger.MIGRATIONS.items()):
                if number < 23:
                    _ = connection.executescript(migration)
            _ = connection.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (22)")
            _ = connection.execute("INSERT INTO processed_tips VALUES (?,?)", (self.initial_tip, "2026-10-27"))
        with style_ledger.Ledger(self.repo, database) as ledger:
            self.assertEqual(ledger.tip_seen(self.initial_tip), "linted")
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT * FROM processed_tips").fetchone(),
                             (self.initial_tip, "2026-10-27", "linted"))

    def test_handoffs_require_ancestry_and_keep_sent_items_pending(self) -> None:
        self.set_tip(self.initial_tip)
        _ = self.git("checkout", "-q", "-b", "style/main")
        self.write(self.sources[0], "pub fn corrected() {}\n")
        checkpoint = self.commit("Style checkpoint")
        _ = self.cli("reconcile", "--branch-point", "main", "--style-branch", "style/main")
        for _ in range(2):
            _ = self.cli("handoff", "add", "--checkpoint", checkpoint)
        refused = self.cli("handoff", "merged", "--checkpoint", checkpoint, success=False)
        self.assertEqual(refused.returncode, 2)
        for _ in range(2):
            _ = self.cli("handoff", "send", "--checkpoint", checkpoint, "--to", "parent")
        self.assertIn(checkpoint, self.cli("handoff", "pending").stdout)
        self.assertEqual(self.summary_report()["waiting_to_merge_back"], 1)
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "--no-ff", "-q", "style/main", "-m", "Integrate style")
        merge_commit = self.git("rev-parse", "HEAD")
        for _ in range(2):
            _ = self.cli("handoff", "merged", "--checkpoint", checkpoint, "--merge-commit", merge_commit)
        self.assertEqual(self.cli("handoff", "pending").stdout.strip(), "no pending hand-offs")
        backward = self.cli("handoff", "send", "--checkpoint", checkpoint, "--to", "parent", success=False)
        self.assertEqual(backward.returncode, 2)
        self.assertIn("merged", backward.stderr)

    def test_handoff_merged_takes_a_pending_row_once_the_branch_point_contains_it(self) -> None:
        """A queued notice left the row pending and its merge was refused (cargo-liner, 2026-10-27)."""
        self.set_tip(self.initial_tip)
        _ = self.git("checkout", "-q", "-b", "style/main")
        self.write(self.sources[0], "pub fn corrected() {}\n")
        checkpoint = self.commit("Style checkpoint")
        _ = self.cli("reconcile", "--branch-point", "main", "--style-branch", "style/main")
        _ = self.cli("handoff", "add", "--checkpoint", checkpoint)
        refused = self.cli("handoff", "merged", "--checkpoint", checkpoint, success=False)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("hand-off is not merged into main", refused.stderr)
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "--no-ff", "-q", "style/main", "-m", "Integrate style")
        merge_commit = self.git("rev-parse", "HEAD")
        _ = self.cli("handoff", "merged", "--checkpoint", checkpoint)
        with closing(sqlite3.connect(self.root / "state/sample/ledger.sqlite")) as connection:
            stored = cast(tuple[str, str, str], connection.execute(
                "SELECT state,merge_commit,sent_to FROM handoffs WHERE checkpoint=?", (checkpoint,),
            ).fetchone())
        self.assertEqual(stored, ("merged", merge_commit, ""))

    def test_handoff_merged_preserves_supplied_later_merge_evidence(self) -> None:
        self.set_tip(self.initial_tip)
        _ = self.git("checkout", "-q", "-b", "style/main")
        self.write(self.sources[0], "pub fn first_fix() {}\n")
        checkpoint = self.commit("First style checkpoint")
        _ = self.cli("reconcile", "--branch-point", "main", "--style-branch", "style/main")
        _ = self.cli("handoff", "add", "--checkpoint", checkpoint)
        _ = self.cli("handoff", "send", "--checkpoint", checkpoint, "--to", "parent")
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "--no-ff", "-q", "style/main", "-m", "Integrate first checkpoint")
        first_merge = self.git("rev-parse", "HEAD")
        _ = self.git("checkout", "-q", "style/main")
        self.write(self.sources[2], "pub fn second_fix() {}\n")
        _ = self.commit("Second style checkpoint")
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "--no-ff", "-q", "style/main", "-m", "Integrate second checkpoint")
        second_merge = self.git("rev-parse", "HEAD")

        _ = self.cli("handoff", "merged", "--checkpoint", checkpoint, "--merge-commit", second_merge)

        with closing(sqlite3.connect(self.root / "state/sample/ledger.sqlite")) as connection:
            stored = cast(tuple[str, str], connection.execute(
                "SELECT state,merge_commit FROM handoffs WHERE checkpoint=?", (checkpoint,),
            ).fetchone())
        self.assertNotEqual(first_merge, second_merge)
        self.assertEqual(stored, ("merged", second_merge))

    def test_reconcile_and_handoff_merged_accept_only_a_pushed_branch_point_merge(self) -> None:
        origin = self.root / "origin.git"
        _ = self.git("init", "-q", "--bare", str(origin))
        _ = self.git("remote", "add", "origin", str(origin))
        _ = self.git("push", "-q", "origin", "main")
        _ = self.git("checkout", "-q", "-b", "style/main")
        self.write(self.sources[0], "pub fn corrected() {}\n")
        checkpoint = self.commit("Style checkpoint")
        ledger = self.ledger()
        _ = ledger.reconcile("refs/heads/main", "style/main")
        ledger.handoff_add(checkpoint)
        ledger.handoff_send(checkpoint, "parent")
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "--no-ff", "-qm", "Unpushed integration", "style/main")
        merge_commit = self.git("rev-parse", "HEAD")

        self.assertEqual(ledger.reconcile("refs/heads/main", "style/main"), ())
        self.assertEqual(ledger.pending_handoffs()[0]["state"], "sent")
        for evidence in ("", merge_commit):
            with self.subTest(evidence=evidence):
                with self.assertRaisesRegex(style_ledger.LedgerError, "hand-off is not merged"):
                    ledger.handoff_merged(checkpoint, evidence)
        _ = self.git("push", "-q", "origin", "main")
        ledger.handoff_merged(checkpoint)

        self.assertEqual(ledger.pending_handoffs(), ())
        with closing(sqlite3.connect(ledger.database)) as connection:
            stored = cast(tuple[str], connection.execute(
                "SELECT merge_commit FROM handoffs WHERE checkpoint=?", (checkpoint,),
            ).fetchone())
        self.assertEqual(stored, (merge_commit,))

    def test_reconcile_fast_forward_evidence_stops_at_the_pushed_tip(self) -> None:
        origin = self.root / "origin.git"
        _ = self.git("init", "-q", "--bare", str(origin))
        _ = self.git("remote", "add", "origin", str(origin))
        _ = self.git("push", "-q", "origin", "main")
        _ = self.git("checkout", "-q", "-b", "style/main")
        self.write(self.sources[0], "pub fn corrected() {}\n")
        checkpoint = self.commit("Style checkpoint")
        ledger = self.ledger()
        _ = ledger.reconcile("main", "style/main")
        ledger.handoff_add(checkpoint)
        ledger.handoff_send(checkpoint, "parent")
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "--ff-only", "-q", "style/main")
        _ = self.git("push", "-q", "origin", "main")
        self.write("README.md", "Unpushed product work.\n")
        _ = self.commit("Advance only local branch point")

        self.assertEqual(ledger.reconcile("main", "style/main"), (f"hand-off {checkpoint}: sent -> merged",))

        with closing(sqlite3.connect(ledger.database)) as connection:
            stored = cast(tuple[str], connection.execute(
                "SELECT merge_commit FROM handoffs WHERE checkpoint=?", (checkpoint,),
            ).fetchone())
        self.assertEqual(stored, (checkpoint,))

    def test_reconcile_recovers_merged_handoff_ticket_and_missing_unit_branch(self) -> None:
        rule_id = self.rule("read")
        self.set_tip(self.initial_tip)
        _ = self.git("checkout", "-q", "-b", "style/main")
        self.write(self.sources[0], "pub fn first_fix() {}\n")
        merged_checkpoint = self.commit("First style checkpoint")
        self.add_ticket("45001", [rule_id], unit="worker")
        _ = self.git("branch", "sample-style-worker", merged_checkpoint)
        _ = self.cli("ticket", "assign", "--id", "45001", "--branch", "sample-style-worker")
        for path in self.sources[:2]:
            self.record(rule_id, path, merged_checkpoint, ticket="45001")
        _ = self.cli("ticket", "checkpoint", "--id", "45001", "--commit", merged_checkpoint)
        ledger = self.ledger()
        ledger.ticket_add("30001", ticket_owner_id("vanished"), "read", "names", "crates/beta",
                          [self.sources[2]], [rule_id])
        _ = self.cli("ticket", "assign", "--id", "30001", "--branch", "sample-style-vanished")
        _ = self.git("branch", "sample-style-live", merged_checkpoint)
        ledger.ticket_add("46001", ticket_owner_id("live"), "read", "names", "crates/beta",
                          [self.sources[3]], [rule_id])
        _ = self.cli("ticket", "assign", "--id", "46001", "--branch", "sample-style-live")
        _ = self.cli("handoff", "add", "--checkpoint", merged_checkpoint)
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "--no-ff", "-q", "style/main", "-m", "Integrate first checkpoint")
        first_merge = self.git("rev-parse", "HEAD")
        _ = self.git("checkout", "-q", "style/main")
        self.write(self.sources[2], "pub fn second_fix() {}\n")
        unmerged_checkpoint = self.commit("Second style checkpoint")
        _ = self.cli("handoff", "add", "--checkpoint", unmerged_checkpoint)

        result = self.cli("reconcile", "--branch-point", "main", "--style-branch", "style/main")

        self.assertIn(merged_checkpoint, result.stdout)
        self.assertIn("45001", result.stdout)
        self.assertIn("30001", result.stdout)
        self.assertIn(unmerged_checkpoint, self.cli("handoff", "pending").stdout)
        self.assertNotIn(merged_checkpoint, self.cli("handoff", "pending").stdout)
        with closing(sqlite3.connect(self.root / "state/sample/ledger.sqlite")) as connection:
            tickets = cast(list[tuple[str, str]], connection.execute("SELECT id,state FROM tickets ORDER BY id").fetchall())
            handoffs = cast(list[tuple[str, str, str]], connection.execute(
                "SELECT checkpoint,state,merge_commit FROM handoffs WHERE checkpoint=?", (merged_checkpoint,),
            ).fetchall())
            sync = cast(list[tuple[str, str]], connection.execute("SELECT tip,style_branch FROM sync").fetchall())
        self.assertEqual(tickets, [("30001", "dropped"), ("45001", "merged"), ("46001", "assigned")])
        self.assertEqual(handoffs, [(merged_checkpoint, "merged", first_merge)])
        self.assertEqual(sync, [(unmerged_checkpoint, "refs/heads/style/main")])
        self.assertEqual(self.cli("reconcile", "--branch-point", "main", "--style-branch", "style/main").stdout.strip(), "")

    def test_reconcile_bootstraps_an_unsynced_ledger_and_preserves_stored_tip(self) -> None:
        _ = self.rule("read")
        _ = self.git("branch", "style/main")
        _ = self.cli("reconcile", "--branch-point", "main", "--style-branch", "style/main")
        report = self.summary_report()
        self.assertEqual(report["synced_tip"], self.initial_tip)
        self.write(self.sources[0], "pub fn product_change() {}\n")
        _ = self.commit("Advance branch point")
        _ = self.cli("reconcile", "--branch-point", "main", "--style-branch", "style/main")
        self.assertEqual(self.summary_report()["synced_tip"], self.initial_tip)

    def test_rule_edit_during_pinning_rolls_back_ticket_and_all_its_texts(self) -> None:
        first = self.rule("first")
        second = self.rule("second")
        ledger = self.ledger()
        catalog = rules.load_rules(self.repo)

        def catalog_then_edit(repo: Path) -> tuple[rules.Rule, ...]:
            self.assertEqual(repo, self.repo)
            path = self.rule_dir / "second.md"
            _ = path.write_text(path.read_text() + "Concurrent edit\n")
            return catalog

        with mock.patch.object(rules, "load_rules", side_effect=catalog_then_edit) as load:
            with self.assertRaisesRegex(style_ledger.ChangedBeforeLock, second + ": rule changed while pinning; rerun"):
                ledger.ticket_add("1001", ticket_owner_id("read"), "read", "names", "crates/alpha", list(self.sources[:2]), [first, second])
        self.assertEqual(load.call_count, 3)
        self.assertEqual(ledger.queued_tickets(ticket_owner_id("read")), ())
        with closing(sqlite3.connect(ledger.database)) as connection:
            texts = cast(list[tuple[str]], connection.execute("SELECT blob FROM rule_texts").fetchall())
        self.assertEqual(texts, [])

    def test_rule_edit_during_one_pinning_attempt_pins_the_edited_text(self) -> None:
        rule = self.rule("first")
        ledger = self.ledger()
        path = self.rule_dir / "first.md"
        catalog = rules.load_rules(self.repo)
        original = rules.load_rules

        def edit_once(repo: Path | None) -> tuple[rules.Rule, ...]:
            if repo == self.repo and not path.read_text().endswith("Concurrent edit\n"):
                _ = path.write_text(path.read_text() + "Concurrent edit\n")
                return catalog
            return original(repo)

        with mock.patch.object(rules, "load_rules", side_effect=edit_once) as load:
            ledger.ticket_add("1001", ticket_owner_id("read"), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        self.assertEqual(load.call_count, 2)
        pinned, = ledger.pinned_rule_texts("1001")
        self.assertEqual(pinned.text, path.read_bytes())

    def test_ticket_start_is_recorded_once_and_survives_reopening_and_branch_deletion(self) -> None:
        rule = self.rule("read")
        _ = self.git("branch", "demo-style-names")
        with style_ledger.open_ledger(self.repo) as ledger:
            ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha",
                              list(self.sources[:2]), [rule])
            with self.assertRaisesRegex(style_ledger.LedgerError, "cannot record start commit in state queued"):
                _ = ledger.ticket_base("1")
            ledger.ticket_assign("1", "demo-style-names")
            self.assertEqual(ledger.ticket_base("1"), self.initial_tip)
            self.assertEqual(ledger.ticket_origin("1"), style_ledger.SelectedByCoverage(self.initial_tip))

        self.write(self.sources[0], "pub fn changed() {}\n")
        advanced = self.commit("Advance unit branch")
        _ = self.git("branch", "-f", "demo-style-names", advanced)
        with style_ledger.open_ledger(self.repo) as ledger:
            self.assertEqual(ledger.ticket_base("1"), self.initial_tip)
            self.assertEqual(ledger.ticket_origin("1"), style_ledger.SelectedByCoverage(self.initial_tip))
            self.assertEqual(ledger.ticket_open(ticket_owner_id("names"))[0]["base"], self.initial_tip)
            ledger.ticket_drop("1")
        _ = self.git("branch", "-D", "demo-style-names")
        with style_ledger.open_ledger(self.repo) as ledger:
            self.assertEqual(ledger.ticket_base("1"), self.initial_tip)
        self.assertEqual(self.git("for-each-ref", "refs/style-tickets"), "")

    def test_unit_rename_keeps_tickets_and_history_under_the_fixed_owner(self) -> None:
        first = self.fixed_style_units()[0]
        rule = self.rule("read")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        files = list(self.sources[:2])
        for number in (8, 9, 1, 2):
            ledger.ticket_add(str(number), str(first.id), "read", "names", "crates/alpha", files, [rule])
        ledger.ticket_assign("8", "main")
        for path in files:
            self.record(rule, path, self.initial_tip, ticket="8")
        ledger.ticket_checkpoint("8", self.initial_tip)
        _ = ledger.ticket_merge("8")
        ledger.ticket_drop("9")
        ledger.ticket_assign("2", "main")
        _ = ledger.hold(rule, files[0], 1, "pub fn old() {}", "rename", "old", "fresh", self.blob(rule), "2")
        ledger.record_candidate("2", files[0], 1, "Check public names.")
        _ = ledger.ticket_yield("2", files[1])
        ledger.wait_for_sync(str(first.id))
        before = ledger.database.read_bytes()

        _ = staff.rename(first.id, "renamed-names")

        self.assertEqual(ledger.database.read_bytes(), before)
        reader = self.ledger()
        self.assertEqual([ticket["id"] for ticket in reader.queued_tickets(str(first.id))], ["1"])
        self.assertEqual([ticket["id"] for ticket in reader.ticket_open(str(first.id))], ["2"])
        self.assertEqual(reader.ticket_get("8")["state"], "merged")
        self.assertEqual(reader.ticket_get("9")["state"], "dropped")
        self.assertEqual([wait.unit for wait in reader.sync_waits()], [str(first.id)])

    def test_unit_rename_keeps_checkpoint_merge_evidence(self) -> None:
        first = self.fixed_style_units()[0]
        rule = self.rule("read")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("1", str(first.id), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        ledger.ticket_assign("1", "main")
        for path in self.sources[:2]:
            self.record(rule, path, self.initial_tip, ticket="1")
        ledger.ticket_checkpoint("1", self.initial_tip)
        before = ledger.ticket_open(str(first.id))[0]
        _ = staff.rename(first.id, "renamed-names")
        self.assertEqual(self.ledger().ticket_open(str(first.id))[0], before)
        self.assertEqual(ledger.next_ticket_id(), "2")

    def test_numeric_ticket_owners_keep_their_work_separate(self) -> None:
        first, second = self.fixed_style_units()
        rule = self.rule("read")
        ledger = self.ledger()
        files = list(self.sources[:2])
        ledger.ticket_add("1", str(first.id), "read", "names", "crates/alpha", files, [rule])
        ledger.ticket_add("2", str(second.id), "read", "names", "crates/alpha", files, [rule])
        ledger.wait_for_sync(str(first.id))
        ledger.wait_for_sync(str(second.id))
        before = ledger.database.read_bytes()
        _ = staff.rename(first.id, "renamed-names")
        self.assertEqual(ledger.database.read_bytes(), before)
        self.assertEqual([ticket["id"] for ticket in ledger.queued_tickets(str(first.id))], ["1"])
        self.assertEqual([ticket["id"] for ticket in ledger.queued_tickets(str(second.id))], ["2"])
        self.assertEqual({wait.unit for wait in ledger.sync_waits()}, {str(first.id), str(second.id)})

    def test_unknown_ticket_owner_cannot_claim_work(self) -> None:
        first = self.fixed_style_units()[0]
        rule = self.rule("read")
        ledger = self.ledger()
        ledger.ticket_add("1", str(first.id), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        before = ledger.database.read_bytes()
        with self.assertRaisesRegex(style_ledger.LedgerError, "ownership.*unavailable"):
            ledger.ticket_add("2", ticket_owner_id("missing-owner"), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        self.assertEqual(ledger.database.read_bytes(), before)

    def test_staff_id_migration_rolls_back_ticket_updates_when_wait_update_fails(self) -> None:
        first = self.fixed_style_units()[0]
        rule = self.rule("read")
        ledger = self.ledger()
        ledger.ticket_add("1", str(first.id), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        ledger.wait_for_sync(str(first.id))
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET unit=?", (first.name,))
            _ = connection.execute("UPDATE sync_waits SET unit=?", (first.name,))
            _ = connection.execute("CREATE TRIGGER reject_wait_move BEFORE UPDATE OF unit ON sync_waits "
                                   + "BEGIN SELECT RAISE(ABORT, 'wait move rejected'); END")
        before = ledger.database.read_bytes()
        with self.assertRaises((sqlite3.Error, style_ledger.LedgerError)):
            _ = ledger.migrate_staff_ids()
        self.assertEqual(ledger.database.read_bytes(), before)

    def test_numeric_ticket_repeat_keeps_payload_and_rejects_other_payloads(self) -> None:
        first = self.fixed_style_units()[0]
        rule = self.rule("read")
        ledger = self.ledger()
        files = list(self.sources[:2])
        ledger.ticket_add("7", str(first.id), "read", "names", "crates/alpha", files, [rule])
        before = ledger.queued_tickets(str(first.id))
        _ = staff.rename(first.id, "renamed-names")
        ledger.ticket_add("7", str(first.id), "read", "names", "crates/alpha", files, [rule])
        self.assertEqual(ledger.queued_tickets(str(first.id)), before)
        with self.assertRaises(style_ledger.LedgerError):
            ledger.ticket_add("7", str(first.id), "read", "names", "crates/beta", files, [rule])
        with self.assertRaises(style_ledger.LedgerError):
            ledger.ticket_add("renamed-names-8", str(first.id), "read", "names", "crates/alpha", files, [rule])
        self.assertEqual(ledger.next_ticket_id(), "8")

    def test_unit_rename_keeps_history_and_wait_without_current_tickets(self) -> None:
        first = self.fixed_style_units()[0]
        rule = self.rule("read")
        ledger = self.ledger()
        ledger.ticket_add("4", str(first.id), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        ledger.ticket_drop("4")
        ledger.wait_for_sync(str(first.id))
        before = ledger.sync_waits()[0]
        _ = staff.rename(first.id, "renamed-names")
        self.assertEqual(self.ledger().sync_waits()[0], before)
        self.assertEqual(ledger.ticket_get("4")["unit"], str(first.id))
        self.assertEqual(ledger.next_ticket_id(), "5")

    def test_migration_cli_reports_changes_then_unchanged(self) -> None:
        first = self.fixed_style_units()[0]
        rule = self.rule("read")
        ledger = self.ledger()
        ledger.ticket_add("1", str(first.id), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET unit=?", (first.name,))
        moved = self.cli("migrate-staff-ids")
        self.assertIn(str(ledger.database), moved.stdout)
        before = ledger.database.read_bytes()
        repeated = self.cli("migrate-staff-ids")
        self.assertEqual(repeated.stdout.strip(), "unchanged")
        self.assertEqual(ledger.database.read_bytes(), before)

    def test_next_ticket_id_never_reuses_merged_or_dropped_numbers(self) -> None:
        rule = self.rule("read")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        self.assertEqual(ledger.next_ticket_id(), "1")
        for number in (9, 11):
            ledger.ticket_add(f"{number}", ticket_owner_id("names"), "read", "names", "crates/alpha",
                              list(self.sources[:2]), [rule])
        ledger.ticket_drop("9")
        ledger.ticket_assign("11", "main")
        for path in self.sources[:2]:
            self.record(rule, path, self.initial_tip, ticket="11")
        ledger.ticket_checkpoint("11", self.initial_tip)
        _ = ledger.ticket_merge("11")
        self.assertEqual(ledger.next_ticket_id(), "12")
        ledger.ticket_add("12", ticket_owner_id("names"), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        self.assertEqual(self.ledger().next_ticket_id(), "13")

    def test_queued_tickets_are_only_the_units_unassigned_work_in_creation_order(self) -> None:
        rule = self.rule("read")
        ledger = self.ledger()
        with mock.patch.object(style_ledger, "_now", side_effect=[
            "2026-10-16T10:00:00+00:00", "2026-10-16T10:00:01+00:00", "2026-10-16T10:00:02+00:00",
        ]):
            for number in (2, 1, 3):
                ledger.ticket_add(f"{1000 + number}", ticket_owner_id("read"), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        ledger.ticket_assign("1003", "main")
        ledger.ticket_add("5001", ticket_owner_id("other"), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        self.assertEqual([ticket["id"] for ticket in ledger.queued_tickets(ticket_owner_id("read"))], ["1002", "1001"])
        ledger.ticket_drop("1002")
        self.assertEqual([ticket["id"] for ticket in self.ledger().queued_tickets(ticket_owner_id("read"))], ["1001"])

    def test_structure_ticket_keeps_sites_and_pins_their_rule_text(self) -> None:
        rule = self.rule(
            "structure", "tier: D\nfamily: modules\ncandidates:\n  kind: regex\n  pattern: value\n"
            + "  surface: partial\n  uncovered: crate structure\n",
        )
        sites: list[dict[str, object]] = [{"rule": rule, "path": self.sources[0], "line": 1, "text": "pub fn value() {}"}]
        ledger = self.ledger()
        ledger.ticket_add("3001", ticket_owner_id("modules"), "structure", "modules", "crates/alpha",
                          list(self.sources[:2]), [rule], sites=sites)
        ticket, = ledger.queued_tickets(ticket_owner_id("modules"))
        self.assertEqual((ticket["sites"], ticket["rule"]), (sites, ""))
        pinned, = ledger.pinned_rule_texts(ticket["id"])
        self.assertEqual((pinned.rule_id, pinned.text), (rule, (self.rule_dir / "structure.md").read_bytes()))

    def test_handoff_reroute_preserves_creation_and_rejects_invalid_states(self) -> None:
        ledger = self.ledger()
        ledger.handoff_add(self.initial_tip)
        pending = ledger.pending_handoffs()[0]
        refused = self.cli("handoff", "reroute", "--checkpoint", self.initial_tip, "--to", "new", success=False)
        self.assertEqual(refused.returncode, 2)
        self.assertTrue(refused.stderr.strip().endswith("; use handoff send"), refused.stderr)
        ledger.handoff_send(self.initial_tip, "old")
        sent = ledger.pending_handoffs()[0]
        with mock.patch.object(style_ledger, "_now", return_value="2099-01-01T00:00:00+00:00"):
            ledger.handoff_reroute(self.initial_tip, "new")
        rerouted = ledger.pending_handoffs()[0]
        self.assertEqual((rerouted["checkpoint"], rerouted["state"], rerouted["sent_to"], rerouted["created_at"]),
                         (self.initial_tip, "sent", "new", pending["created_at"]))
        self.assertNotEqual(rerouted["updated_at"], sent["updated_at"])
        _ = self.cli("handoff", "reroute", "--checkpoint", self.initial_tip, "--to", "new")
        self.assertEqual(ledger.pending_handoffs()[0], rerouted)
        resend = self.cli("handoff", "send", "--checkpoint", self.initial_tip, "--to", "third", success=False)
        self.assertEqual(resend.returncode, 2)
        _ = self.cli("reconcile", "--branch-point", "main", "--style-branch", "main")
        merged = self.cli("handoff", "reroute", "--checkpoint", self.initial_tip, "--to", "third", success=False)
        self.assertEqual(merged.returncode, 2)
        self.assertIn("merged", merged.stderr)
        _ = self.git("commit", "--allow-empty", "-qm", "Unknown handoff")
        unknown = self.cli("handoff", "reroute", "--checkpoint", "HEAD", "--to", "third", success=False)
        self.assertEqual(unknown.returncode, 2)
        self.assertIn("unknown", unknown.stderr.lower())

    def test_sync_waits_survive_reopen_keep_first_time_and_clear_only_the_named_unit(self) -> None:
        ledger = self.ledger()
        with mock.patch.object(style_ledger, "_now", return_value="2026-01-02T00:00:00+00:00"):
            ledger.wait_for_sync(ticket_owner_id("types"))
            ledger.wait_for_sync(ticket_owner_id("names"))
        first_wait = next(wait for wait in ledger.sync_waits() if wait.unit == style_unit_id("names"))
        with mock.patch.object(style_ledger, "_now", return_value="2026-01-03T00:00:00+00:00"):
            ledger.wait_for_sync(ticket_owner_id("names"))
            ledger.wait_for_sync(ticket_owner_id("modules"))
        with style_ledger.open_ledger(self.repo) as reopened:
            repeated_wait = next(wait for wait in reopened.sync_waits() if wait.unit == style_unit_id("names"))
            self.assertEqual(repeated_wait.token, first_wait.token)
            self.assertEqual([(wait.unit, wait.since) for wait in reopened.sync_waits()], [
                *sorted((
                    (style_unit_id("names"), "2026-01-02T00:00:00+00:00"),
                    (style_unit_id("types"), "2026-01-02T00:00:00+00:00"),
                )),
                (style_unit_id("modules"), "2026-01-03T00:00:00+00:00"),
            ])
            reopened.clear_sync_wait(ticket_owner_id("types"))
            reopened.clear_sync_wait(ticket_owner_id("types"))
        self.assertEqual([wait.unit for wait in ledger.sync_waits()], [style_unit_id("names"), style_unit_id("modules")])

    def test_existing_ledger_migrates_sync_waits_without_losing_tickets(self) -> None:
        rule = self.rule("read")
        self.set_tip(self.initial_tip)
        self.add_ticket("1001", [rule])
        database = self.ledger().database
        with closing(sqlite3.connect(database)) as connection:
            _ = connection.execute("DROP TABLE IF EXISTS sync_waits")
            _ = connection.execute("DROP TABLE IF EXISTS ticket_yields")
            _ = connection.execute("DROP TABLE IF EXISTS ticket_widened_paths")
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
            _ = connection.execute("ALTER TABLE tickets DROP COLUMN reservation_session_dir")
            _ = connection.execute("ALTER TABLE tickets DROP COLUMN reservation_phase")
            _ = connection.execute("ALTER TABLE processed_tips DROP COLUMN reason")
            _ = connection.execute("DROP TABLE refill_results")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN built_at")
            remove_generation_schema(connection)
            _ = connection.execute("UPDATE schema_version SET version=6")
            connection.commit()
        with style_ledger.open_ledger(self.repo) as migrated:
            migrated.wait_for_sync(ticket_owner_id("names"))
            self.assertEqual([wait.unit for wait in migrated.sync_waits()], [style_unit_id("names")])
            self.assertEqual(migrated.queued_tickets(ticket_owner_id("read"))[0]["id"], "1001")
            self.assertEqual(migrated.summary().synced_tip, self.initial_tip)

    def test_ticket_merge_requires_checkpoint_on_the_stored_style_branch(self) -> None:
        rule = self.rule("read")
        _ = self.git("branch", "style/main")
        _ = self.cli("set-tip", "--tip", self.initial_tip, "--style-branch", "style/main")
        self.add_ticket("1001", [rule])
        _ = self.cli("ticket", "assign", "--id", "1001", "--branch", "main")
        self.write(self.sources[0], "pub fn fixed() {}\n")
        checkpoint = self.commit("Unit checkpoint")
        for path in self.sources[:2]:
            self.record(rule, path, checkpoint, ticket="1001")
        _ = self.cli("ticket", "checkpoint", "--id", "1001", "--commit", checkpoint)
        ledger = self.ledger()
        with self.assertRaisesRegex(style_ledger.LedgerError,
                                    f"1001: checkpoint {checkpoint[:7]} is not on refs/heads/style/main"):
            _ = ledger.ticket_merge("1001")
        self.assertEqual(ledger.ticket_open(ticket_owner_id("read"))[0]["state"], "checkpointed")
        _ = self.git("branch", "-f", "style/main", checkpoint)
        _ = ledger.ticket_merge("1001")
        self.assertEqual(ledger.ticket_open(ticket_owner_id("read")), ())
        with closing(sqlite3.connect(self.ledger().database)) as connection:
            self.assertEqual(connection.execute("SELECT state FROM tickets WHERE id='1001'").fetchone(), ("merged",))


if __name__ == "__main__":
    _ = unittest.main()
