"""Held findings, outside-rename authority, decisions, and waivers."""

from __future__ import annotations

from scripts.style import style_reader
from scripts.style.style_reader_test_support import candidates, latest_held
from scripts.style.test_ledger_revision import MIGRATIONS
from scripts.style.ledger_test_support import merged_not_built, ticket_owner_id

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Literal, cast, final
from unittest import mock
from scripts.lib import build_folders
from scripts.style import style_ledger
from scripts.style import rules
from scripts.style.approved_renames import AppliedInCode, Folder, NoAppliedCheck, NoOuterBindingBlock, RenameNotApplied
from scripts.style import declarations

from scripts.style.ledger_test_support import (remove_generation_schema, LedgerTestCase, PARENT_FILE, MOVED_FILE, TWIN_FILE, PARENT, style_unit_id)


@final
class StyleLedgerFindingsTests(LedgerTestCase):
    @unittest.skipUnless(os.environ.get("STYLE_TEST_FINDING_BINARY"), "requires the verified cargo-style binary")
    def test_held_built_proofs_match_at_checkpoint_after_revert(self) -> None:
        original = "fn run(old: usize, other: usize) { take(old); take(other); }\n"
        ledger, issue, _ = self.binding_ticket(original, ((1, "old", "first"), (1, "other", "second")))
        self.write(self.sources[0], original.replace("old", "first").replace("other", "second"))
        checkpoint = self.commit("Apply both ticket renames")
        self.write(self.sources[0], original)
        tip = self.commit("Revert both ticket renames")
        ledger.set_tip(tip, "main")
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET state='merged',checkpoint=? WHERE id='1'", (checkpoint,))
        ids = tuple(finding.finding_id for finding in ledger.proposal_findings(issue))
        self.assertEqual(len(ids), 2)

        fixed_time = "2026-10-27T10:00:00+00:00"
        for at_merge in (False, True):
            with self.subTest(at_merge=at_merge):
                readings: list[tuple[style_ledger.HeldFinding, ...]] = []
                for source in ("first", "repeat"):
                    copy = self.root / f"held-built-{at_merge}-{source}.sqlite"
                    style_ledger.backup_ledger(ledger.database, copy)
                    with (mock.patch.object(style_ledger, "_now", return_value=fixed_time),
                          style_ledger.Ledger(self.repo, copy) as reading):
                        if at_merge:
                            _ = reading.mark_built_at_merge(ids, checkpoint, style_ledger.NotReadByPerson())
                        else:
                            for identity in ids:
                                reading.mark_built(identity)
                        readings.append(reading.proposal_findings(issue))
                self.assertEqual(readings[1], readings[0])
                self.assertTrue(all(isinstance(finding.state, style_ledger.Built) for finding in readings[0]))

    @unittest.skipUnless(os.environ.get("STYLE_TEST_FINDING_BINARY"), "requires the verified cargo-style binary")
    def test_held_built_proofs_match_before_a_first_sync(self) -> None:
        ledger, identity, _, _ = self.checkpointed_type_findings()
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("DELETE FROM sync")
        for source in ("first", "repeat"):
            with self.subTest(source=source):
                copy = self.root / f"first-sync-{source}.sqlite"
                style_ledger.backup_ledger(ledger.database, copy)
                with (style_ledger.Ledger(self.repo, copy) as reading):
                    reading.mark_built(identity)
                    finding, = reading.named_held((identity,))
                    self.assertIsInstance(finding.state, style_ledger.Built)

    def release_ticket(self) -> tuple[style_ledger.Ledger, str, str]:
        source = "fn run() {\n    let old = 1;\n    let missing = old + 1;\n}\n"
        ledger, issue, _ = self.binding_ticket(source, ((2, "old", "number"), (3, "missing", "replacement")))
        by_line = {finding.line: finding.finding_id for finding in ledger.proposal_findings(issue)}
        return ledger, by_line[2], by_line[3]

    def test_migration_and_per_finding_release_are_atomic_idempotent_and_leave_decisions_filed(self) -> None:
        ledger, kept, refused = self.release_ticket()
        _ = ledger.bulk_release("1", {refused: "not located"})
        self.assertEqual(ledger.ticket_get("1")["finding_ids"], [kept])
        finding, = ledger.named_held((refused,))
        self.assertIsInstance(finding.state, style_ledger.Filed)
        self.assertIsInstance(finding.build_ticket, style_ledger.NoBuildTicket)
        rows = ledger.bulk_refusals("1")
        self.assertEqual((rows[0].finding_id, rows[0].ticket, rows[0].reason), (refused, "1", "not located"))
        self.assertTrue(rows[0].at)
        ticket_before = ledger.ticket_get("1")
        self.assertEqual(ledger.bulk_release("1", {refused: "different"}), rows)
        self.assertEqual(ledger.ticket_get("1"), ticket_before)
        with self.assertRaises(style_ledger.LedgerError):
            _ = ledger.bulk_release("1", {kept: "would release", "unknown": "not owned"})
        self.assertEqual(ledger.ticket_get("1"), ticket_before)
        remaining, = ledger.named_held((kept,))
        self.assertIsInstance(remaining.state, style_ledger.Filed)
        self.assertEqual(remaining.build_ticket, style_ledger.BuildTicket("1"))
        self.assertEqual(ledger.bulk_refusals("1"), rows)
        _ = ledger.bulk_release("1", {kept: "all refused"})
        self.assertEqual(ledger.ticket_get("1")["finding_ids"], [])
        released, = ledger.named_held((kept,))
        self.assertIsInstance(released.state, style_ledger.Filed)
        self.assertIsInstance(released.build_ticket, style_ledger.NoBuildTicket)
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT MAX(version) FROM schema_version").fetchone()[0],
                             max(MIGRATIONS))

    def test_release_requires_assigned_proposal_and_nonempty_reason(self) -> None:
        ledger, kept, _ = self.release_ticket()
        with self.assertRaises(style_ledger.LedgerError):
            _ = ledger.bulk_release("1", {kept: " "})
        ledger.ticket_drop("1")
        with self.assertRaises(style_ledger.LedgerError):
            _ = ledger.bulk_release("1", {kept: "stale"})
        self.assertEqual(ledger.bulk_refusals("1"), ())

    def test_existing_database_gets_the_refusal_migration(self) -> None:
        ledger = self.ledger()
        with closing(sqlite3.connect(ledger.database)) as connection:
            _ = connection.execute("DROP TABLE bulk_refusals")
            _ = connection.execute("DROP TABLE refill_results")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN built_at")
            remove_generation_schema(connection)
            _ = connection.execute("UPDATE schema_version SET version=23")
            connection.commit()
        with style_ledger.Ledger(self.repo, ledger.database) as upgraded:
            self.assertEqual(upgraded.bulk_refusals("1"), ())
        # The refusal migration also accepts an existing refusal table.
        with closing(sqlite3.connect(ledger.database)) as connection:
            _ = connection.execute("DROP TABLE refill_results")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN built_at")
            remove_generation_schema(connection)
            _ = connection.execute("UPDATE schema_version SET version=23")
            connection.commit()
        with style_ledger.Ledger(self.repo, ledger.database) as replayed:
            self.assertEqual(replayed.bulk_refusals("1"), ())

    def test_current_parameters_control_every_ledger_built_boundary(self) -> None:
        from scripts.style.test_approved_renames import PARAMETER_CHANGES
        for label, source, current, blocked in PARAMETER_CHANGES:
            for boundary in ("ticket_merge", "mark_built", "mark_built_at_merge"):
                for clear_base in (False, True):
                    if boundary == "ticket_merge" and clear_base:
                        continue
                    with self.subTest(parameter=label, boundary=boundary, clear_base=clear_base):
                        case = StyleLedgerFindingsTests()
                        case.setUp()
                        try:
                            ledger, issue, _ = case.binding_ticket(source, ((2, "g", "checkout_info"),))
                            finding, = ledger.proposal_findings(issue)
                            case.write(case.sources[0], current)
                            build_base = case.commit("Change the outer parameter before the build")
                            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                                _ = connection.execute("UPDATE tickets SET base=? WHERE id='1'", (build_base,))
                            case.write(case.sources[0], current.replace("|g| g", "|checkout_info| checkout_info"))
                            checkpoint = case.commit("Rename after changing the outer parameter")
                            ledger.set_tip(checkpoint, "main")
                            ledger.ticket_checkpoint("1", checkpoint)
                            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                                if clear_base:
                                    _ = connection.execute("UPDATE tickets SET base='' WHERE id='1'")
                                if boundary != "ticket_merge":
                                    _ = connection.execute("UPDATE tickets SET state='merged' WHERE id='1'")
                            ledger = case.ledger()
                            def build() -> None:
                                if boundary == "ticket_merge":
                                    refused = merged_not_built(ledger.ticket_merge("1"))
                                    if blocked:
                                        self.assertEqual(len(refused), 1)
                                        self.assertIsInstance(refused[0].cause, style_ledger.OuterBindingBlocked)
                                    else:
                                        self.assertEqual(refused, ())
                                elif boundary == "mark_built":
                                    ledger.mark_built(finding.finding_id)
                                else:
                                    _ = ledger.mark_built_at_merge((finding.finding_id,), checkpoint,
                                                                  style_ledger.ReadByPerson("reader"))
                            if blocked and boundary != "ticket_merge":
                                with self.assertRaisesRegex(style_ledger.LedgerError, "blocked by outer binding"):
                                    build()
                            else:
                                try:
                                    build()
                                except style_ledger.LedgerError as error:
                                    self.fail(f"the current item must permit this build: {error}")
                            reopened, = case.ledger().proposal_findings(issue)
                            if blocked:
                                self.assertEqual(reopened.state, style_ledger.Filed(issue))
                                self.assertIsInstance(reopened.rename_disposition, style_ledger.OuterBindingBlocked)
                                assert isinstance(reopened.rename_disposition, style_ledger.OuterBindingBlocked)
                                self.assertEqual(reopened.rename_disposition.text, current.splitlines()[0])
                                before = ledger.database.read_bytes()
                                if boundary != "ticket_merge":
                                    with self.assertRaises(style_ledger.LedgerError):
                                        build()
                                    self.assertEqual(ledger.database.read_bytes(), before)
                            else:
                                self.assertIsInstance(reopened.state, style_ledger.Built)
                                self.assertIsInstance(reopened.rename_disposition, NoOuterBindingBlock)
                        finally:
                            case.tearDown()
                            case.doCleanups()

    @unittest.skipUnless(os.environ.get("STYLE_TEST_FINDING_BINARY"), "requires the verified cargo-style binary")
    def test_bulk_release_matches_local_rename_refusals(self) -> None:
        from scripts.style.test_approved_renames import PARAMETER_CHANGES
        for label, original, current, blocked in PARAMETER_CHANGES:
            with self.subTest(parameter=label):
                case = StyleLedgerFindingsTests()
                case.setUp()
                try:
                    ledger, issue, _ = case.binding_ticket(original, ((2, "g", "checkout_info"),))
                    finding, = ledger.proposal_findings(issue)
                    case.write(case.sources[0], current)
                    _ = case.commit("Change the parameter before release")
                    for variant in ("current", "unproved"):
                        if variant == "unproved":
                            case.write(case.sources[0], "#[inject] " + current)
                            _ = case.commit("Add an attribute before release")
                        readings: list[style_ledger.HeldFinding] = []
                        for source in ("first", "repeat"):
                            copy = case.root / f"release-{variant}-{source}.sqlite"
                            style_ledger.backup_ledger(ledger.database, copy)
                            with (style_ledger.Ledger(case.repo, copy) as reading):
                                released = reading.bulk_release("1", {finding.finding_id: "execution failed"})
                                self.assertEqual(len(released), 1)
                                reopened, = reading.proposal_findings(issue)
                                readings.append(reopened)
                        self.assertEqual(readings[0], readings[1])
                        if variant == "unproved":
                            self.assertIsInstance(readings[0].rename_disposition, style_ledger.OuterBindingUnproved)
                        elif blocked:
                            self.assertIsInstance(readings[0].rename_disposition, style_ledger.OuterBindingBlocked)
                        else:
                            self.assertIsInstance(readings[0].rename_disposition, NoOuterBindingBlock)
                finally:
                    case.tearDown()
                    case.doCleanups()

    def test_bulk_release_records_only_current_parameter_blockers(self) -> None:
        from scripts.style.test_approved_renames import PARAMETER_CHANGES
        for label, source, current, blocked in PARAMETER_CHANGES:
            with self.subTest(parameter=label):
                case = StyleLedgerFindingsTests()
                case.setUp()
                try:
                    ledger, issue, _ = case.binding_ticket(source, ((2, "g", "checkout_info"),))
                    finding, = ledger.proposal_findings(issue)
                    case.write(case.sources[0], current)
                    _ = case.commit("Change the current outer parameter before release")
                    reasons = {finding.finding_id: "release for a separate execution failure"}
                    released = ledger.bulk_release("1", reasons)
                    self.assertEqual(len(released), 1)
                    reopened, = case.ledger().proposal_findings(issue)
                    self.assertEqual(reopened.state, style_ledger.Filed(issue))
                    self.assertIsInstance(reopened.build_ticket, style_ledger.NoBuildTicket)
                    if blocked:
                        self.assertIsInstance(reopened.rename_disposition, style_ledger.OuterBindingBlocked)
                        assert isinstance(reopened.rename_disposition, style_ledger.OuterBindingBlocked)
                        self.assertEqual(reopened.rename_disposition.text, current.splitlines()[0])
                    else:
                        self.assertIsInstance(reopened.rename_disposition, NoOuterBindingBlock)
                    before = ledger.database.read_bytes()
                    self.assertEqual(ledger.bulk_release("1", reasons), released)
                    self.assertEqual(ledger.database.read_bytes(), before)
                finally:
                    case.tearDown()
                    case.doCleanups()

    def test_unread_local_body_refuses_every_built_boundary_after_a_signature_change(self) -> None:
        from scripts.style.test_approved_renames import UNREAD_LOCAL_BODIES
        for label, source in UNREAD_LOCAL_BODIES:
            for clear_base in (False, True):
                with self.subTest(body=label, clear_base=clear_base):
                    case = StyleLedgerFindingsTests()
                    case.setUp()
                    try:
                        current = source.replace("label()", "label(extra: usize)").replace("|g| g", "|checkout_info| checkout_info")
                        case.assert_outer_scope_refuses_built(source, 2, "containing item body unread",
                                                             edited=current, clear_base=clear_base, unproved=True)
                    finally:
                        case.tearDown()
                        case.doCleanups()

    def test_proved_item_with_unread_body_passes_every_built_boundary(self) -> None:
        from scripts.style.test_approved_renames import UNREAD_ITEM_BODIES
        for label, source in UNREAD_ITEM_BODIES:
            with self.subTest(body=label):
                case = StyleLedgerFindingsTests()
                case.setUp()
                try:
                    ledger, issue, _ = case.binding_ticket(source, ((2, "g", "checkout_info"),))
                    finding, = ledger.proposal_findings(issue)
                    case.write(case.sources[0], source.replace("fn g(", "fn checkout_info("))
                    checkpoint = case.commit("Rename the item with an unread body")
                    ledger.set_tip(checkpoint, "main")
                    ledger.ticket_checkpoint("1", checkpoint)
                    refused = merged_not_built(ledger.ticket_merge("1"))
                    self.assertFalse(any(isinstance(row.cause, style_ledger.OuterBindingBlocked | style_ledger.OuterBindingUnproved)
                                         for row in refused), refused)
                    # Exercise each person-marked boundary even if merge's applied
                    # proof already built the item. Keep its merged ticket evidence.
                    for boundary in ("mark_built", "mark_built_at_merge"):
                        with self.subTest(boundary=boundary):
                            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                                _ = connection.execute("UPDATE held_findings SET state='filed',build_ticket='1' WHERE finding_id=?",
                                                       (finding.finding_id,))
                            ledger = case.ledger()
                            if boundary == "mark_built":
                                ledger.mark_built(finding.finding_id)
                            else:
                                built = ledger.mark_built_at_merge((finding.finding_id,), checkpoint, style_ledger.ReadByPerson("reader"))
                                self.assertEqual(tuple(row.finding_id for row in built), (finding.finding_id,))
                            self.assertIsInstance(case.ledger().proposal_findings(issue)[0].state, style_ledger.Built)
                finally:
                    case.tearDown()
                    case.doCleanups()

    def test_generic_parameters_refuse_every_built_boundary(self) -> None:
        from scripts.style.test_approved_renames import GENERIC_PARAMETER_BINDINGS
        self.assert_local_declarations_refuse_every_built_boundary(GENERIC_PARAMETER_BINDINGS)
        case = StyleLedgerFindingsTests()
        case.setUp()
        try:
            case.assert_nonlocal_declaration_builds("pub const g: usize = 1;\n", 1)
        finally:
            case.tearDown()
            case.doCleanups()

    def assert_local_declarations_refuse_every_built_boundary(self, forms: tuple[tuple[str, str], ...]) -> None:
        self.assert_a_true_field_keeps_its_nonlocal_build_path()
        for label, source in forms:
            with self.subTest(form=label):
                case = StyleLedgerFindingsTests()
                case.setUp()
                try:
                    ledger, issue, base = case.binding_ticket(source, ((2, "g", "checkout_info"),))
                    finding, = ledger.proposal_findings(issue)
                    with closing(sqlite3.connect(ledger.database)) as connection, connection:
                        _ = connection.execute("UPDATE tickets SET base='' WHERE id='1'")
                    ledger = case.ledger()
                    ledger.set_tip(base, "main")
                    ledger.ticket_checkpoint("1", base)
                    refused = merged_not_built(ledger.ticket_merge("1"))
                    self.assertEqual(len(refused), 1)
                    self.assertIsInstance(refused[0].cause, style_ledger.OuterBindingBlocked | style_ledger.OuterBindingUnproved)
                    assert isinstance(refused[0].cause, style_ledger.OuterBindingBlocked | style_ledger.OuterBindingUnproved)
                    reason = re.escape(refused[0].cause.reason)
                    with closing(sqlite3.connect(ledger.database)) as connection, connection:
                        _ = connection.execute("UPDATE held_findings SET build_ticket='1' WHERE finding_id=?",
                                               (finding.finding_id,))
                    for _ in range(2):
                        with self.assertRaisesRegex(style_ledger.LedgerError, reason):
                            _ = ledger.mark_built_at_merge((finding.finding_id,), base, style_ledger.ReadByPerson("reader"))
                        with self.assertRaisesRegex(style_ledger.LedgerError, reason):
                            ledger.mark_built(finding.finding_id)
                    reopened, = case.ledger().proposal_findings(issue)
                    self.assertEqual(reopened.state, style_ledger.Filed(issue))
                    self.assertIsInstance(reopened.rename_disposition, style_ledger.OuterBindingBlocked | style_ledger.OuterBindingUnproved)
                    before = ledger.database.read_bytes()
                    with self.assertRaises(style_ledger.LedgerError):
                        ledger.mark_built(finding.finding_id)
                    self.assertEqual(ledger.database.read_bytes(), before)
                finally:
                    case.tearDown()
                    case.doCleanups()

    def test_nested_field_expression_bindings_refuse_every_built_boundary(self) -> None:
        from scripts.style.test_approved_renames import FIELD_EXPRESSION_BINDINGS
        self.assert_local_declarations_refuse_every_built_boundary(FIELD_EXPRESSION_BINDINGS)

    def assert_a_true_field_keeps_its_nonlocal_build_path(self) -> None:
        from scripts.style.test_approved_renames import TRUE_FIELD_BINDING
        self.assert_nonlocal_declaration_builds(TRUE_FIELD_BINDING, 2)

    def assert_nonlocal_declaration_builds(self, source: str, line: int) -> None:
        ledger, issue, _ = self.binding_ticket(source, ((line, "g", "checkout_info"),))
        self.write(self.sources[0], source.replace("g:", "checkout_info:"))
        checkpoint = self.commit("Rename a direct field")
        ledger.set_tip(checkpoint, "main")
        ledger.ticket_checkpoint("1", checkpoint)
        _ = ledger.ticket_merge("1")
        finding, = ledger.proposal_findings(issue)
        built = ledger.mark_built_at_merge((finding.finding_id,), checkpoint, style_ledger.ReadByPerson("reader"))
        self.assertEqual(tuple(item.finding_id for item in built), (finding.finding_id,))
        self.assertIsInstance(ledger.proposal_findings(issue)[0].state, style_ledger.Built)

    def test_bulk_release_persists_terminal_admission_without_a_saved_build_base(self) -> None:
        source = "fn label(checkout_info: usize) {\n    map(|g| g + 1)\n}\n"
        ledger, issue, _ = self.binding_ticket(source, ((2, "g", "checkout_info"),))
        finding, = ledger.proposal_findings(issue)
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET base='' WHERE id='1'")
        ledger = self.ledger()
        reasons = {finding.finding_id: "outer binding admission refused"}
        _ = ledger.bulk_release("1", reasons)
        current, = self.ledger().proposal_findings(issue)
        self.assertEqual(current.state, style_ledger.Filed(issue))
        self.assertIsInstance(current.rename_disposition, style_ledger.OuterBindingBlocked)
        self.assertIsInstance(current.build_ticket, style_ledger.NoBuildTicket)
        before = ledger.database.read_bytes()
        _ = ledger.bulk_release("1", reasons)
        self.assertEqual(ledger.database.read_bytes(), before)

    def test_authoritative_anchor_matrix_at_every_built_boundary(self) -> None:
        from scripts.style.test_approved_renames import IDENTICAL_BINDING_ITEMS
        original = IDENTICAL_BINDING_ITEMS
        changed = original.replace("first()", "first(checkout_info: usize)").replace("|g| g", "|checkout_info| checkout_info", 1)
        reordered = changed[changed.index("fn second"):]+changed[:changed.index("fn second")]
        for probe in ("missing_anchor", "later_field", "later_item", "later_local", "removed", "raw_pair"):
            for boundary in ("ticket_merge", "mark_built", "mark_built_at_merge"):
                with self.subTest(probe=probe, boundary=boundary):
                    case = StyleLedgerFindingsTests()
                    case.setUp()
                    try:
                        source = original.replace("|g| g", "|r#g| r#g", 1) if probe == "raw_pair" else original
                        ledger, issue, _ = case.binding_ticket(source, ((2, "g", "checkout_info"),))
                        finding, = ledger.proposal_findings(issue)
                        edited = reordered if probe == "missing_anchor" else changed
                        if probe == "removed":
                            edited = original.replace("map(|g| g + 1)", "consume(42)", 1)
                        if probe == "raw_pair":
                            edited = source.replace("first()", "first(checkout_info: usize)")
                        case.write(case.sources[0], edited)
                        checkpoint = case.commit("Current snapshot must retain anchored local identity")
                        ledger.set_tip(checkpoint, "main")
                        # Comparison bases intentionally name another declaration at line two.
                        comparison = ""
                        if probe.startswith("later_"):
                            forms = {"later_field": "struct Other {\n    g: usize,\n}\n",
                                     "later_item": "mod other {\n    fn g() {}\n}\n",
                                     "later_local": "fn other() {\n    let g = 1;\n}\n"}
                            case.write(case.sources[0], forms[probe])
                            comparison = case.commit("Later build comparison coordinate is unrelated")
                            case.write(case.sources[0], edited)
                            checkpoint = case.commit("Restore current source after unrelated comparison")
                            ledger.set_tip(checkpoint, "main")
                        with closing(sqlite3.connect(ledger.database)) as connection, connection:
                            if probe == "missing_anchor":
                                _ = connection.execute("UPDATE held_findings SET anchor_commit='',ticket='unreadable-judgment' WHERE finding_id=?", (finding.finding_id,))
                            if probe == "raw_pair":
                                _ = connection.execute("UPDATE held_findings SET before='r#g' WHERE finding_id=?", (finding.finding_id,))
                            _ = connection.execute("UPDATE tickets SET base=? WHERE id='1'", (comparison,))
                        ledger = case.ledger()
                        ledger.ticket_checkpoint("1", checkpoint)
                        if boundary == "ticket_merge":
                            refused = merged_not_built(ledger.ticket_merge("1"))
                            self.assertEqual(len(refused), 1)
                            self.assertIsInstance(refused[0].cause, style_ledger.OuterBindingBlocked | style_ledger.OuterBindingUnproved)
                        else:
                            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                                _ = connection.execute("UPDATE tickets SET state='merged' WHERE id='1'")
                            ledger = case.ledger()
                            def build() -> None:
                                if boundary == "mark_built":
                                    ledger.mark_built(finding.finding_id)
                                else:
                                    _ = ledger.mark_built_at_merge((finding.finding_id,), checkpoint, style_ledger.ReadByPerson("reader"))
                            with self.assertRaises(style_ledger.LedgerError):
                                build()
                            before = ledger.database.read_bytes()
                            with self.assertRaises(style_ledger.LedgerError):
                                build()
                            self.assertEqual(ledger.database.read_bytes(), before)
                        current, = case.ledger().proposal_findings(issue)
                        self.assertEqual(current.state, style_ledger.Filed(issue))
                        self.assertIsInstance(current.rename_disposition, style_ledger.OuterBindingBlocked | style_ledger.OuterBindingUnproved)
                    finally:
                        case.tearDown()
                        case.doCleanups()

        self.assert_safe_anchored_person_build_needs_no_saved_build_base()

    def assert_safe_anchored_person_build_needs_no_saved_build_base(self) -> None:
        source = "fn label() {\n    map(|g| g + 1)\n}\n"
        ledger, issue, _ = self.binding_ticket(source, ((2, "g", "checkout_info"),))
        finding, = ledger.proposal_findings(issue)
        self.write(self.sources[0], source.replace("|g| g", "|checkout_info| checkout_info"))
        checkpoint = self.commit("Precisely applied rename with an independent judgment anchor")
        ledger.set_tip(checkpoint, "main")
        ledger.ticket_checkpoint("1", checkpoint)
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET base='',state='merged' WHERE id='1'")
        ledger = self.ledger()
        self.assertEqual(ledger.applied_check(finding, checkpoint), NoAppliedCheck("rename"))
        _ = ledger.mark_built_at_merge((finding.finding_id,), checkpoint, style_ledger.ReadByPerson("reader"))
        self.assertIsInstance(ledger.proposal_findings(issue)[0].state, style_ledger.Built)

    def test_identical_sibling_cannot_satisfy_current_admission_with_a_saved_base(self) -> None:
        from scripts.style.test_approved_renames import IDENTICAL_BINDING_ITEMS
        self.assert_outer_scope_refuses_built(
            IDENTICAL_BINDING_ITEMS, 2, "rename blocked by outer binding 'checkout_info' at line 1",
            edited=IDENTICAL_BINDING_ITEMS.replace("first()", "first(checkout_info: usize)").replace("|g| g", "|checkout_info| checkout_info", 1))

    def test_identical_sibling_cannot_satisfy_current_admission_without_a_saved_base(self) -> None:
        from scripts.style.test_approved_renames import IDENTICAL_BINDING_ITEMS
        self.assert_outer_scope_refuses_built(
            IDENTICAL_BINDING_ITEMS, 2, "rename blocked by outer binding 'checkout_info' at line 1", clear_base=True,
            edited=IDENTICAL_BINDING_ITEMS.replace("first()", "first(checkout_info: usize)").replace("|g| g", "|checkout_info| checkout_info", 1))

    def test_duplicate_item_path_refuses_every_built_boundary(self) -> None:
        from scripts.style.test_approved_renames import DUPLICATE_BINDING_ITEM_PATH
        self.assert_outer_scope_refuses_built(
            DUPLICATE_BINDING_ITEM_PATH, 2, "recorded item path is not unique in current source", unproved=True,
            edited=DUPLICATE_BINDING_ITEM_PATH.replace("|g| g", "|checkout_info| checkout_info", 1))

    def test_proven_capture_edits_build_at_each_built_boundary(self) -> None:
        from scripts.style.test_approved_renames import CAPTURE_BINDING_ITEM
        for boundary in ("ticket_merge", "mark_built", "mark_built_at_merge"):
            with self.subTest(boundary=boundary):
                case = StyleLedgerFindingsTests()
                case.setUp()
                try:
                    ledger, issue, _ = case.binding_ticket(CAPTURE_BINDING_ITEM, ((2, "g", "checkout_info"),))
                    finding, = ledger.proposal_findings(issue)
                    case.write(case.sources[0], CAPTURE_BINDING_ITEM.replace("g =", "checkout_info =").replace("{g}", "{checkout_info}"))
                    checkpoint = case.commit("Apply precisely proved format capture rename")
                    ledger.set_tip(checkpoint, "main")
                    ledger.ticket_checkpoint("1", checkpoint)
                    self.assertEqual(ledger.applied_check(finding, checkpoint), AppliedInCode())
                    if boundary == "ticket_merge":
                        self.assertEqual(ledger.ticket_merge("1"), ())
                    else:
                        with closing(sqlite3.connect(ledger.database)) as connection, connection:
                            _ = connection.execute("UPDATE tickets SET state='merged' WHERE id='1'")
                        ledger = case.ledger()
                        if boundary == "mark_built":
                            ledger.mark_built(finding.finding_id)
                        else:
                            built = ledger.mark_built_at_merge((finding.finding_id,), checkpoint, style_ledger.NotReadByPerson())
                            self.assertEqual(tuple(item.finding_id for item in built), (finding.finding_id,))
                    self.assertIsInstance(ledger.proposal_findings(issue)[0].state, style_ledger.Built)
                finally:
                    case.tearDown()
                    case.doCleanups()

    def test_a_later_outer_binding_cannot_build_using_an_anchor_without_a_saved_base(self) -> None:
        self.assert_outer_scope_refuses_built(
            "fn label() {\n    map(|g| g + 1)\n}\n", 2,
            "rename blocked by outer binding 'checkout_info' at line 1", clear_base=True,
            edited="fn label(checkout_info: usize) {\n    map(|g| g + 1)\n}\n")

    def test_an_applied_rename_without_a_saved_base_keeps_later_current_bindings_visible(self) -> None:
        self.assert_outer_scope_refuses_built(
            "fn label() {\n    map(|g| g + 1)\n}\n", 2,
            "rename blocked by outer binding 'checkout_info' at line 1", clear_base=True,
            edited="fn label(checkout_info: usize) {\n    map(|checkout_info| checkout_info + 1)\n}\n")

    def test_unidentified_current_rename_edits_never_build_using_the_historical_item(self) -> None:
        self.assert_outer_scope_refuses_built(
            "fn label() {\n    map(|g| g + 1)\n}\n", 2,
            "finding text is absent", unproved=True, clear_base=True,
            edited="fn label() {\n    map(|checkout_info| checkout_info + 2)\n}\n")

    def test_a_later_outer_binding_survives_undoing_an_applied_rename_at_every_built_boundary(self) -> None:
        self.assert_outer_scope_refuses_built(
            "fn label() {\n    map(|g| g + 1)\n}\n", 2,
            "rename blocked by outer binding 'checkout_info' at line 1",
            edited="fn label(checkout_info: usize) {\n    map(|checkout_info| checkout_info + 1)\n}\n")

    def test_impl_and_trait_inner_attributes_refuse_every_built_boundary(self) -> None:
        from scripts.style.test_approved_renames import INHERITED_INNER_ATTRIBUTES
        for label, source in INHERITED_INNER_ATTRIBUTES:
            with self.subTest(scope=label):
                case = StyleLedgerFindingsTests()
                case.setUp()
                try:
                    case.assert_outer_scope_refuses_built(
                        source, 2, "unresolved attribute macro 'inject' at line 1", unproved=True,
                        edited=source.replace("|g| g", "|checkout_info| checkout_info"))
                finally:
                    case.tearDown()
                    case.doCleanups()

    def test_absent_local_text_cannot_build_through_merge_or_either_person_entry_point(self) -> None:
        self.assert_outer_scope_refuses_built(
            "fn label(checkout_info: usize) {\n    map(|g| g + 1)\n}\n", 2,
            "rename blocked by outer binding 'checkout_info' at line 1", stale=True)

    def test_stale_local_admission_without_a_saved_ticket_base_stays_terminal(self) -> None:
        self.assert_outer_scope_refuses_built(
            "fn label(checkout_info: usize) {\n    map(|g| g + 1)\n}\n", 2,
            "rename blocked by outer binding 'checkout_info' at line 1", stale=True, clear_base=True)

    def test_no_saved_base_cannot_make_an_unproved_local_target_built(self) -> None:
        self.assert_outer_scope_refuses_built(
            "fn label() {\n    map(|g| g + 1)\n}\n", 2,
            "finding text is absent", unproved=True, stale=True, clear_base=True)

    def test_absent_local_text_without_a_blocker_still_cannot_be_read_as_built(self) -> None:
        self.assert_outer_scope_refuses_built(
            "fn label() {\n    map(|g| g + 1)\n}\n", 2,
            "finding text is absent", unproved=True, stale=True)

    def test_an_inherited_inner_attribute_never_allows_a_finding_to_build(self) -> None:
        self.assert_outer_scope_refuses_built(
            "mod outer { #![inject] fn label() {\n    map(|g| g + 1)\n} }\n", 2,
            "unresolved attribute macro 'inject' at line 1", unproved=True)

    def test_presence_refusals_persist_reopen_and_cannot_be_marked_built(self) -> None:
        from scripts.style.test_approved_renames import PRESENCE_REFUSALS
        for label, source, line, expected in PRESENCE_REFUSALS:
            with self.subTest(form=label):
                # Each row uses a separate test fixture, with the existing ticket setup.
                case = StyleLedgerFindingsTests()
                case.setUp()
                try:
                    ledger, issue, base = case.binding_ticket(source, ((line, "g", "checkout_info"),))
                    finding, = ledger.proposal_findings(issue)
                    ledger.set_tip(base, "main")
                    ledger.ticket_checkpoint("1", base)
                    _ = ledger.ticket_merge("1")
                    current, = ledger.proposal_findings(issue)
                    self.assertIsInstance(current.rename_disposition, expected)
                    self.assertEqual(current.state, style_ledger.Filed(issue))
                    self.assertIsInstance(current.build_ticket, style_ledger.NoBuildTicket)
                    assert isinstance(current.rename_disposition, style_ledger.OuterBindingBlocked | style_ledger.OuterBindingUnproved)
                    reason = current.rename_disposition.reason
                    ledger = case.ledger()
                    self.assertEqual(ledger.named_held((finding.finding_id,))[0].rename_disposition,
                                     current.rename_disposition)
                    with closing(sqlite3.connect(ledger.database)) as connection, connection:
                        _ = connection.execute("UPDATE held_findings SET build_ticket='1' WHERE finding_id=?",
                                               (finding.finding_id,))
                    for _ in range(2):
                        before = ledger.database.read_bytes()
                        with self.assertRaisesRegex(style_ledger.LedgerError, re.escape(reason)):
                            ledger.mark_built(finding.finding_id)
                        self.assertEqual(ledger.database.read_bytes(), before)
                    with self.assertRaisesRegex(style_ledger.LedgerError, re.escape(reason)):
                        _ = ledger.mark_built_at_merge((finding.finding_id,), base, style_ledger.ReadByPerson("reader"))
                finally:
                    case.tearDown()
                    case.doCleanups()

    def test_comparison_before_an_unread_binding_cannot_be_marked_built(self) -> None:
        self.assert_outer_scope_refuses_built(
            "fn label() { let flag = left < right; introduce!(checkout_info);\n    map(|g| g + 1)\n}\n", 2,
            "unresolved bang macro 'introduce' at line 1", unproved=True)

    def test_unparsed_enclosing_condition_cannot_be_marked_built(self) -> None:
        self.assert_outer_scope_refuses_built(
            "fn label() {\n    if let Some(checkout_info) = if flag { value } else { other } {\n"
            + "        map(|g| g + 1);\n    }\n}\n", 3,
            "wanted name already used in this item: 'checkout_info' at line 2", unproved=True)

    def test_preceding_enclosing_macro_cannot_be_marked_built(self) -> None:
        self.assert_outer_scope_refuses_built(
            "fn label() { introduce!(checkout_info);\n    map(|g| g + 1)\n}\n", 2,
            "unresolved bang macro 'introduce' at line 1", unproved=True)

    def test_unread_binding_in_another_function_does_not_stop_an_applied_rename_building(self) -> None:
        source = ("fn earlier() { if let Some(checkout_info) = value::<{ 1 }>() { consume(checkout_info); } }\n"
                  "fn label() {\n    map(|g| g + 1)\n}\n")
        ledger, issue, _ = self.binding_ticket(source, ((3, "g", "checkout_info"),))
        self.write(self.sources[0], source.replace("|g| g", "|checkout_info| checkout_info"))
        checkpoint = self.commit("Apply a rename outside the unread sibling function")
        ledger.set_tip(checkpoint, "main")
        ledger.ticket_checkpoint("1", checkpoint)
        _ = ledger.ticket_merge("1")
        finding, = ledger.proposal_findings(issue)
        # The existing file-wide duplicate-name guard still requires a person's
        # read; unrelated scope uncertainty must not override that read as a block.
        try:
            built = ledger.mark_built_at_merge((finding.finding_id,), checkpoint, style_ledger.ReadByPerson("reader"))
        except style_ledger.LedgerError as error:
            self.fail(f"unrelated scope refused the applied rename: {error}")
        self.assertEqual(tuple(item.finding_id for item in built), (finding.finding_id,))
        finding, = ledger.proposal_findings(issue)
        self.assertIsInstance(finding.state, style_ledger.Built)

    def assert_outer_scope_refuses_built(self, source: str, line: int, reason: str, *,
                                       unproved: bool = False, stale: bool = False, clear_base: bool = False,
                                       edited: str = "") -> None:
        ledger, issue, base = self.binding_ticket(source, ((line, "g", "checkout_info"),))
        finding, = ledger.proposal_findings(issue)
        if stale:
            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                _ = connection.execute("UPDATE held_findings SET text=? WHERE finding_id=?",
                                       (finding.text + " // stale judgment", finding.finding_id))
            ledger = self.ledger()
            finding, = ledger.proposal_findings(issue)
        if clear_base:
            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                _ = connection.execute("UPDATE tickets SET base='' WHERE id='1'")
            ledger = self.ledger()
            finding, = ledger.proposal_findings(issue)
        if edited:
            self.write(self.sources[0], edited)
            base = self.commit("Current item after the finding was recorded")
        ledger.set_tip(base, "main")
        ledger.ticket_checkpoint("1", base)
        if clear_base:
            self.assertEqual(ledger.applied_check(finding, base), NoAppliedCheck("rename"))
        elif stale:
            self.assertIsInstance(ledger.applied_check(finding, base),
                                  style_ledger.OuterBindingBlocked | style_ledger.OuterBindingUnproved)
        not_built = merged_not_built(ledger.ticket_merge("1"))
        self.assertEqual(len(not_built), 1)
        current, = ledger.proposal_findings(issue)
        self.assertEqual(current.state, style_ledger.Filed(issue))
        if unproved:
            self.assertNotIsInstance(not_built[0].cause, NoAppliedCheck)
            self.assertIsInstance(not_built[0].cause, style_ledger.OuterBindingUnproved)
        else:
            self.assertIsInstance(current.rename_disposition, style_ledger.OuterBindingBlocked)
            assert isinstance(current.rename_disposition, style_ledger.OuterBindingBlocked)
            self.assertEqual(current.rename_disposition.reason, reason)
        ledger = self.ledger()
        with self.assertRaisesRegex(style_ledger.LedgerError, re.escape(reason)):
            _ = ledger.mark_built_at_merge((finding.finding_id,), base, style_ledger.ReadByPerson("reader"))
        # A legacy skipped finding can still name its merged build ticket.
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET build_ticket='1' WHERE finding_id=?",
                                   (finding.finding_id,))
        with self.assertRaisesRegex(style_ledger.LedgerError, re.escape(reason)):
            ledger.mark_built(finding.finding_id)
        self.assertEqual(ledger.named_held((finding.finding_id,))[0].state, style_ledger.Filed(issue))
        rows = self.held_rows(ledger.database)
        with self.assertRaisesRegex(style_ledger.LedgerError, re.escape(reason)):
            ledger.mark_built(finding.finding_id)
        self.assertEqual(self.held_rows(ledger.database), rows)

    def test_same_line_outer_bindings_cannot_be_marked_built(self) -> None:
        self.assert_outer_scope_refuses_built(
            "fn label(checkout_info: usize) { let checkout_info = 1;\n    map(|g| g + 1)\n}\n", 2,
            "rename blocked by outer binding 'checkout_info' at line 1")

    def test_raw_outer_binding_cannot_be_marked_built(self) -> None:
        self.assert_outer_scope_refuses_built(
            "fn label(r#checkout_info: usize) {\n    map(|g| g + 1)\n}\n", 2,
            "rename blocked by outer binding 'checkout_info' at line 1")

    def test_undecidable_outer_binding_visibility_cannot_be_overridden_as_built(self) -> None:
        self.assert_outer_scope_refuses_built(
            "fn label() {\n    if let Some(checkout_info) = value::<{ 1 }>() {\n        map(|g| g + 1);\n    }\n}\n", 3,
            "wanted name already used in this item: 'checkout_info' at line 2", unproved=True)

    def test_a_blocked_closure_stays_filed_with_an_idempotent_disposition_while_another_rename_builds(self) -> None:
        source = ("fn label(checkout_info: usize) -> usize {\n"
                  "    let other = 1;\n    map(|g| g + other)\n}\n")
        ledger, issue, _ = self.binding_ticket(source, ((3, "g", "checkout_info"), (2, "other", "count")))
        self.write(self.sources[0], source.replace("other", "count"))
        checkpoint = self.commit("Apply only the unblocked binding")
        ledger.set_tip(checkpoint, "main")
        ledger.ticket_checkpoint("1", checkpoint)
        not_built = merged_not_built(ledger.ticket_merge("1"))
        blocked = next(f for f in ledger.proposal_findings(issue) if f.before == "g")
        built = next(f for f in ledger.proposal_findings(issue) if f.before == "other")
        self.assertIsInstance(blocked.rename_disposition, style_ledger.OuterBindingBlocked)
        assert isinstance(blocked.rename_disposition, style_ledger.OuterBindingBlocked)
        self.assertEqual((blocked.rename_disposition.name, blocked.rename_disposition.line), ("checkout_info", 1))
        self.assertEqual(blocked.state, style_ledger.Filed(issue))
        self.assertIsInstance(blocked.build_ticket, style_ledger.NoBuildTicket)
        self.assertIsInstance(built.state, style_ledger.Built)
        self.assertEqual(not_built, (style_ledger.FindingNotBuilt(blocked.finding_id, blocked.rename_disposition),))
        rows = self.held_rows(ledger.database)
        with closing(sqlite3.connect(ledger.database)) as connection:
            dispositions = connection.execute("SELECT * FROM rename_outer_binding_blocks").fetchall()
        self.assertEqual(ledger.ticket_merge("1"), ())
        ledger.record_rename_block(blocked.finding_id, blocked.rename_disposition)
        self.assertEqual(self.held_rows(ledger.database), rows)
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT * FROM rename_outer_binding_blocks").fetchall(), dispositions)
        # A reopened ledger must retain the ticket proof after the claim was cleared.
        ledger = self.ledger()
        # Even a person's explicit built operation cannot override a proven scope block.
        with self.assertRaisesRegex(style_ledger.LedgerError, "blocked by outer binding 'checkout_info'"):
            _ = ledger.mark_built_at_merge((blocked.finding_id,), checkpoint, style_ledger.ReadByPerson("reader"))
        self.assertEqual(ledger.named_held((blocked.finding_id,))[0].state, style_ledger.Filed(issue))
        # Old skipped rows can still name their merged ticket, as the live incident did.
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET build_ticket='1' WHERE finding_id=?",
                                   (blocked.finding_id,))
        with self.assertRaisesRegex(style_ledger.LedgerError, "blocked by outer binding 'checkout_info'"):
            ledger.mark_built(blocked.finding_id)
        self.assertEqual(ledger.named_held((blocked.finding_id,))[0].state, style_ledger.Filed(issue))

    def test_bulk_release_records_a_blocked_binding_and_keeps_it_visible_to_refill(self) -> None:
        source = "fn label(checkout_info: usize) -> usize {\n    map(|g| g + 1)\n}\n"
        ledger, issue, _ = self.binding_ticket(source, ((2, "g", "checkout_info"),))
        finding, = ledger.proposal_findings(issue)
        reason = "rename blocked by outer binding 'checkout_info' at line 1"
        released = ledger.bulk_release("1", {finding.finding_id: reason})
        current, = ledger.proposal_findings(issue)
        self.assertIsInstance(current.rename_disposition, style_ledger.OuterBindingBlocked)
        self.assertEqual(current.state, style_ledger.Filed(issue))
        self.assertIsInstance(current.build_ticket, style_ledger.NoBuildTicket)
        rows = self.held_rows(ledger.database)
        self.assertEqual(ledger.bulk_release("1", {finding.finding_id: reason}), released)
        self.assertEqual(self.held_rows(ledger.database), rows)

    def test_restored_body_cannot_fall_back_to_an_older_clean_judgment(self) -> None:
        rule = self.rule("restored-clean")
        path = self.sources[0]
        rule_file = self.rule_dir / "restored-clean.md"
        original = rule_file.read_text()
        with self.ledger() as ledger:
            ledger.set_tip(self.initial_tip, "main")
            blob = self.blob(rule)
            ledger.record(rule, path, self.initial_tip, blob, "clean", ticket="outside", worker="clean")
            finding = ledger.hold(rule, path, 1, "violation", "rename", "old", "new", blob, "outside")
            ledger.record(rule, path, self.initial_tip, blob, "held", ticket="outside", worker="held")
            _ = rule_file.write_text(original + "New body.\n")
            _ = ledger.withdraw_superseded({item.rule_id: item for item in rules.load_rules(self.repo)})
            _ = rule_file.write_text(original)
            _ = ledger.withdraw_superseded({item.rule_id: item for item in rules.load_rules(self.repo)})
            self.assertNotEqual(next(ledger.cells(rule)).state, "current")
            self.assertIsInstance(ledger.named_held((finding.finding_id,))[0].state, style_ledger.Withdrawn)
        with self.ledger() as ledger:
            self.assertNotEqual(next(ledger.cells(rule)).state, "current")
            # An upsert of the original clean row is fresh evidence in this generation.
            before = len(self.judgment_rows(ledger.database))
            ledger.record(rule, path, self.initial_tip, blob, "clean", ticket="outside", worker="clean")
            self.assertEqual(len(self.judgment_rows(ledger.database)), before)
            self.assertEqual(next(ledger.cells(rule)).state, "current")
            self.assertIsInstance(ledger.named_held((finding.finding_id,))[0].state, style_ledger.Withdrawn)

    def test_current_body_judgment_written_before_reconciliation_keeps_its_coverage(self) -> None:
        rule = self.rule("fresh-before-reconcile")
        path = self.sources[0]
        rule_file = self.rule_dir / "fresh-before-reconcile.md"
        original = rule_file.read_text()
        with self.ledger() as ledger:
            ledger.set_tip(self.initial_tip, "main")
            ledger.record(rule, path, self.initial_tip, self.blob(rule), "clean", ticket="outside")
            _ = rule_file.write_text(original + "Body B.\n")
            ledger.record(rule, path, self.initial_tip, self.blob(rule), "clean", ticket="outside")
            _ = ledger.withdraw_superseded({item.rule_id: item for item in rules.load_rules(self.repo)})
            self.assertEqual(next(ledger.cells(rule)).state, "current")
            _ = rule_file.write_text(original)
            _ = ledger.withdraw_superseded({item.rule_id: item for item in rules.load_rules(self.repo)})
            self.assertNotEqual(next(ledger.cells(rule)).state, "current")

    def test_clean_only_rule_history_observes_restoration_without_findings(self) -> None:
        rule = self.rule("clean-only")
        path = self.sources[0]
        rule_file = self.rule_dir / "clean-only.md"
        original = rule_file.read_text()
        with self.ledger() as ledger:
            ledger.set_tip(self.initial_tip, "main")
            ledger.record(rule, path, self.initial_tip, self.blob(rule), "clean", ticket="outside")
            _ = rule_file.write_text(original + "Body B.\n")
            definitions = {item.rule_id: item for item in rules.load_rules(self.repo)}
            self.assertEqual(ledger.withdraw_superseded(definitions).withdrawn, ())
            ledger.record(rule, path, self.initial_tip, self.blob(rule), "clean", ticket="outside")
            self.assertEqual(next(ledger.cells(rule)).state, "current")
            _ = rule_file.write_text(original)
            _ = ledger.withdraw_superseded({item.rule_id: item for item in rules.load_rules(self.repo)})
            self.assertNotEqual(next(ledger.cells(rule)).state, "current")
        with self.ledger() as ledger:
            self.assertNotEqual(next(ledger.cells(rule)).state, "current")
            ledger.record(rule, path, self.initial_tip, self.blob(rule), "clean", ticket="outside")
            self.assertEqual(next(ledger.cells(rule)).state, "current")

    def test_rule_generations_ignore_administrative_edits_and_unchanged_reconciliation(self) -> None:
        rule = self.rule("admin-generation")
        # Historical administrative comparisons require validated blobs in the rule repository.
        _ = self.git("init", "-q", str(self.rule_dir.parent))
        _ = self.git("-C", str(self.rule_dir.parent), "hash-object", "-w", str(self.rule_dir / "admin-generation.md"))
        with self.ledger() as ledger:
            ledger.set_tip(self.initial_tip, "main")
            ledger.record(rule, self.sources[0], self.initial_tip, self.blob(rule), "clean", ticket="outside")
            definitions = {item.rule_id: item for item in rules.load_rules(self.repo)}
            _ = ledger.withdraw_superseded(definitions)
            before = self.judgment_rows(ledger.database)
            rule_file = self.rule_dir / "admin-generation.md"
            _ = rule_file.write_text(rule_file.read_text().replace("---\n", "---\napproval: always\n", 1))
            definitions = {item.rule_id: item for item in rules.load_rules(self.repo)}
            _ = ledger.withdraw_superseded(definitions)
            _ = ledger.withdraw_superseded(definitions)
            self.assertEqual(next(ledger.cells(rule)).state, "current")
            self.assertEqual(self.judgment_rows(ledger.database), before)
            with closing(sqlite3.connect(ledger.database)) as connection:
                self.assertEqual(connection.execute("SELECT generation FROM rule_generations WHERE rule=?", (rule,)).fetchone(), (0,))

    def test_restored_rule_body_requires_a_fresh_hold_and_judgment(self) -> None:
        rule = self.rule("restored")
        path = self.sources[0]
        rule_file = self.rule_dir / "restored.md"
        original = rule_file.read_text()
        with self.ledger() as ledger:
            ledger.set_tip(self.initial_tip, "main")
            blob = self.blob(rule)
            old = ledger.hold(rule, path, 1, "same violation", "rename", "old", "new", blob, "outside")
            ledger.record(rule, path, self.initial_tip, blob, "held", ticket="outside")
            resolved = ledger.hold(rule, path, 2, "resolved", "rename", "old", "new", blob, "outside")
            ledger.file_held(resolved.finding_id, self.root / "resolved.md")
            ledger.waive_held(resolved.finding_id, style_ledger.WaiveByPerson("user"))
            _ = rule_file.write_text(original + "Changed body.\n")
            _ = ledger.withdraw_superseded({item.rule_id: item for item in rules.load_rules(self.repo)})
        _ = rule_file.write_text(original)
        with self.ledger() as ledger:
            self.assertNotEqual(next(cell for cell in ledger.cells(rule) if cell.path == path).state, "current")
            fresh = ledger.hold(rule, path, 1, "same violation", "rename", "old", "new", blob, "outside")
            self.assertIsInstance(fresh.state, style_ledger.Unfiled)
            self.assertNotEqual(fresh.finding_id, old.finding_id)
            self.assertEqual(ledger.hold(rule, path, 1, "same violation", "rename", "old", "new", blob, "outside"), fresh)
            ledger.record(rule, path, self.initial_tip, blob, "held", ticket="outside")
            self.assertEqual(next(cell for cell in ledger.cells(rule) if cell.path == path).state, "current")
            self.assertIsInstance(ledger.named_held((old.finding_id,))[0].state, style_ledger.Withdrawn)
            self.assertIsInstance(ledger.named_held((resolved.finding_id,))[0].state, style_ledger.Waived)

    def test_rule_body_change_withdraws_every_open_finding_atomically(self) -> None:
        changed = self.rule("changed")
        other = self.rule("other")
        with self.ledger() as ledger:
            ledger.set_tip(self.initial_tip, "main")
            ledger.ticket_add("9001", ticket_owner_id("reader"), "read", "names", "crates/alpha", list(self.sources[:2]), [changed])
            ledger.ticket_assign("9001", "main")
            open_rows = [ledger.hold(changed, path, 1, "change", "rename", "old", "new", self.blob(changed), "9001")
                         for path in self.sources[:2]]
            ledger.file_held(open_rows[0].finding_id, self.root / "decision.md")
            untouched = ledger.hold(other, self.sources[0], 2, "other", "rename", "old", "new", self.blob(other), "outside")
            resolved = ledger.hold(changed, self.sources[0], 3, "resolved", "rename", "old", "new", self.blob(changed), "outside")
            ledger.file_held(resolved.finding_id, self.root / "resolved.md")
            ledger.waive_held(resolved.finding_id, style_ledger.WaiveByPerson("user"))
            rule_file = self.rule_dir / "changed.md"
            _ = rule_file.write_text(rule_file.read_text() + "A new requirement.\n")
            definitions = {rule.rule_id: rule for rule in rules.load_rules(self.repo)}
            expected = {row.finding_id for row in open_rows}
            proof = ledger._withdrawal_proof(definitions)  # pyright: ignore[reportPrivateUsage]
            preview = ledger._withdrawal_rows(definitions, proof)  # pyright: ignore[reportPrivateUsage]
            self.assertEqual({row.finding.finding_id for row in preview.withdrawn}, expected)
            self.assertIsInstance(ledger.named_held((open_rows[0].finding_id,))[0].state, style_ledger.Filed)
            result = ledger.withdraw_superseded(definitions)
            self.assertEqual(result, preview)
            reason = style_ledger.RuleBodyChanged(definitions[changed].blob)
            for row in ledger.named_held(tuple(expected)):
                self.assertIsInstance(row.state, style_ledger.Withdrawn)
                if isinstance(row.state, style_ledger.Withdrawn):
                    self.assertEqual(row.state.by, reason)
            self.assertEqual(ledger.named_held((untouched.finding_id,))[0], untouched)
            self.assertIsInstance(ledger.named_held((resolved.finding_id,))[0].state, style_ledger.Waived)
            self.assertEqual(ledger.ticket_open(ticket_owner_id("reader")), ())
            self.assertEqual(ledger.withdraw_superseded(definitions).withdrawn, ())
        with self.ledger() as reopened:
            self.assertEqual(reopened.named_held((open_rows[0].finding_id,))[0].state,
                             style_ledger.Withdrawn(self.root / "decision.md", reason))

    def test_rule_body_withdrawal_needs_no_synced_source_and_rolls_back_cancellation_on_failure(self) -> None:
        rule = self.rule("changed")
        with self.ledger() as ledger:
            ledger.ticket_add("9001", ticket_owner_id("reader"), "read", "names", "crates/alpha", [self.sources[0]], [rule])
            ledger.ticket_assign("9001", "main")
            finding = ledger.hold(rule, self.sources[0], 1, "change", "rename", "old", "new", self.blob(rule), "9001")
            rule_file = self.rule_dir / "changed.md"
            _ = rule_file.write_text(rule_file.read_text() + "New body.\n")
            definitions = {item.rule_id: item for item in rules.load_rules(self.repo)}
            with closing(sqlite3.connect(ledger.database)) as connection:
                _ = connection.execute("CREATE TRIGGER stop_withdrawal BEFORE UPDATE OF state ON held_findings "
                                       + "WHEN NEW.state='withdrawn' BEGIN SELECT RAISE(ABORT,'stop withdrawal'); END")
                connection.commit()
            with self.assertRaisesRegex(style_ledger.LedgerError, "stop withdrawal"):
                _ = ledger.withdraw_superseded(definitions)
            self.assertEqual(ledger.ticket_open(ticket_owner_id("reader"))[0]["id"], "9001")
            self.assertEqual(ledger.named_held((finding.finding_id,))[0], finding)
            with closing(sqlite3.connect(ledger.database)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM rule_body_withdrawals").fetchone(), (0,))
                _ = connection.execute("DROP TRIGGER stop_withdrawal")
                connection.commit()
            with mock.patch.object(ledger, "_synced_tip", side_effect=AssertionError("source proof requested")):
                self.assertEqual(len(ledger.withdraw_superseded(definitions).withdrawn), 1)
            self.assertEqual(ledger.ticket_open(ticket_owner_id("reader")), ())

    def test_held_add_refuses_the_whole_before_block_with_added_lines_without_writing(self) -> None:
        rule = self.rule("comments-name-code-constructs")
        before = "/// Enters at the bottom edge.\n/// Keeps the last position so animation can resume.\n"
        added = "/// `BandDirection::Up` enters at the bottom edge.\n"
        with self.ledger() as ledger:
            original = self.held_rows(ledger.database)
            for after in (added + before, before + added, added + before + added,
                          (added + before).replace("\n", "\r\n")):
                with self.subTest(after=after):
                    result = self.cli(
                        "held", "add", "--rule", rule, "--path", self.sources[0], "--line", "1",
                        "--text", "Name the constructs and keep the reason", "--kind", "restructure",
                        "--before", before, "--after", after, "--rule-blob", self.blob(rule),
                        "--ticket", "outside", success=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn(rule, result.stderr)
                    self.assertIn("after text must replace the whole before span, not keep it with added lines", result.stderr)
                    self.assertEqual(self.held_rows(ledger.database), original)
            with self.assertRaisesRegex(style_ledger.LedgerError, "after text must replace"):
                _ = ledger.hold(rule, self.sources[0], 1, "Name the constructs", "type",
                                before, added + before, self.blob(rule), "outside")
            self.assertEqual(self.held_rows(ledger.database), original)

    def test_held_add_accepts_a_whole_span_rewrite_and_partial_line_reuse(self) -> None:
        rule = self.rule("comments-name-code-constructs")
        pairs = (
            ("/// Enters at the bottom edge.\n/// Keeps the last position so animation can resume.\n",
             "/// `BandDirection::Up` enters at the bottom edge.\n/// `last_position` lets animation resume.\n"),
            ("/// Direction.\n/// Enters at the bottom edge.\n",
             "/// Direction.\n/// `BandDirection::Up` enters at the bottom edge.\n/// Preserves animation progress.\n"),
            ("let total = count;", "let total = count + extra;\nuse_total(total);"),
            ("", "/// Newly documented construct.\n"),
        )
        with self.ledger() as ledger:
            for line, (before, after) in enumerate(pairs, 1):
                with self.subTest(before=before):
                    result = self.cli(
                        "held", "add", "--rule", rule, "--path", self.sources[0], "--line", str(line),
                        "--text", "Rewrite the span", "--kind", "restructure", "--before", before,
                        "--after", after, "--rule-blob", self.blob(rule), "--ticket", "outside",
                    )
                    finding, = ledger.named_held((result.stdout.strip(),))
                    self.assertEqual((finding.before, finding.after), (before, after))

    def test_held_add_help_defines_before_and_after_as_whole_span_replacement(self) -> None:
        result = self.cli("held", "add", "--help")
        help_text = " ".join(result.stdout.split())
        for option in ("--before BEFORE", "--after AFTER"):
            with self.subTest(option=option):
                description = help_text.rsplit(option, 1)[1].split(" --", 1)[0]
                self.assertIn("The After text replaces the whole Before span.", description)
                self.assertIn("never the old wording with a new line added", description)
                self.assertIn("name the constructs and keep every reason", description)

    def test_proposal_merge_sets_built_at_once(self) -> None:
        rule, issue, ids = self.decision_findings()
        ledger = self.ledger()
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [self.sources[0]], [rule],
                          proposal=str(issue), finding_ids=ids[:1])
        ledger.ticket_assign("1", "main")
        self.write(self.sources[0], "pub enum Outcome { New }\n")
        tip = self.commit("Apply approved rename")
        ledger.set_tip(tip, "main")
        ledger.ticket_checkpoint("1", tip)
        with mock.patch.object(style_ledger, "_now", return_value="2026-10-27T10:00:00+00:00"):
            self.assertEqual(ledger.ticket_merge("1"), ())
        self.assert_build_time_survives_reading(ledger, ids[0])
        with mock.patch.object(style_ledger, "_now", return_value="2026-10-29T12:00:00+00:00"):
            _ = ledger.ticket_merge("1")
        self.assertEqual(self.built_time(ledger, ids[0]), "2026-10-27T10:00:00+00:00")

    def test_declaration_follow_sets_built_at_once(self) -> None:
        ledger = self.ledger()
        finding_id = self.renamed_parent(ledger)
        _ = self.commit_tip(ledger, {PARENT_FILE: PARENT.replace("Parent", "Renamed")})
        with mock.patch.object(style_ledger, "_now", return_value="2026-10-27T10:00:00+00:00"):
            outcome, = self.follow_approved(ledger, [finding_id])
        self.assertIsInstance(outcome, style_ledger.DeclarationRenamed)
        self.assert_build_time_survives_reading(ledger, finding_id)
        with mock.patch.object(style_ledger, "_now", return_value="2026-10-29T12:00:00+00:00"):
            _ = self.follow_approved(ledger, [finding_id])
        self.assertEqual(self.built_time(ledger, finding_id), "2026-10-27T10:00:00+00:00")

    def test_held_built_sets_built_at_once_and_reopening_clears_it(self) -> None:
        ledger, finding_id, _, _ = self.checkpointed_type_findings()
        with mock.patch.object(style_ledger, "_now", return_value="2026-10-27T10:00:00+00:00"):
            ledger.mark_built(finding_id)
        self.assert_build_time_survives_reading(ledger, finding_id)
        with mock.patch.object(style_ledger, "_now", return_value="2026-10-29T12:00:00+00:00"):
            ledger.mark_built(finding_id)
        self.assertEqual(self.built_time(ledger, finding_id), "2026-10-27T10:00:00+00:00")
        ledger.return_to_filed({finding_id: style_ledger.ReadByPerson("reader")})
        self.assertEqual(self.built_time(ledger, finding_id), "")

    def test_mark_built_at_merge_sets_built_at_once(self) -> None:
        _, _, ids = self.decision_findings()
        self.write(self.sources[0], "pub enum Outcome { New }\n")
        tip = self.commit("Apply rename at merge")
        ledger = self.ledger()
        ledger.set_tip(tip, "main")
        with mock.patch.object(style_ledger, "_now", return_value="2026-10-27T10:00:00+00:00"):
            _ = ledger.mark_built_at_merge(ids[:1], tip, style_ledger.NotReadByPerson())
        self.assert_build_time_survives_reading(ledger, ids[0])
        with mock.patch.object(style_ledger, "_now", return_value="2026-10-29T12:00:00+00:00"):
            with self.assertRaisesRegex(style_ledger.LedgerError, "cannot mark a built finding built"):
                _ = ledger.mark_built_at_merge(ids[:1], tip, style_ledger.ReadByPerson("other"))
        self.assertEqual(self.built_time(ledger, ids[0]), "2026-10-27T10:00:00+00:00")

    def test_withdrawing_a_built_duplicate_clears_its_built_at(self) -> None:
        _, issue, ids = self.decision_findings()
        self.write(self.sources[0], "pub enum Outcome { New }\n")
        tip = self.commit("Apply rename at merge")
        ledger = self.ledger()
        ledger.set_tip(tip, "main")
        with mock.patch.object(style_ledger, "_now", return_value="2026-10-27T10:00:00+00:00"):
            _ = ledger.mark_built_at_merge(ids[:1], tip, style_ledger.NotReadByPerson())
        self.assertEqual(self.built_time(ledger, ids[0]), "2026-10-27T10:00:00+00:00")
        ledger.withdraw_duplicates((style_ledger.BareDuplicate(ids[0], ids[1], issue),))
        self.assertEqual(self.built_time(ledger, ids[0]), "")
        states = {finding.finding_id: finding.state for finding in ledger.proposal_findings(issue)}
        self.assertEqual(states[ids[0]], style_ledger.Withdrawn(issue, style_ledger.DuplicateOf(ids[1])))

    def test_record_held_refuses_a_cell_with_no_findings(self) -> None:
        rule = self.rule("read")
        self.set_tip(self.initial_tip)
        result = self.cli("record", "--rule", rule, "--path", self.sources[0], "--commit", self.initial_tip,
                          "--rule-blob", self.blob(rule), "--verdict", "held", "--ticket", "outside", "--worker", "test", success=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(rule, result.stderr)
        self.assertIn(self.sources[0], result.stderr)
        self.assertIn("held add", result.stderr)
        self.assertEqual(self.states(rule)[self.sources[0]], "open")

    def test_record_held_names_inactive_findings_and_keeps_the_users_waiver(self) -> None:
        rule = self.rule("read")
        self.set_tip(self.initial_tip)
        finding = self.hold_finding(rule, 1)
        _ = self.cli("held", "waive", "--id", finding, "--person", "nate")
        result = self.cli("record", "--rule", rule, "--path", self.sources[0], "--commit", self.initial_tip,
                          "--rule-blob", self.blob(rule), "--verdict", "held", "--ticket", "outside", "--worker", "test", success=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        for words in (rule, self.sources[0], finding, "waived", "user's decision", "held add", "record waived"):
            self.assertIn(words, result.stderr)
        self.assertIsInstance(self.ledger().named_held((finding,))[0].state, style_ledger.Waived)
        self.assertEqual(self.states(rule)[self.sources[0]], "open")

    def test_record_held_accepts_unfiled_and_filed_findings_only_on_the_matching_cell(self) -> None:
        rule = self.rule("read")
        other = self.rule("other")
        self.set_tip(self.initial_tip)
        finding = self.hold_finding(rule, 1)
        self.record(rule, self.sources[0], self.initial_tip, "held")
        ledger = self.ledger()
        ledger.file_held(finding, self.root / "decision.md")
        self.record(rule, self.sources[0], self.initial_tip, "held", ticket="filed-judge")
        self.assertEqual(self.states(rule)[self.sources[0]], "current")
        for wrong_rule, wrong_path in ((rule, self.sources[1]), (other, self.sources[0])):
            with self.subTest(rule=wrong_rule, path=wrong_path):
                with self.assertRaises(style_ledger.LedgerError):
                    ledger.record(wrong_rule, wrong_path, self.initial_tip, self.blob(wrong_rule), "held")

    def test_record_held_reports_built_and_withdrawn_findings_without_counting_them_as_live(self) -> None:
        rule = self.rule("read")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        built, withdrawn = self.hold_finding(rule, 1), self.hold_finding(rule, 2)
        ledger.file_held(built, self.root / "decision.md")
        ledger.file_held(withdrawn, self.root / "decision.md")
        self.record(rule, self.sources[0], self.initial_tip, "exception")
        with closing(sqlite3.connect(ledger.database)) as connection:
            _ = connection.execute("UPDATE held_findings SET state='built' WHERE finding_id=?", (built,))
            _ = connection.execute("UPDATE held_findings SET state='withdrawn',withdrawn_by=(SELECT MAX(id) FROM judgments) "
                                   + "WHERE finding_id=?", (withdrawn,))
            connection.commit()
        with self.assertRaises(style_ledger.LedgerError) as refused:
            ledger.record(rule, self.sources[0], self.initial_tip, self.blob(rule), "held")
        for words in (built, "built", withdrawn, "withdrawn"):
            self.assertIn(words, str(refused.exception))
        self.assertEqual(latest_held(ledger), {})

    def test_record_held_maps_manifest_findings_to_their_crate_cell(self) -> None:
        rule = self.rule("manifest", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        _ = ledger.hold(rule, self.sources[0], 1, "Change manifest", "restructure", "before", "after", self.blob(rule), "outside")
        ledger.record(rule, "crates/alpha", self.initial_tip, self.blob(rule), "held")
        self.assertEqual(self.states(rule)["crates/alpha"], "current")
        with self.assertRaises(style_ledger.LedgerError):
            ledger.record(rule, "crates/beta", self.initial_tip, self.blob(rule), "held")

    def test_unwaiving_a_finding_restores_a_worker_recorded_waived_verdict_to_held(self) -> None:
        rule = self.rule("read")
        self.set_tip(self.initial_tip)
        finding = self.hold_finding(rule, 1)
        _ = self.cli("held", "waive", "--id", finding, "--person", "nate")
        self.record(rule, self.sources[0], self.initial_tip, "waived")
        ledger = self.ledger()
        writer = ledger._ticket_writer  # pyright: ignore[reportPrivateUsage]
        row = style_ledger._decision(writer, "finding-newest", rule, self.sources[0])  # pyright: ignore[reportPrivateUsage]
        self.assertIsInstance(ledger._held_row(row), style_ledger.NoHeldJudgment)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(ledger.unwaive_held((finding,), style_ledger.WaiveUndoneBy("ana")), (finding,))
        self.assertIsInstance(ledger.named_held((finding,))[0].state, style_ledger.Unfiled)
        self.assertEqual(latest_held(ledger), {(rule, self.sources[0]): self.initial_tip})

    def _preview_capture(self) -> Path:
        build = self.root / "build"
        build.mkdir()
        _ = self.enterContext(build_folders.use_build_root(build))
        return build / "sample/sample-style/ledger-capture"

    def test_preview_ledger_keeps_both_copies_in_the_style_build_folder(self) -> None:
        capture = self._preview_capture()
        temporary = self.root / "style-split-test"
        temporary.mkdir()
        source = self.ledger().database
        copy = shutil.copyfile
        staged: list[Path] = []

        def record_copy(live: Path, private: Path) -> Path:
            if live == source:
                staged.append(private)
            return copy(live, private)

        with (mock.patch.dict(os.environ, TMPDIR=str(temporary)), mock.patch.object(tempfile, "tempdir", str(temporary)),
              mock.patch.object(shutil, "copyfile", side_effect=record_copy),
              style_ledger.preview_ledger(self.repo) as ledger):
            folder = ledger.database.parent
            self.assertEqual(folder.parent, capture)
            self.assertTrue(ledger.database.is_file())
            staging, = staged
            self.assertEqual(staging.parent.parent, folder)
            self.assertFalse(staging.parent.exists())
        self.assertFalse(folder.exists())

    def test_preview_ledger_removes_the_folder_after_an_exception(self) -> None:
        capture = self._preview_capture()
        folder = capture / "style-ledger-preview"
        with self.assertRaisesRegex(RuntimeError, "preview failed"):
            with style_ledger.preview_ledger(self.repo) as ledger:
                self.assertEqual(ledger.database.parent, folder)
                raise RuntimeError("preview failed")
        self.assertFalse(folder.exists())

    def test_preview_reuses_the_first_name_and_removes_later_ended_copies(self) -> None:
        capture = self._preview_capture()
        ended = subprocess.run(["sh", "-c", "echo $$"], capture_output=True, text=True, check=True)
        for suffix in ("", "-3"):
            spec = build_folders.BuildFolderSpec(kind="tool", parent=capture, purpose="style-ledger-preview",
                                                 suffix=suffix, suffix_length=0, owner_pid=int(ended.stdout))
            with build_folders.temporary_build_folder(spec, keep_on_exit=lambda: True) as folder:
                (folder / "old").touch()
        self.assertEqual(len(list(capture.glob("*/old"))), 2)
        with style_ledger.preview_ledger(self.repo) as ledger:
            self.assertEqual(ledger.database.parent, capture / "style-ledger-preview")
            self.assertEqual(list(capture.glob("*/old")), [])
        self.assertEqual(list(capture.iterdir()), [])

    def test_preview_ledger_removes_only_the_ended_run(self) -> None:
        capture = self._preview_capture()
        capture.mkdir(parents=True)
        snapshot = capture / "snapshot-rust"
        snapshot.mkdir()
        ended = subprocess.run(["sh", "-c", "echo $$"], capture_output=True, text=True, check=True)
        with build_folders.tool_folder("style-ledger-preview", capture) as live:
            marker = live / "keep"
            marker.touch()
            spec = build_folders.BuildFolderSpec(kind="tool", parent=capture, purpose="style-ledger-preview",
                                                suffix="-3", suffix_length=0, owner_pid=int(ended.stdout))
            with build_folders.temporary_build_folder(spec, keep_on_exit=lambda: True) as leftover:
                stale = leftover / "old"
                stale.touch()
            self.assertTrue(stale.exists())
            with style_ledger.preview_ledger(self.repo) as ledger:
                self.assertFalse(stale.exists())
                self.assertEqual(ledger.database.parent, capture / "style-ledger-preview-2")
            self.assertFalse(leftover.exists())
            self.assertTrue(marker.exists())
            self.assertTrue(snapshot.is_dir())

    def test_preview_ledger_migrates_and_changes_only_a_temporary_copy(self) -> None:
        _ = self._preview_capture()
        rule = self.rule("preview")
        database = self.root / "state/sample/ledger.sqlite"
        database.parent.mkdir(parents=True)
        issue = self.root / "decision.md"
        with closing(sqlite3.connect(database)) as connection:
            for number, migration in sorted(MIGRATIONS.items()):
                if number <= 10:
                    _ = connection.executescript(migration)
            _ = connection.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (10)")
            _ = connection.execute("INSERT INTO held_findings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   ("legacy", rule, self.sources[0], 2, "change", "rename", "old", "new", self.blob(rule),
                                    "1001", "filed", str(issue), "created", "updated"))
            connection.commit()
        original = database.read_bytes()
        with style_ledger.preview_ledger(self.repo) as ledger:
            preview_database = ledger.database
            finding, = ledger.proposal_findings(issue)
            self.assertEqual(finding.before, "old")
            self.assertIsInstance(finding.build_ticket, style_ledger.NoBuildTicket)
            ledger.waive_held(finding.finding_id, style_ledger.WaiveByPerson("nate"))
            self.assertIsInstance(ledger.proposal_findings(issue)[0].state, style_ledger.Waived)
        self.assertEqual(database.read_bytes(), original)
        self.assertFalse(preview_database.exists())
        with closing(sqlite3.connect(database)) as connection:
            version = cast(tuple[int], connection.execute("SELECT version FROM schema_version").fetchone())
            state = cast(tuple[str], connection.execute("SELECT state FROM held_findings").fetchone())
        self.assertEqual(version, (10,))
        self.assertEqual(state, ("filed",))

    def test_preview_ledger_does_not_create_missing_state(self) -> None:
        _ = self._preview_capture()
        state = self.root / "state"
        with style_ledger.preview_ledger(self.repo) as ledger:
            self.assertEqual(ledger.proposal_tickets(), ())
            preview_database = ledger.database
        self.assertFalse(state.exists())
        self.assertFalse(preview_database.exists())

    def test_decision_merge_builds_only_its_ticket_findings(self) -> None:
        rule, issue, ids = self.decision_findings()
        ledger = self.ledger()
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [self.sources[0]], [rule],
                          proposal=str(issue), finding_ids=ids[:1])
        ledger.ticket_assign("1", "main")
        origin = ledger.ticket_origin("1")
        self.assertEqual(origin, style_ledger.ApprovedProposal(issue, style_unit_id("names"), ids[:1]))
        self.write(self.sources[0], "pub enum Outcome { New }\n")
        applied = self.commit("Rename Old to New")
        ledger.set_tip(applied, "main")
        ledger.ticket_checkpoint("1", applied)
        self.assertEqual(ledger.ticket_merge("1"), ())
        findings = ledger.proposal_findings(issue)
        self.assertIsInstance(findings[0].state, style_ledger.Built)
        self.assertEqual(findings[1].state, style_ledger.Filed(issue))
        self.assertIsInstance(findings[1].build_ticket, style_ledger.NoBuildTicket)

    def test_decision_merge_builds_an_applied_rename_and_files_an_unapplied_one_again(self) -> None:
        rule, issue, ids = self.decision_findings()
        ledger = self.ledger()
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", list(self.sources[:2]), [rule],
                          proposal=str(issue), finding_ids=ids)
        ledger.ticket_assign("1", "main")
        self.write(self.sources[0], "pub enum Outcome { New }\n")
        self.write(self.sources[1], "pub enum Outcome { Old }\n")
        checkpoint = self.commit("Rename one of two")
        ledger.set_tip(checkpoint, "main")
        ledger.ticket_checkpoint("1", checkpoint)
        for action in ("merge", "recheck-merged"):
            with self.subTest(action=action):
                if action == "recheck-merged":
                    with closing(sqlite3.connect(ledger.database)) as connection, connection:
                        _ = connection.executemany(
                            "UPDATE held_findings SET state='filed',build_ticket='1' WHERE finding_id=?",
                            [(finding_id,) for finding_id in ids],
                        )
                output = (self.cli("ticket", "merge", "--id", "1") if action == "merge"
                          else self.cli("held", "recheck-merged")).stdout
                self.assertEqual(output, f"not built {ids[1]}: rename not applied in {self.sources[1]}\n")
                built, unbuilt = self.ledger().proposal_findings(issue)
                self.assertIsInstance(built.state, style_ledger.Built)
                self.assertEqual(unbuilt.state, style_ledger.Filed(issue))
                self.assertIsInstance(unbuilt.build_ticket, style_ledger.NoBuildTicket)
        self.assertEqual(self.cli("held", "recheck-merged").stdout, "")

    def test_binding_merge_keeps_unapplied_and_unproved_findings_filed(self) -> None:
        source = "fn f() {\n    let old = input;\n    consume(old);\n    let second = input;\n    consume(second);\n}\n"
        ledger, issue, _ = self.binding_ticket(source, ((2, "old", "fresh"), (4, "second", "next")))
        # The first rename missed a use. The second kept the original declaration.
        self.write(self.sources[0], source.replace("let old", "let fresh"))
        checkpoint = self.commit("Incomplete rename")
        findings = ledger.proposal_findings(issue)
        by_old = {f.before: ledger.applied_check(f, checkpoint) for f in findings}
        self.assertEqual(by_old, {"old": RenameNotApplied(self.sources[0]), "second": RenameNotApplied(self.sources[0])})
        ledger.set_tip(checkpoint, "main")
        ledger.ticket_checkpoint("1", checkpoint)
        not_built = merged_not_built(ledger.ticket_merge("1"))
        self.assertTrue(all(isinstance(f.state, style_ledger.Filed) for f in ledger.proposal_findings(issue)))
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET build_ticket='1' WHERE proposal=?", (str(issue),))
        self.assertEqual(ledger.recheck_merged_findings(), not_built)

    def test_binding_check_needs_a_build_ticket_with_a_saved_base(self) -> None:
        source = "fn f() {\n    let old = input;\n    consume(old);\n}\n"
        ledger, issue, _ = self.binding_ticket(source, ((2, "old", "fresh"),))
        self.write(self.sources[0], source.replace("old", "fresh"))
        checkpoint = self.commit("Rename without a saved base")
        finding, = ledger.proposal_findings(issue)
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET base='' WHERE id='1'")
        self.assertEqual(ledger.applied_check(finding, checkpoint), NoAppliedCheck("rename"))
        ledger.ticket_drop("1")
        finding, = ledger.proposal_findings(issue)
        self.assertIsInstance(finding.build_ticket, style_ledger.NoBuildTicket)
        self.assertEqual(ledger.applied_check(finding, checkpoint), NoAppliedCheck("rename"))

    def test_a_file_rename_check_reads_which_file_is_at_the_commit(self) -> None:
        finding, _ = self.file_rename_finding()
        old, new = "crates/alpha/src/ledger/lock.rs", "crates/alpha/src/ledger/mutation_lock.rs"
        unapplied = self.git("rev-parse", "HEAD")
        _ = self.git("mv", old, new)
        applied = self.commit("Rename the lock module")
        self.write(old, "pub struct MutationLock;\n")
        both = self.commit("Copy the lock module back")
        _ = self.git("rm", "-q", old, new)
        neither = self.commit("Remove both files")
        ledger = self.ledger()
        self.assertEqual(ledger.applied_check(finding, unapplied), RenameNotApplied(old))
        self.assertEqual(ledger.applied_check(finding, applied), AppliedInCode())
        self.assertEqual(ledger.applied_check(finding, both), NoAppliedCheck("rename"))
        self.assertEqual(ledger.applied_check(finding, neither), NoAppliedCheck("rename"))
        # A commit git cannot read is an error, never a missing file.
        with self.assertRaises(style_ledger.CheckCouldNotRun):
            _ = ledger.applied_check(finding, "0" * 40)

    def test_a_folder_at_the_commit_reads_as_a_folder(self) -> None:
        self.write("ledger/lock/guard.rs", "pub struct Guard;\n")
        commit = self.commit("Add the guard module")
        self.assertEqual(self.ledger()._file_at(commit, "ledger/lock"), Folder())  # pyright: ignore[reportPrivateUsage]

    def test_decision_merge_builds_a_file_rename_only_when_it_is_applied(self) -> None:
        finding, issue = self.file_rename_finding()
        ledger = self.ledger()
        for ticket in ("1", "2"):
            ledger.ticket_add(ticket, ticket_owner_id("names"), "proposal", "names", "crates/alpha", [finding.path], [finding.rule],
                              proposal=str(issue), finding_ids=(finding.finding_id,))
            ledger.ticket_assign(ticket, "main")
            if ticket == "2":
                _ = self.git("mv", finding.path, "crates/alpha/src/ledger/mutation_lock.rs")
                _ = self.commit("Rename the lock module")
            checkpoint = self.git("rev-parse", "HEAD")
            ledger.set_tip(checkpoint, "main")
            ledger.ticket_checkpoint(ticket, checkpoint)
            output = self.cli("ticket", "merge", "--id", ticket).stdout
            held, = self.ledger().proposal_findings(issue)
            if ticket == "1":
                self.assertEqual(output, f"not built {finding.finding_id}: rename not applied in {finding.path}\n")
                self.assertEqual(held.state, style_ledger.Filed(issue))
                self.assertIsInstance(held.build_ticket, style_ledger.NoBuildTicket)
            else:
                self.assertEqual(output, "")
                self.assertIsInstance(held.state, style_ledger.Built)

    def test_decision_merge_leaves_a_type_finding_filed_until_a_person_marks_it_built(self) -> None:
        rule, issue, _ = self.decision_findings()
        ledger = self.ledger()
        finding = ledger.hold(rule, self.sources[0], 3, "value", "type", "u32", "u64", self.blob(rule), "outside")
        ledger.file_held(finding.finding_id, issue)
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [self.sources[0]], [rule],
                          proposal=str(issue), finding_ids=(finding.finding_id,))
        ledger.ticket_assign("1", "main")
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_checkpoint("1", self.initial_tip)
        for action in ("merge", "recheck-merged"):
            with self.subTest(action=action):
                output = (self.cli("ticket", "merge", "--id", "1") if action == "merge"
                          else self.cli("held", "recheck-merged")).stdout
                self.assertEqual(output, f"not built {finding.finding_id}: type has no applied check; mark it built with "
                                 + f"style_ledger.py held built --repo {ledger.repo} --id {finding.finding_id} after checking\n")
                held = next(item for item in self.ledger().proposal_findings(issue) if item.finding_id == finding.finding_id)
                self.assertEqual(held.state, style_ledger.Filed(issue))
                self.assertEqual(held.build_ticket, style_ledger.BuildTicket("1"))
        _ = self.cli("held", "built", "--id", finding.finding_id)
        held = next(item for item in self.ledger().proposal_findings(issue) if item.finding_id == finding.finding_id)
        self.assertIsInstance(held.state, style_ledger.Built)

    def test_a_rerun_of_ticket_merge_prints_the_findings_that_wait_for_a_person_again(self) -> None:
        rule, issue, _ = self.decision_findings()
        ledger = self.ledger()
        finding = ledger.hold(rule, self.sources[0], 3, "value", "type", "u32", "u64", self.blob(rule), "outside")
        ledger.file_held(finding.finding_id, issue)
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [self.sources[0]], [rule],
                          proposal=str(issue), finding_ids=(finding.finding_id,))
        ledger.ticket_assign("1", "main")
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_checkpoint("1", self.initial_tip)
        line = (f"not built {finding.finding_id}: type has no applied check; mark it built with "
                + f"style_ledger.py held built --repo {ledger.repo} --id {finding.finding_id} after checking\n")
        self.assertEqual(self.cli("ticket", "merge", "--id", "1").stdout, line)
        self.assertEqual(self.cli("ticket", "merge", "--id", "1").stdout, line)
        _ = self.cli("held", "built", "--id", finding.finding_id)
        self.assertEqual(self.cli("ticket", "merge", "--id", "1").stdout, "")

    def test_held_replace_reopens_the_same_finding_and_restores_its_waived_cell(self) -> None:
        rule = self.rule("replace")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        ledger.ticket_add("1001", ticket_owner_id("read"), "read", "names", "crates/alpha", [self.sources[0]], [rule])
        ledger.ticket_assign("1001", "main")
        finding_id = self.hold_finding(rule, 1, ticket="1001")
        ledger.waive_held(finding_id, style_ledger.WaiveByUnit(ledger.named_held((finding_id,))[0].ticket))
        self.record(rule, self.sources[0], self.initial_tip, "waived", ticket="1001")
        before = ledger.named_held((finding_id,))[0]
        result = self.cli("held", "replace", "--id", finding_id, "--after", "Outcome::Correct")
        self.assertEqual(result.stdout, finding_id + "\n")
        finding, = ledger.named_held((finding_id,))
        self.assertEqual((finding.finding_id, finding.after, finding.state, finding.build_ticket),
                         (finding_id, "Outcome::Correct", style_ledger.Unfiled(), style_ledger.NoBuildTicket()))
        self.assertEqual((finding.rule, finding.path, finding.line, finding.text, finding.kind, finding.before,
                          finding.rule_blob, finding.ticket, finding.waive_undo),
                         (before.rule, before.path, before.line, before.text, before.kind, before.before,
                          before.rule_blob, before.ticket, before.waive_undo))
        self.assertEqual(finding.waive_provenance, style_ledger.WaiveProvenance.UNIT)
        self.assertEqual(latest_held(ledger), {(rule, self.sources[0]): self.initial_tip})
        self.record(rule, self.sources[0], self.initial_tip, "held", ticket="1001")

    def test_held_add_keeps_a_waive_until_explicit_replace(self) -> None:
        rule = self.rule("replace")
        self.set_tip(self.initial_tip)
        finding_id = self.hold_finding(rule, 1)
        ledger = self.ledger()
        ledger.waive_held(finding_id, style_ledger.WaiveByUnit(ledger.named_held((finding_id,))[0].ticket))
        before = self.held_rows(ledger.database)
        self.assertEqual(self.hold_finding(rule, 1), finding_id)
        self.assertEqual(self.held_rows(ledger.database), before)
        _ = self.cli("held", "replace", "--id", finding_id, "--after", "corrected")
        self.assertEqual(ledger.named_held((finding_id,))[0].after, "corrected")

    def legacy_test_file_findings(
        self, ledger: style_ledger.Ledger, rule: str, path: str,
        items: tuple[tuple[int, str, str, str], ...], anchor: str,
    ) -> tuple[style_ledger.HeldFinding, ...]:
        """Seed item rows that predate folding during held add."""
        blob = self.blob(rule)
        rows = tuple(
            (style_ledger._finding_id((rule, path, line, text, blob)),  # pyright: ignore[reportPrivateUsage]
             rule, path, line, text, before, after, blob, anchor)
            for line, text, before, after in items
        )
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.executemany(
                "INSERT INTO held_findings(finding_id,rule,path,line,text,kind,before,after,rule_blob,ticket,"
                + "state,proposal,created_at,updated_at,anchor_commit) "
                + "VALUES (?,?,?,?,?,'restructure',?,?,?,'outside','unfiled','',"
                + "'2026-11-12T00:00:00+00:00','2026-11-12T00:00:00+00:00',?)",
                rows,
            )
        return ledger.named_held(row[0] for row in rows)

    def test_sibling_test_file_moves_fold_at_filing_and_through_the_cli(self) -> None:
        for mode in ("filing", "fold", "add"):
            with self.subTest(mode=mode):
                rule = self.rule("test-moves-" + mode, "tier: D\nfamily: modules\ninput_scope: file\n")
                ledger = self.ledger()
                parent = f"crates/alpha/src/{mode}/mod.rs"
                paths = tuple(f"crates/alpha/src/{mode}/{name}.rs"
                              for name in ("first_tests", "second_tests", "mixed_tests", "ordinary", "missing_tests", "ambiguous_tests"))
                root = "crates/alpha/src/lib.rs"
                self.write(root, (self.repo / root).read_text() + f"\nmod {mode};\n")
                self.write(parent, "#[cfg(test)] mod first_tests;\n#[cfg(test)] mod second_tests;\n"
                           + "#[cfg(test)] mod mixed_tests;\nmod ambiguous_tests;\nmod ambiguous_tests;\n")
                for path in paths:
                    self.write(path, "fn item_1() {}\nfn item_2() {}\nfn item_3() {}\n")
                anchor = self.commit("Declare the sibling test modules")
                originals: list[style_ledger.HeldFinding] = []
                for path in paths:
                    items = tuple(
                        (line, f"fn item_{line}() {{}}", f"item_{line} lives in {path}.",
                         f"Move item_{line} into the inline {'other_tests' if path == paths[2] and line == 3 else 'tests'} module in {parent}.")
                        for line in range(1, 4)
                    )
                    if mode == "add":
                        for line, text, before, after in items:
                            finding = ledger.hold(rule, path, line, text, "restructure", before, after,
                                                  self.blob(rule), "outside")
                            originals.append(finding)
                            if path in paths[:3]:
                                self.assertIsInstance(finding.state, style_ledger.Withdrawn)
                    else:
                        originals.extend(self.legacy_test_file_findings(ledger, rule, path, items, anchor))
                issue = self.root / (mode + ".md")
                if mode == "filing":
                    self.write(parent, "")
                    _ = self.commit("Remove the current declarations after judgment")
                    for finding in originals:
                        ledger.file_held(finding.finding_id, issue)
                    live = tuple(finding for finding in ledger.proposal_findings(issue)
                                 if isinstance(finding.state, style_ledger.Filed))
                elif mode == "fold":
                    result = self.cli("held", "fold-test-files")
                    self.assertIn("folded 3 files: 9 -> 3 findings\n", result.stdout)
                    self.assertEqual(len(result.stdout.splitlines()), 4)
                    live = tuple(finding for finding in ledger.held_findings(style_ledger.HeldFindingsInState("unfiled"))
                                 if finding.rule == rule)
                    before = self.held_rows(ledger.database)
                    self.assertEqual(self.cli("held", "fold-test-files").stdout, "folded 0 files: 0 -> 0 findings\n")
                    self.assertEqual(self.held_rows(ledger.database), before)
                else:
                    original = originals[0]
                    result = self.cli("held", "add", "--rule", rule, "--path", original.path,
                                      "--line", str(original.line), "--text", original.text, "--kind", original.kind,
                                      "--before", original.before, "--after", original.after,
                                      "--rule-blob", original.rule_blob, "--ticket", original.ticket)
                    self.assertEqual(result.stdout, original.finding_id + "\n")
                    ledger.file_held(original.finding_id, issue)
                    added = ledger.hold(rule, original.path, 4, "fn item_4() {}", "restructure", "Separate test item.",
                                        f"Move item_4 into the inline tests module in {parent}.", self.blob(rule), "outside")
                    originals.append(added)
                    self.assertIsInstance(added.state, style_ledger.Withdrawn)
                    filed, = ledger.proposal_findings(issue)
                    self.assertIsInstance(filed.state, style_ledger.Filed)
                    live = tuple(finding for state in ("unfiled", "filed")
                                 for finding in ledger.held_findings(style_ledger.HeldFindingsInState(state))
                                 if finding.rule == rule)
                self.assertEqual(len(live), 12)
                for path in paths[:3]:
                    whole, = tuple(finding for finding in live if finding.path == path)
                    self.assertEqual(whole.line, 1)
                    self.assertIn(f"Move the whole file {path}", whole.after)
                    declaring, module = parent, path.rsplit("/", 1)[1][:-3]
                    self.assertIn(f"inline {module} module in {declaring}", whole.after)
                    for original in (finding for finding in originals if finding.path == path):
                        history, = ledger.named_held((original.finding_id,))
                        self.assertIsInstance(history.state, style_ledger.Withdrawn)
                        assert isinstance(history.state, style_ledger.Withdrawn)
                        self.assertEqual(history.state.by, style_ledger.DuplicateOf(whole.finding_id))
                        self.assertEqual((history.line, history.text, history.before, history.after),
                                         (original.line, original.text, original.before, original.after))
                for path in paths[3:]:
                    self.assertEqual(sum(finding.path == path for finding in live), 3)

    def test_test_file_folding_resolves_the_supported_live_forms(self) -> None:
        scan_lints = '''#[cfg_attr(
    test,
    allow(
        clippy::expect_used,
        clippy::panic,
        reason = "tests should panic on unexpected values"
    )
)]'''
        for parent, declaration, source in (
                ("census/herdr.rs", '#[cfg(test)] #[path = "herdr_tests.rs"] mod tests;', "census/herdr_tests.rs"),
                ("census/hierarchy.rs", '#[cfg(test)] #[path = "hierarchy_file_tests.rs"] mod file_tests;',
                 "census/hierarchy_file_tests.rs"),
                ("render/mod.rs", '#[cfg(test)] #[path = "accounts_grid_tests.rs"] mod accounts_grid_tests;',
                 "render/accounts_grid_tests.rs"),
                ("render/mod.rs", '#[path = "drawn_frame_tests.rs"] #[cfg(test)] mod drawn_frame_tests;',
                 "render/drawn_frame_tests.rs"),
                ("render/mod.rs", "#[cfg(test)] mod word_contrast_tests;", "render/word_contrast_tests.rs"),
                ("census/worker_dispatch/mod.rs", "#[cfg(test)] mod prompt_opening_tests;",
                 "census/worker_dispatch/prompt_opening_tests.rs"),
                ("census/scan/census.rs", '#[cfg(test)] #[path = "census_tests.rs"] mod tests;',
                 "census/scan/census_tests.rs"),
                ("census/scan/conditional.rs", '#[cfg(test)] #[path = "conditional_tests.rs"] mod tests;',
                 "census/scan/conditional_tests.rs"),
                ("owner.rs", "#[cfg(test)] mod plain_tests;", "owner/plain_tests.rs"),
                ("lib.rs", "#[cfg(test)] mod root_tests;", "root_tests.rs"),
                ("main.rs", "#[cfg(test)] mod root_tests;", "root_tests.rs")):
            with self.subTest(parent=parent, declaration=declaration):
                case = StyleLedgerFindingsTests()
                case.setUp()
                try:
                    rule = case.rule("test-move-forms", "tier: D\nfamily: modules\ninput_scope: file\n")
                    root = "crates/alpha/src/"
                    case.write(root + "lib.rs", "mod census;\nmod render;\nmod owner;\n")
                    scan_attribute = scan_lints if parent == "census/scan/conditional.rs" else '#[cfg(\n    feature = "scan"\n)]'
                    inner_attribute = ('#![cfg_attr(test, cfg_attr(feature = "scan", allow(dead_code)), doc = "Scan")]'
                                       if parent == "census/scan/conditional.rs" else '#![cfg(\n    feature = "scan"\n)]')
                    case.write(root + "census/mod.rs", "mod herdr;\nmod hierarchy;\nmod worker_dispatch;\n"
                               + scan_attribute + "\npub(crate) mod scan;\n")
                    case.write(root + "census/scan/mod.rs",
                               inner_attribute + "\npub(crate) mod census;\npub(crate) mod conditional;\n")
                    if parent == "main.rs":
                        _ = (case.repo / root / "lib.rs").unlink()
                    case.write(root + parent, declaration + "\n")
                    path = root + source
                    case.write(path, "fn moved_fixture() {}\n")
                    _ = case.commit("Declare a supported sibling test module")
                    ledger = case.ledger()
                    _ = case.legacy_test_file_findings(
                        ledger, rule, path,
                        tuple((line, f"item_{line}", "Separate test item.", f"Move item_{line} into {root + parent}.")
                              for line in (1, 2)), "")
                    folded, = ledger.fold_test_files()
                    live, = ledger.held_findings(style_ledger.HeldFindingsInState("unfiled"))
                    self.assertEqual(folded.path, path)
                    self.assertEqual(folded.declaring_file, root + parent)
                    self.assertIn(root + parent, live.after)
                finally:
                    case.doCleanups()

    def test_test_file_folding_keeps_unsupported_and_ambiguous_findings(self) -> None:
        whole = "Inline the whole test file."
        for declaration, other, module_attribute, after in (
                ("mod widget_tests;", "", "", whole),
                ("#[cfg(test)] pub mod widget_tests;", "", "", whole),
                ('#[cfg(test)] #[path = "../widget_tests.rs"] mod tests;', "", "", whole),
                ('#[cfg(test)] #[path = r"widget_tests.rs"] mod tests;', "", "", whole),
                ('#[cfg(test)] #[path = 17] mod tests;', "", "", whole),
                ('#[cfg(test)] #[path = "widget_tests.rs"] #[path = "other.rs"] mod tests;', "", "", whole),
                ("#[cfg(test)] #[allow(dead_code)] mod widget_tests;", "", "", whole),
                ('#[cfg_attr(all(), path = "widget_tests.rs")] mod tests;', "", "", whole),
                ("#[cfg(test)] mod widget_tests;", "", '#[cfg_attr(test, path = "owner.rs")]', whole),
                ("#[cfg(test)] mod widget_tests;", "", '#[cfg_attr(test, cfg_attr(all(), path = "owner.rs"))]', whole),
                ("#[cfg(test)] mod widget_tests;", "", '#[cfg_attr(test, custom_macro)]', whole),
                ("#[cfg(test)] mod widget_tests;",
                 '#[cfg(test)] #[path = "widget_tests.rs"] mod shared_tests;', "", whole),
                # A supported declaration: a finding that does not move its item into lib.rs keeps its own row.
                ("#[cfg(test)] mod widget_tests;", "", "", whole),
                ("#[cfg(test)] mod widget_tests;", "", "",
                 "Replace widget_tests.rs with a widget_tests/ directory. widget_tests/mod.rs keeps the fixtures."),
                ("#[cfg(test)] mod widget_tests;", "", "", "Move the item into the inline tests in crates/alpha/src/owner.rs."),
                ("#[cfg(test)] mod widget_tests;", "", "", "Move the item into lib.rs and its fixture into owner.rs.")):
            with self.subTest(declaration=declaration, other=other, module_attribute=module_attribute, after=after):
                case = StyleLedgerFindingsTests()
                case.setUp()
                try:
                    rule = case.rule("test-move-unsupported", "tier: D\nfamily: modules\ninput_scope: file\n")
                    path = "crates/alpha/src/" + ("owner/" if module_attribute else "") + "widget_tests.rs"
                    if module_attribute:
                        case.write("crates/alpha/src/lib.rs", module_attribute + "\npub(crate) mod owner;\n")
                        case.write("crates/alpha/src/owner.rs", declaration + "\n")
                    else:
                        case.write("crates/alpha/src/lib.rs", declaration + "\n" + ("mod other;\n" if other else ""))
                    if other:
                        case.write("crates/alpha/src/other.rs", other + "\n")
                    case.write(path, "fn moved_fixture() {}\n")
                    _ = case.commit("Declare an unsupported or ambiguous test module")
                    ledger = case.ledger()
                    originals = tuple(ledger.hold(rule, path, line, f"item_{line}", "restructure", "Separate test item.",
                                                  after, case.blob(rule), "outside")
                                      for line in (1, 2))
                    self.assertEqual(ledger.fold_test_files(), ())
                    live = ledger.held_findings(style_ledger.HeldFindingsInState("unfiled"))
                    self.assertEqual({item.finding_id for item in live}, {item.finding_id for item in originals})
                finally:
                    case.doCleanups()

    def test_unfold_returns_findings_that_an_old_fold_took_without_moving_them_into_its_file(self) -> None:
        self._check_unfold("direct")

    def test_unfold_cli_reports_verified_then_unchanged(self) -> None:
        self._check_unfold("cli")

    def test_unfold_rolls_back_both_tables_when_verification_fails(self) -> None:
        self._check_unfold("rollback")

    def _check_unfold(self, mode: Literal["cli", "direct", "rollback"]) -> None:
        rule = self.rule("test-unfold", "tier: D\nfamily: modules\ninput_scope: file\n")
        root = "crates/alpha/src/"
        self.write(root + "lib.rs", "#[cfg(test)] mod widget_tests;\n#[cfg(test)] mod split_tests;\n")
        for name in ("widget_tests", "split_tests"):
            self.write(root + name + ".rs", "fn moved_fixture() {}\n")
        _ = self.commit("Declare two sibling test modules")
        ledger = self.ledger()
        split = "Replace {0}.rs with a {0}/ directory. {0}/mod.rs keeps the shared fixtures."
        moved, elsewhere, filed = self.legacy_test_file_findings(ledger, rule, root + "widget_tests.rs", (
            (1, "item_1", "Separate test item.", f"Move item_1 into the inline tests module in {root}lib.rs."),
            (2, "item_2", "Separate test item.", "Move item_2 into the inline tests in crates/alpha/src/owner.rs."),
            (3, "item_3", "Separate test item.", split.format("widget_tests"))), "")
        alone, = self.legacy_test_file_findings(
            ledger, rule, root + "split_tests.rs", ((1, "item_1", "Split the file.", split.format("split_tests")),), "")
        issue = self.root / "decision.md"
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET state='filed',proposal=? WHERE finding_id=?",
                                   (str(issue), filed.finding_id))
        # Reproduce the old fold with valid moves. Restore the original instructions before verification.
        originals = (elsewhere, filed, alone)
        with closing(sqlite3.connect(ledger.database)) as connection:
            with connection:
                _ = connection.executemany("UPDATE held_findings SET after=? WHERE finding_id=?",
                                           [(moved.after, row.finding_id) for row in originals])
            folds = {group.path: group for group in ledger.fold_test_files()}
            with connection:
                _ = connection.executemany("UPDATE held_findings SET after=? WHERE finding_id=?",
                                           [(row.after, row.finding_id) for row in originals])
        kept, emptied = folds[root + "widget_tests.rs"], folds[root + "split_tests.rs"]
        build = self.root / "build"
        build.mkdir()
        _ = self.enterContext(build_folders.use_build_root(build))
        if mode == "rollback":
            def withdrawals() -> list[tuple[object, ...]]:
                with closing(sqlite3.connect(ledger.database)) as reader:
                    return cast(list[tuple[object, ...]], reader.execute(
                        "SELECT * FROM fold_withdrawals ORDER BY finding_id").fetchall())

            before = self.held_rows(ledger.database)
            prior_withdrawals = withdrawals()
            # Report the original work again when verification checks for remaining changes.
            read_plan = cast(Callable[[], style_ledger.UnfoldPlan], getattr(ledger, "_read_unfold"))
            with mock.patch.object(ledger, "_read_unfold", return_value=read_plan()) as plan:
                with self.assertRaises(style_ledger.LedgerError) as failure:
                    _ = ledger.unfold_test_files()
            self.assertEqual(plan.call_count, 2)
            with self.subTest(table="held_findings"):
                self.assertEqual(self.held_rows(ledger.database), before)
            with self.subTest(table="fold_withdrawals"):
                self.assertEqual(withdrawals(), prior_withdrawals)
            self.assertEqual(str(failure.exception),
                             "held unfold-test-files did not verify. SQLite rolled back the writes. The ledger did not change.")
            return

        def files() -> set[Path]:
            return set(ledger.database.parent.iterdir()) | set(build.rglob("*"))

        initial = files()
        if mode == "cli":
            result = self.cli("held", "unfold-test-files")
            self.assertEqual(result.stdout, f"{rule}: restored unfiled 2, restored filed 1, folds kept 1, "
                             + "folds withdrawn 1\nverified\n")
            self.assertEqual(files(), initial)
            self.assertEqual(self.cli("held", "unfold-test-files").stdout,
                             f"{rule}: restored unfiled 0, restored filed 0, folds kept 1, folds withdrawn 0\nunchanged\n")
        else:
            with mock.patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
                unfolded = ledger.unfold_test_files()
                connect.assert_not_called()
            self.assertEqual(unfolded.rules, (style_ledger.UnfoldedRule(rule, 2, 1, 1, 1),))
            self.assertEqual(unfolded.status, "verified")
            self.assertEqual(files(), initial)
            again = ledger.unfold_test_files()
            self.assertEqual(again.rules, (style_ledger.UnfoldedRule(rule, 0, 0, 1, 0),))
            self.assertEqual(again.status, "unchanged")
        self.assertEqual(files(), initial)
        returned = (replace(elsewhere, state=style_ledger.Unfiled()), replace(filed, state=style_ledger.Filed(issue)),
                    replace(alone, state=style_ledger.Unfiled()))
        self.assertEqual(set(ledger.named_held(finding.finding_id for finding in returned)), set(returned))
        still, = ledger.named_held((moved.finding_id,))
        self.assertEqual(still.state, style_ledger.Withdrawn(style_ledger.NoDecision(), style_ledger.DuplicateOf(kept.finding_id)))
        whole, = ledger.named_held((kept.finding_id,))
        gone, = ledger.named_held((emptied.finding_id,))
        self.assertEqual(whole.state, style_ledger.Filed(issue))
        assert isinstance(gone.state, style_ledger.Withdrawn) and isinstance(gone.state.by, style_ledger.FoldUndone)
        self.assertEqual(style_ledger.withdrawn_line(gone.state.by),
                         f"fold undone at {gone.state.by.at}; its item findings returned")
        # The fixed fold does not take the returned findings again.
        self.assertEqual(ledger.fold_test_files(), ())

    def test_a_new_test_file_anchor_gets_a_new_aggregate_after_the_old_one_is_built(self) -> None:
        rule = self.rule("test-move-anchors", "tier: D\nfamily: modules\ninput_scope: file\n")
        path = "crates/alpha/src/anchor/widget_tests.rs"
        root = "crates/alpha/src/lib.rs"
        self.write(root, (self.repo / root).read_text() + "\nmod anchor;\n")
        self.write("crates/alpha/src/anchor/mod.rs", "#[cfg(test)] mod widget_tests;\n")
        ledger = self.ledger()
        aggregates: list[str] = []
        anchor = ""
        for generation in range(3):
            with self.subTest(generation=generation):
                if generation < 2:
                    self.write(path, f"fn item_{generation}() {{}}\n")
                    anchor = self.commit("Change the sibling test file")
                items = self.legacy_test_file_findings(
                    ledger, rule, path,
                    tuple((generation * 2 + line, f"item_{generation}_{line}", f"Separate item {generation}_{line}.",
                           "Move the item into crates/alpha/src/anchor/mod.rs.") for line in (1, 2)), anchor)
                result = ledger.fold_test_files()
                live = ledger.held_findings(style_ledger.HeldFindingsInState("unfiled"))
                if generation == 2:
                    self.assertEqual(result, ())
                    self.assertEqual({finding.finding_id for finding in live}, {item.finding_id for item in items})
                    for item in items:
                        retained, = ledger.named_held((item.finding_id,))
                        self.assertIsInstance(retained.state, style_ledger.Unfiled)
                else:
                    group, = result
                    aggregate, = live
                    self.assertEqual(group.finding_id, aggregate.finding_id)
                    self.assertNotIn(aggregate.finding_id, aggregates)
                    aggregates.append(aggregate.finding_id)
                    with closing(sqlite3.connect(ledger.database)) as connection, connection:
                        stored_anchor, = cast(tuple[str], connection.execute(
                            "SELECT anchor_commit FROM held_findings WHERE finding_id=?", (aggregate.finding_id,)).fetchone())
                        self.assertEqual(stored_anchor, anchor)
                        _ = connection.execute("UPDATE held_findings SET state='built',built_at='read' WHERE finding_id=?",
                                               (aggregate.finding_id,))
                for identity in aggregates:
                    previous, = ledger.named_held((identity,))
                    self.assertIsInstance(previous.state, style_ledger.Built)

    def test_hold_of_a_different_change_at_a_held_site_gets_its_own_row(self) -> None:
        rule = self.rule("change-ids")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        blob = self.blob(rule)
        change: tuple[style_ledger.FindingKind, str, str] = ("rename", "old", "new")
        others: tuple[tuple[str, tuple[style_ledger.FindingKind, str, str]], ...] = (
            ("after", ("rename", "old", "other")), ("kind", ("type", "old", "new")),
            ("before", ("rename", "older", "new")))

        def hold(line: int, held: tuple[style_ledger.FindingKind, str, str]) -> style_ledger.HeldFinding:
            return ledger.hold(rule, self.sources[0], line, "value", *held, blob, "outside")

        def finding_id(fields: tuple[str | int, ...]) -> str:
            return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()[:16]

        for line, (name, other) in enumerate(others, 1):
            with self.subTest(differs=name):
                site = (rule, self.sources[0], line, "value", blob)
                # The same change twice is one row at today's id, so a row from before this change keeps its id.
                today = finding_id(site)
                self.assertEqual(hold(line, change).finding_id, today)
                rows = self.held_rows(ledger.database)
                self.assertEqual(hold(line, change).finding_id, today)
                self.assertEqual(self.held_rows(ledger.database), rows)
                second = hold(line, other)
                self.assertEqual((second.finding_id, second.kind, second.before, second.after),
                                 (finding_id((*site, *other)), *other))
                count = len(self.held_rows(ledger.database))
                self.assertEqual((hold(line, change).finding_id, hold(line, other).finding_id),
                                 (today, second.finding_id))
                self.assertEqual(len(self.held_rows(ledger.database)), count)
                kept, = ledger.named_held((today,))
                self.assertEqual((kept.kind, kept.before, kept.after), change)

    def test_hold_returns_its_change_when_another_writer_changes_the_row_after_the_commit(self) -> None:
        rule = self.rule("change-race")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        held = cast(Callable[[style_ledger.Ledger, str], style_ledger.HeldFinding],
                    getattr(style_ledger.Ledger, "_held"))
        waiting: list[str] = []

        def held_with_another_writer(self_: style_ledger.Ledger, finding_id: str) -> style_ledger.HeldFinding:
            # Another writer changes the row now if no lock stops it, else right after the commit.
            try:
                with closing(sqlite3.connect(ledger.database, timeout=0)) as connection, connection:
                    _ = connection.execute("UPDATE held_findings SET after='other' WHERE finding_id=?",
                                           (finding_id,))
            except sqlite3.OperationalError:
                waiting.append(finding_id)
            return held(self_, finding_id)

        def hold() -> style_ledger.HeldFinding:
            return ledger.hold(rule, self.sources[0], 1, "value", "rename", "old", "new", self.blob(rule), "outside")

        first = hold()
        # The second call returns the existing row; the third inserts a row at the second id.
        for path in ("existing row", "insert"):
            with self.subTest(path=path):
                with mock.patch.object(style_ledger.Ledger, "_held", held_with_another_writer):
                    finding = hold()
                self.assertEqual(finding.after, "new")
                self.assertEqual(len(waiting), 1)
                with closing(sqlite3.connect(ledger.database)) as connection, connection:
                    _ = connection.execute("UPDATE held_findings SET after='other' WHERE finding_id=?",
                                           (waiting.pop(),))
                self.assertEqual(ledger.named_held((finding.finding_id,))[0].after, "other")
        self.assertEqual(len(self.held_rows(ledger.database)), 2)
        self.assertEqual(ledger.named_held((first.finding_id,))[0].after, "other")

    def test_decline_keeps_a_nonempty_actor_when_it_overrides_a_unit_waive(self) -> None:
        rule = self.rule("decline-actor")
        self.set_tip(self.initial_tip)
        finding_id = self.hold_finding(rule, 1)
        ledger = self.ledger()
        finding, = ledger.named_held((finding_id,))
        ledger.waive_held(finding_id, style_ledger.WaiveByUnit(finding.ticket))
        _ = ledger.decline_findings((finding_id,), "Keep this name", style_ledger.WaiveByPerson("user"))
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute("SELECT waive_provenance,waived_by FROM held_findings WHERE finding_id=?",
                                                (finding_id,)).fetchone(), ("person", "user"))
        self.assertEqual(ledger.named_held((finding_id,))[0].waive_actor, style_ledger.WaiveByPerson("user"))

    def test_decline_rejects_a_unit_and_keeps_person_and_ledger_waives_protected(self) -> None:
        rule = self.rule("decline-protection")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        for line, actor in enumerate((style_ledger.WaiveByPerson("ana"), style_ledger.WaiveByLedger()), 1):
            with self.subTest(actor=actor):
                finding_id = self.hold_finding(rule, line)
                finding, = ledger.named_held((finding_id,))
                ledger.waive_held(finding_id, actor)
                before = ledger.database.read_bytes()
                invalid_actor = cast(style_ledger.WaiveByPerson | style_ledger.WaiveByLedger,
                                     cast(object, style_ledger.WaiveByUnit(finding.ticket)))
                with self.assertRaisesRegex(style_ledger.LedgerError, "decline requires a person or the ledger"):
                    _ = ledger.decline_findings((finding_id,), "Keep this name", invalid_actor)
                self.assertEqual(ledger.database.read_bytes(), before)
                _ = ledger.decline_findings((finding_id,), "Keep this name", actor)
                self.assertEqual(ledger.named_held((finding_id,))[0].waive_actor, actor)
                before = ledger.database.read_bytes()
                with self.assertRaisesRegex(style_ledger.LedgerError, finding_id):
                    _ = ledger.replace_held(finding_id, "corrected")
                self.assertEqual(ledger.database.read_bytes(), before)

    def test_held_replace_refuses_a_ledger_waive_without_writing(self) -> None:
        rule = self.rule("ledger-waive")
        self.set_tip(self.initial_tip)
        finding_id = self.hold_finding(rule, 1)
        ledger = self.ledger()
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET state='waived',waive_provenance='ledger',waived_by='ledger' WHERE finding_id=?",
                                   (finding_id,))
        for person in ((), ("--person", "ana")):
            with self.subTest(person=person):
                before = ledger.database.read_bytes()
                result = self.cli("held", "replace", "--id", finding_id, "--after", "corrected", *person, success=False)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(finding_id, result.stderr)
                self.assertIn("ledger", result.stderr)
                self.assertEqual(ledger.database.read_bytes(), before)

    def test_held_replace_preserves_person_waives_and_replaces_only_a_unit_waive(self) -> None:
        rule = self.rule("waive-origin")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        person_id = self.hold_finding(rule, 1)
        issue = self.root / "declined.md"
        ledger.file_held(person_id, issue)
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET person_read_by='ana' WHERE finding_id=?", (person_id,))
        self.record(rule, self.sources[0], self.initial_tip, "held")
        _ = ledger.decline_findings((person_id,), "Keep the old name", style_ledger.WaiveByPerson("user"))
        # A declined decision can also waive a new, unfiled finding before any judgment exists.
        unfiled_id = self.hold_finding(rule, 2)
        _ = ledger.decline_findings((unfiled_id,), "Keep this name too", style_ledger.WaiveByPerson("user"))
        for finding_id in (person_id, unfiled_id):
            with self.subTest(finding_id=finding_id):
                before = ledger.database.read_bytes()
                result = self.cli("held", "replace", "--id", finding_id, "--after", "corrected", success=False)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(finding_id, result.stderr)
                self.assertIn("person", result.stderr)
                self.assertEqual(ledger.database.read_bytes(), before)
        unit_id = self.hold_finding(rule, 3)
        ledger.waive_held(unit_id, style_ledger.WaiveByUnit("36001"))
        result = self.cli("held", "replace", "--id", unit_id, "--after", "corrected")
        self.assertEqual(result.stdout, unit_id + "\n")
        unit, = ledger.named_held((unit_id,))
        self.assertEqual((unit.after, unit.state), ("corrected", style_ledger.Unfiled()))

    def test_held_waive_records_the_caller_and_replace_protects_a_person(self) -> None:
        rule = self.rule("explicit-waive")
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        person_id = self.hold_finding(rule, 1)
        _ = self.cli("held", "waive", "--id", person_id, "--person", "ana")
        person, = ledger.named_held((person_id,))
        self.assertEqual(person.waive_actor, style_ledger.WaiveByPerson("ana"))
        for flags in ((), ("--person", "ana")):
            with self.subTest(flags=flags):
                before = ledger.database.read_bytes()
                result = self.cli("held", "replace", "--id", person_id, "--after", "corrected", *flags, success=False)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(person_id, result.stderr)
                self.assertIn("person", result.stderr)
                self.assertEqual(ledger.database.read_bytes(), before)
        unit_id = self.hold_finding(rule, 2)
        # The caller supplies the ticket even when the finding has already been filed.
        ledger.file_held(unit_id, self.root / "unit-waive.md")
        _ = self.cli("held", "waive", "--id", unit_id, "--ticket", "36001")
        unit, = ledger.named_held((unit_id,))
        self.assertEqual(unit.waive_actor, style_ledger.WaiveByUnit("36001"))
        _ = self.cli("held", "replace", "--id", unit_id, "--after", "corrected")
        replaced, = ledger.named_held((unit_id,))
        self.assertEqual((replaced.finding_id, replaced.after, replaced.state),
                         (unit_id, "corrected", style_ledger.Unfiled()))

    def test_held_waive_requires_exactly_one_nonblank_actor(self) -> None:
        rule = self.rule("waive-actor")
        finding_id = self.hold_finding(rule, 1)
        ledger = self.ledger()
        for flags in ((), ("--ticket", "outside", "--person", "ana"),
                      ("--ticket", " "), ("--person", " "), ("--ticket", "another-ticket")):
            with self.subTest(flags=flags):
                before = ledger.database.read_bytes()
                result = self.cli("held", "waive", "--id", finding_id, *flags, success=False)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                if not flags:
                    self.assertIn("one of the arguments --ticket --person is required", result.stderr)
                elif "--ticket" in flags and "--person" in flags:
                    self.assertIn("not allowed with argument --ticket", result.stderr)
                elif flags[-1] == "another-ticket":
                    self.assertIn("did not judge this finding", result.stderr)
                else:
                    self.assertIn("requires a", result.stderr)
                self.assertEqual(ledger.database.read_bytes(), before)

    def test_a_persons_explicit_waive_protects_an_existing_unit_waive(self) -> None:
        rule = self.rule("repeat-waive")
        finding_id = self.hold_finding(rule, 1)
        ledger = self.ledger()
        ledger.waive_held(finding_id, style_ledger.WaiveByUnit("36001"))
        ledger.waive_held(finding_id, style_ledger.WaiveByPerson("ana"))
        before = ledger.database.read_bytes()
        ledger.waive_held(finding_id, style_ledger.WaiveByUnit("36001"))
        self.assertEqual(ledger.database.read_bytes(), before)
        finding, = ledger.named_held((finding_id,))
        self.assertEqual(finding.waive_actor, style_ledger.WaiveByPerson("ana"))
        with self.assertRaisesRegex(style_ledger.LedgerError, finding_id + ".*person"):
            _ = ledger.replace_held(finding_id, "corrected")
        self.assertEqual(ledger.database.read_bytes(), before)

    def test_held_replace_requires_and_records_a_person_for_an_unrecorded_waive(self) -> None:
        rule = self.rule("legacy-replace")
        self.set_tip(self.initial_tip)
        finding_id = self.hold_finding(rule, 1)
        ledger = self.ledger()
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET state='waived',waive_provenance='unrecorded' WHERE finding_id=?",
                                   (finding_id,))
        self.record(rule, self.sources[0], self.initial_tip, "waived")
        for flags in ((), ("--person", " ")):
            with self.subTest(flags=flags):
                before = ledger.database.read_bytes()
                result = self.cli("held", "replace", "--id", finding_id, "--after", "corrected", *flags, success=False)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(ledger.database.read_bytes(), before)
        result = self.cli("held", "replace", "--id", finding_id, "--after", "corrected", "--person", "ana")
        self.assertEqual(result.stdout, finding_id + "\n")
        finding, = ledger.named_held((finding_id,))
        self.assertEqual((finding.finding_id, finding.after, finding.state, finding.waive_undo),
                         (finding_id, "corrected", style_ledger.Unfiled(), style_ledger.WaiveUndoneBy("ana")))
        self.assertEqual(latest_held(ledger), {(rule, self.sources[0]): self.initial_tip})

    def test_held_replace_refuses_each_non_waived_state_without_writes(self) -> None:
        _, _, ids = self.decision_findings()
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        for state in ("unfiled", "filed", "built", "withdrawn"):
            with self.subTest(state=state):
                with closing(sqlite3.connect(ledger.database)) as connection, connection:
                    _ = connection.execute("UPDATE held_findings SET state=? WHERE finding_id=?", (state, ids[0]))
                before = self.held_rows(ledger.database)
                result = self.cli("held", "replace", "--id", ids[0], "--after", "new", success=False)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stderr.strip(), f"style_ledger: {ids[0]}: cannot replace a {state} finding")
                self.assertEqual(self.held_rows(ledger.database), before)

    def test_held_replace_refuses_legacy_waives_without_unit_provenance(self) -> None:
        rule = self.rule("legacy-waive")
        self.set_tip(self.initial_tip)
        finding_id = self.hold_finding(rule, 1)
        ledger = self.ledger()
        ledger.waive_held(finding_id, style_ledger.WaiveByUnit(ledger.named_held((finding_id,))[0].ticket))
        database = ledger.database
        ledger.close()
        with closing(sqlite3.connect(database)) as connection, connection:
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN waive_provenance")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN waived_by")
            _ = connection.execute("DROP TABLE ticket_widened_paths")
            _ = connection.execute("ALTER TABLE tickets DROP COLUMN reservation_session_dir")
            _ = connection.execute("ALTER TABLE tickets DROP COLUMN reservation_phase")
            _ = connection.execute("ALTER TABLE processed_tips DROP COLUMN reason")
            _ = connection.execute("DROP TABLE refill_results")
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN built_at")
            remove_generation_schema(connection)
            _ = connection.execute("UPDATE schema_version SET version=18")
        migrated = self.ledger()
        finding, = migrated.named_held((finding_id,))
        self.assertEqual(finding.waive_provenance, style_ledger.WaiveProvenance.UNRECORDED)
        before = database.read_bytes()
        with self.assertRaisesRegex(style_ledger.LedgerError, finding_id + ".*unrecorded"):
            _ = migrated.replace_held(finding_id, "corrected")
        self.assertEqual(database.read_bytes(), before)
        migrated.waive_held(finding_id, style_ledger.WaiveByUnit("36001"))
        self.assertEqual(migrated.named_held((finding_id,))[0].waive_provenance, style_ledger.WaiveProvenance.UNRECORDED)

    def test_held_replace_does_not_create_or_overwrite_other_cell_verdicts(self) -> None:
        rule = self.rule("replace")
        self.set_tip(self.initial_tip)
        finding_id = self.hold_finding(rule, 1)
        ledger = self.ledger()
        for verdict in ("missing", "clean", "exception"):
            with self.subTest(verdict=verdict):
                if verdict != "missing":
                    self.record(rule, self.sources[0], self.initial_tip, verdict)
                ledger.waive_held(finding_id, style_ledger.WaiveByUnit(ledger.named_held((finding_id,))[0].ticket))
                _ = self.cli("held", "replace", "--id", finding_id, "--after", "Outcome::Correct")
                self.assertEqual(latest_held(ledger), {})
                self.assertEqual(self.states(rule)[self.sources[0]], "open" if verdict == "missing" else "current")

    def test_held_add_of_a_built_row_names_reopen_only_when_its_rename_is_not_in_the_code(self) -> None:
        rule, issue, ids = self.decision_findings()
        self.write(self.sources[0], "pub enum Outcome { New }\n")
        self.write(self.sources[1], "pub enum Outcome { Old }\n")
        tip = self.commit("Rename one of two")
        ledger = self.ledger()
        ledger.set_tip(tip, "main")
        # Merges before the applied check marked each finding built without reading the code.
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET state='built'")
        before = self.held_rows(ledger.database)
        hint = f"built, but not in the code at {tip[:7]}: run style_proposals.py reopen --all (issue {issue})\n"
        for index, (finding_id, notice) in enumerate(((ids[0], ""), (ids[1], hint))):
            result = self.cli(
                "held", "add", "--rule", rule, "--path", self.sources[index], "--line", str(index + 1),
                "--text", "required change", "--kind", "rename", "--before", "Outcome::Old",
                "--after", "Outcome::New", "--rule-blob", self.blob(rule), "--ticket", "outside",
            )
            self.assertEqual((result.stdout, result.stderr), (finding_id + "\n", notice))
        self.assertEqual(self.held_rows(ledger.database), before)
        self.assertEqual([finding.state for finding in self.ledger().proposal_findings(issue)],
                         [style_ledger.Built(issue), style_ledger.Built(issue)])

    def test_held_add_of_a_built_row_that_a_person_read_names_no_reopen(self) -> None:
        rule, issue, ids = self.decision_findings()
        self.write(self.sources[1], "pub enum Outcome { Old }\n")
        tip = self.commit("Keep Old")
        ledger = self.ledger()
        ledger.set_tip(tip, "main")
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET state='built'")
        ledger.record_person_applied({ids[1]: style_ledger.ReadByPerson("nate")})
        result = self.cli(
            "held", "add", "--rule", rule, "--path", self.sources[1], "--line", "2", "--text", "required change",
            "--kind", "rename", "--before", "Outcome::Old", "--after", "Outcome::New", "--rule-blob", self.blob(rule),
            "--ticket", "outside",
        )
        self.assertEqual((result.stdout, result.stderr), (ids[1] + "\n", ""))
        self.assertEqual(self.ledger().proposal_findings(issue)[1].reading, style_ledger.ReadByPerson("nate"))

    def test_a_ticket_merge_that_finds_the_rename_applied_clears_a_person_reading(self) -> None:
        rule, issue, ids = self.decision_findings()
        ledger = self.ledger()
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET state='built' WHERE finding_id=?", (ids[0],))
        ledger.return_to_filed({ids[0]: style_ledger.ReadByPerson("nate")})
        self.assertEqual(ledger.proposal_findings(issue)[0].reading, style_ledger.ReadByPerson("nate"))
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [self.sources[0]], [rule],
                          proposal=str(issue), finding_ids=ids[:1])
        ledger.ticket_assign("1", "main")
        self.write(self.sources[0], "pub enum Outcome { New }\n")
        checkpoint = self.commit("Rename Old to New")
        ledger.set_tip(checkpoint, "main")
        ledger.ticket_checkpoint("1", checkpoint)
        self.assertEqual(ledger.ticket_merge("1"), ())
        held = ledger.proposal_findings(issue)[0]
        self.assertEqual((held.finding_id, held.state, held.reading),
                         (ids[0], style_ledger.Built(issue), style_ledger.NotReadByPerson()))

    def test_held_built_refuses_a_finding_with_no_merged_build_ticket(self) -> None:
        _, issue, ids = self.decision_findings()
        for action, extra in (("built", ()), ("unbuilt", ("--by", "reader"))):
            with self.subTest(action=action):
                before = self.held_rows(self.ledger().database)
                result = self.cli("held", action, "--id", ids[0], *extra, success=False)
                self.assertEqual((result.returncode, result.stderr.strip()),
                                 (2, f"style_ledger: {ids[0]}: no merged build ticket"))
                self.assertEqual(self.held_rows(self.ledger().database), before)
                self.assertEqual(self.ledger().proposal_findings(issue)[0].state, style_ledger.Filed(issue))

    def test_held_built_refuses_a_rename_not_applied_at_its_build_ticket_checkpoint(self) -> None:
        rule, issue, ids = self.decision_findings()
        ledger = self.ledger()
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [self.sources[1]], [rule],
                          proposal=str(issue), finding_ids=ids[1:])
        ledger.ticket_assign("1", "main")
        self.write(self.sources[1], "pub enum Outcome { Old }\n")
        checkpoint = self.commit("Keep Old")
        ledger.set_tip(checkpoint, "main")
        ledger.ticket_checkpoint("1", checkpoint)
        _ = ledger.ticket_merge("1")
        with self.assertRaisesRegex(style_ledger.LedgerError, re.escape(f"{ids[1]}: no merged build ticket")):
            ledger.mark_built(ids[1])
        # A row that names a merged ticket at whose checkpoint the rename is not applied.
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET build_ticket='1' WHERE finding_id=?", (ids[1],))
        with self.assertRaisesRegex(style_ledger.LedgerError,
                                    re.escape(f"{ids[1]}: rename not applied in {self.sources[1]} at 1 checkpoint")):
            ledger.mark_built(ids[1])
        self.assertEqual(ledger.proposal_findings(issue)[1].state, style_ledger.Filed(issue))

    def test_held_built_at_a_merge_refuses_a_commit_off_the_synced_branch(self) -> None:
        _, issue, ids = self.decision_findings()
        self.write(self.sources[0], "pub enum Outcome { New }\n")
        tip = self.commit("Rename Old to New")
        self.ledger().set_tip(self.initial_tip, "main")
        for merge, error in ((tip, f"{tip} is not on the synced branch at {self.initial_tip[:7]}"), ("missing", "missing: no such commit")):
            with self.subTest(merge=merge):
                result = self.cli("held", "built", "--id", ids[0], "--commit", merge, success=False)
                self.assertEqual((result.returncode, result.stderr.strip()), (2, f"style_ledger: {error}"))
        self.assertEqual(self.ledger().proposal_findings(issue)[0].state, style_ledger.Filed(issue))

    def test_held_built_at_a_merge_refuses_a_merge_older_than_the_commit_the_finding_was_judged_at(self) -> None:
        rule, _, ids = self.decision_findings()
        self.write(self.sources[2], "pub fn judged() {}\n")
        judged = self.commit("Judge the findings")
        ledger = self.ledger()
        ledger.set_tip(judged, "main")
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [self.sources[0]], [rule])
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET checkpoint=? WHERE id='1'", (judged,))
            _ = connection.execute("UPDATE held_findings SET ticket='1' WHERE finding_id=?", (ids[0],))
        before = self.held_rows(ledger.database)
        result = self.cli("held", "built", "--id", ids[0], "--commit", self.initial_tip, "--by", "nate", success=False)
        self.assertEqual((result.returncode, result.stderr.strip()),
                         (2, f"style_ledger: {ids[0]}: {self.initial_tip} is older than {judged[:7]}, where the finding was judged"))
        self.assertEqual(self.held_rows(ledger.database), before)

    def test_held_built_at_a_merge_refuses_every_id_when_one_is_refused(self) -> None:
        rule, issue, ids = self.decision_findings()
        self.write(self.sources[0], "pub enum Outcome { New }\n")
        self.write(self.sources[1], "pub enum Outcome { Old }\n")
        tip = self.commit("Rename one of two")
        ledger = self.ledger()
        ledger.set_tip(tip, "main")
        third = ledger.hold(rule, self.sources[2], 1, "required change", "type", "u32", "u64", self.blob(rule), "outside")
        ledger.file_held(third.finding_id, issue)
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/beta", [self.sources[2]], [rule],
                          proposal=str(issue), finding_ids=(third.finding_id,))
        before = self.held_rows(ledger.database)
        for names, error in (((ids[0], ids[1]), f"{ids[1]}: rename not applied in {self.sources[1]} at {tip}"),
                             ((ids[0], "zzzz"), "no finding zzzz"),
                             ((ids[0], third.finding_id), f"{third.finding_id}: build ticket 1 still holds the finding")):
            with self.subTest(names=names):
                result = self.cli("held", "built", *(part for name in names for part in ("--id", name)), "--commit", tip,
                                  "--by", "nate", success=False)
                self.assertEqual((result.returncode, result.stderr.strip()), (2, f"style_ledger: {error}"))
                self.assertEqual(self.held_rows(ledger.database), before)

    def test_held_built_at_a_merge_marks_an_applied_rename_built_and_clears_a_reading(self) -> None:
        _, issue, ids = self.decision_findings()
        self.write(self.sources[0], "pub enum Outcome { New }\n")
        tip = self.commit("Rename Old to New")
        ledger = self.ledger()
        ledger.set_tip(tip, "main")
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET state='built' WHERE finding_id=?", (ids[0],))
        ledger.return_to_filed({ids[0]: style_ledger.ReadByPerson("nate")})
        result = self.cli("held", "built", "--id", ids[0][:8], "--commit", tip, "--by", "ana")
        self.assertEqual(result.stdout, f"built {ids[0]} at {tip[:7]}\n")
        held = {finding.finding_id: (finding.state, finding.reading) for finding in self.ledger().proposal_findings(issue)}
        self.assertEqual(held, {ids[0]: (style_ledger.Built(issue), style_ledger.NotReadByPerson()),
                                ids[1]: (style_ledger.Filed(issue), style_ledger.NotReadByPerson())})

    def test_held_built_at_a_merge_needs_a_person_for_a_type_finding_and_records_who_read_it(self) -> None:
        rule, issue, _ = self.decision_findings()
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        finding = ledger.hold(rule, self.sources[2], 1, "value", "type", "u32", "u64", self.blob(rule), "outside")
        ledger.file_held(finding.finding_id, issue)
        refusal = self.cli("held", "built", "--id", finding.finding_id, "--commit", "main", success=False)
        self.assertEqual(refusal.stderr.strip(), f"style_ledger: {finding.finding_id}: type has no applied check at main; "
                         + "pass --by after reading the code")
        for arguments, error in ((("--commit", "main", "--by", "  "), "held built --by requires a name"),
                                 (("--by", "nate"), "held built --by requires --commit"),
                                 (("--id", finding.finding_id), "held built takes more than one --id only with --commit"),
                                 (("--id", " ", "--commit", "main"), "held built --id requires a finding id")):
            with self.subTest(arguments=arguments):
                result = self.cli("held", "built", "--id", finding.finding_id, *arguments, success=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn(error, result.stderr)
        self.assertEqual(next(item for item in self.ledger().proposal_findings(issue) if item.finding_id == finding.finding_id).state, style_ledger.Filed(issue))
        result = self.cli("held", "built", "--id", finding.finding_id, "--commit", "main", "--by", " nate ")
        self.assertEqual(result.stdout, f"built {finding.finding_id} at {self.initial_tip[:7]}, read by nate\n")
        held = next(item for item in self.ledger().proposal_findings(issue) if item.finding_id == finding.finding_id)
        self.assertEqual((held.state, held.reading), (style_ledger.Built(issue), style_ledger.ReadByPerson("nate")))

        pending = tuple(ledger.hold(rule, self.sources[2], line, "value", "type", "u32", "u64",
                                    self.blob(rule), "outside") for line in (2, 3))
        for item in pending:
            ledger.file_held(item.finding_id, issue)
        pending_ids = tuple(item.finding_id for item in pending)
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/beta", [self.sources[2]],
                          [rule], proposal=str(issue), finding_ids=pending_ids)
        ledger.ticket_assign("1", "main")
        ledger.ticket_checkpoint("1", self.initial_tip)
        self.assertEqual(len(merged_not_built(ledger.ticket_merge("1"))), 2)
        before = self.held_rows(ledger.database)
        result = self.cli("held", "unbuilt", "--id", pending_ids[0], "--id", finding.finding_id,
                          "--by", "ana", success=False)
        self.assertEqual((result.returncode, result.stderr.strip()),
                         (2, f"style_ledger: {finding.finding_id}: cannot mark a built finding unbuilt"))
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.held_rows(ledger.database), before)
        checked_at = "2026-11-11T12:00:00+00:00"
        with mock.patch.object(style_ledger, "_now", return_value=checked_at):
            result = self.cli("held", "unbuilt", "--id", pending_ids[0][:8], "--id", pending_ids[1],
                              "--by", " ana ")
        self.assertEqual(result.stdout, "".join(f"unbuilt {identity}, read by ana\n" for identity in sorted(pending_ids)))
        for item in ledger.named_held(pending_ids):
            self.assertEqual((item.state, item.build_ticket, item.reading),
                             (style_ledger.Filed(issue), style_ledger.NoBuildTicket(), style_ledger.ReadByPerson("ana")))
        with closing(sqlite3.connect(ledger.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT DISTINCT updated_at FROM held_findings WHERE finding_id IN (?,?)", pending_ids,
            ).fetchall(), [(checked_at,)])
        self.assertEqual(ledger.ticket_get("1")["state"], "merged")
        ledger.ticket_add("2", ticket_owner_id("names"), "proposal", "names", "crates/beta", [self.sources[2]],
                          [rule], proposal=str(issue), finding_ids=pending_ids)
        self.assertEqual(tuple(item.build_ticket for item in ledger.named_held(pending_ids)),
                         (style_ledger.BuildTicket("2"), style_ledger.BuildTicket("2")))

    def test_held_built_at_a_merge_refuses_a_merge_without_the_build_ticket_checkpoint(self) -> None:
        ledger, finding_id, _, checkpoint = self.checkpointed_type_findings()
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET finding_ids='[]' WHERE id='1'")
        before = self.held_rows(ledger.database)
        result = self.cli("held", "built", "--id", finding_id, "--commit", self.initial_tip, "--by", "nate",
                          success=False)
        self.assertEqual((result.returncode, result.stderr.strip()),
                         (2, f"style_ledger: {finding_id}: {self.initial_tip} does not contain 1's checkpoint "
                          + checkpoint[:7]))
        self.assertEqual(self.held_rows(ledger.database), before)
        result = self.cli("held", "built", "--id", finding_id, "--commit", checkpoint, "--by", "nate")
        self.assertEqual(result.stdout, f"built {finding_id} at {checkpoint[:7]}, read by nate\n")

    def test_held_built_at_a_merge_refuses_a_merge_without_a_listing_ticket_checkpoint(self) -> None:
        ledger, finding_id, _, checkpoint = self.checkpointed_type_findings()
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET build_ticket='' WHERE finding_id=?", (finding_id,))
        before = self.held_rows(ledger.database)
        result = self.cli("held", "built", "--id", finding_id, "--commit", self.initial_tip, "--by", "nate",
                          success=False)
        self.assertEqual((result.returncode, result.stderr.strip()),
                         (2, f"style_ledger: {finding_id}: {self.initial_tip} does not contain 1's checkpoint "
                          + checkpoint[:7]))
        self.assertEqual(self.held_rows(ledger.database), before)

    def test_held_built_at_a_merge_rereads_the_linked_tickets_under_the_write_lock(self) -> None:
        ledger, finding_id, _, checkpoint = self.checkpointed_type_findings()
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET state='assigned',checkpoint='' WHERE id='1'")
            _ = connection.execute("UPDATE held_findings SET build_ticket='' WHERE finding_id=?", (finding_id,))
        # Another writer checkpoints and merges the linked ticket after the checkpoint check read it.
        self.assert_refused_after_a_write_during_the_check(
            ledger, finding_id, "UPDATE tickets SET state='merged',checkpoint=? WHERE id='1'", (checkpoint,),
            f"{finding_id}: {self.initial_tip} does not contain 1's checkpoint {checkpoint[:7]}",
        )

    def test_held_built_at_a_merge_rereads_the_judging_ticket_under_the_write_lock(self) -> None:
        ledger, finding_id, judged = self.judged_type_finding()
        # The judging ticket checkpoints at a later commit after the judged-commit check read its start.
        self.assert_refused_after_a_write_during_the_check(
            ledger, finding_id, "UPDATE tickets SET checkpoint=? WHERE id='1'", (judged,),
            f"{finding_id}: {self.initial_tip} is older than {judged[:7]}, where the finding was judged",
        )

    def test_held_built_at_a_merge_decides_from_the_rows_it_read(self) -> None:
        ledger, finding_id, judged = self.judged_type_finding()
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET checkpoint=? WHERE id='1'", (judged,))
        before = self.held_rows(ledger.database)
        read = style_ledger._decision  # pyright: ignore[reportPrivateUsage]
        flipped = False

        def snapshot(writer: style_reader.TicketWriter, action: str, *inputs: object) -> object:
            nonlocal flipped
            if action != "build-inputs" or flipped:
                return read(writer, action, *inputs)
            flipped = True
            # Another writer clears the checkpoint for this one read and puts it back before the write lock.
            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                _ = connection.execute("UPDATE tickets SET checkpoint='' WHERE id='1'")
            try:
                return read(writer, action, *inputs)
            finally:
                with closing(sqlite3.connect(ledger.database)) as connection, connection:
                    _ = connection.execute("UPDATE tickets SET checkpoint=? WHERE id='1'", (judged,))

        with (mock.patch.object(style_ledger, "_decision", snapshot),
              self.assertRaisesRegex(style_ledger.LedgerError, re.escape(
                  f"{finding_id}: {self.initial_tip} is older than {judged[:7]}, where the finding was judged"))):
            _ = ledger.mark_built_at_merge((finding_id,), self.initial_tip, style_ledger.ReadByPerson("nate"))
        self.assertTrue(flipped)
        self.assertEqual(self.held_rows(ledger.database), before)

    def test_held_built_at_a_merge_ignores_the_checkpoint_of_a_dropped_ticket(self) -> None:
        ledger, finding_id, _, _ = self.checkpointed_type_findings()
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET state='dropped' WHERE id='1'")
        result = self.cli("held", "built", "--id", finding_id, "--commit", self.initial_tip, "--by", "nate")
        self.assertEqual(result.stdout, f"built {finding_id} at {self.initial_tip[:7]}, read by nate\n")

    def test_held_built_at_a_merge_writes_no_id_when_one_lacks_a_checkpoint(self) -> None:
        ledger, finding_id, other_id, checkpoint = self.checkpointed_type_findings()
        before = self.held_rows(ledger.database)
        result = self.cli("held", "built", "--id", finding_id, "--id", other_id, "--commit", self.initial_tip,
                          "--by", "nate", success=False)
        self.assertEqual((result.returncode, result.stderr.strip()),
                         (2, f"style_ledger: {finding_id}: {self.initial_tip} does not contain 1's checkpoint "
                          + checkpoint[:7]))
        self.assertEqual(self.held_rows(ledger.database), before)

    def test_unwaive_moves_waived_findings_to_unfiled_with_no_move_and_the_held_list_shows_who(self) -> None:
        _, issue, ids = self.decision_findings()
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        ledger.move_issue_findings(issue, {ids[0]: self.root / "moved.md"})
        for finding_id in ids:
            ledger.waive_held(finding_id, style_ledger.WaiveByPerson("nate"))
        person = style_ledger.WaiveUndoneBy("nate")
        self.assertEqual(ledger.unwaive_held((ids[0][:8], ids[1], ids[1][:6]), person), tuple(sorted(ids)))
        unfiled = ledger.held_findings(style_ledger.HeldFindingsInState("unfiled"))
        self.assertEqual({(finding.finding_id, finding.state, finding.waive_undo) for finding in unfiled},
                         {(finding_id, style_ledger.Unfiled(), person) for finding_id in ids})
        self.assertEqual(ledger.proposal_findings(issue), ())
        # A resumed migrate does not take the finding again with an empty decision.
        self.assertEqual(ledger.moved_findings(issue), {})
        listed = cast(list[dict[str, object]], json.loads(self.cli("held", "list", "--json").stdout))
        self.assertEqual({(finding["finding_id"], finding["state"], finding["unwaived_by"]) for finding in listed},
                         {(finding_id, "unfiled", "nate") for finding_id in ids})
        lines = {line.split("\t")[0]: line.split("\t")[3:] for line in self.cli("held", "list").stdout.splitlines()}
        self.assertEqual(lines, {finding_id: ["unfiled", "unwaived by nate"] for finding_id in ids})
        # A new waive keeps the record of who undid the old one.
        ledger.waive_held(ids[0], style_ledger.WaiveByPerson("nate"))
        self.assertEqual(ledger.held_findings(style_ledger.HeldFindingsInState("waived"))[0].waive_undo, person)

    def test_unwaive_holds_the_cell_that_a_decline_waived_so_a_second_decline_waives_it_again(self) -> None:
        rule, _, ids = self.decision_findings()
        self.set_tip(self.initial_tip)
        for path in self.sources[:2]:
            self.record(rule, path, self.initial_tip, "held")
        ledger = self.ledger()
        self.assertIsInstance(ledger.decline_findings(ids[:1], "Keep the name", style_ledger.WaiveByPerson("user"))[ids[0]], style_ledger.CellWaived)
        self.assertEqual(next(row for row in ledger.rule_counts(style_ledger.WholeRepository()) if row.rule_id == rule).held, 1)
        _ = ledger.unwaive_held(ids[:1], style_ledger.WaiveUndoneBy("nate"))
        self.assertEqual(next(row for row in ledger.rule_counts(style_ledger.WholeRepository()) if row.rule_id == rule).held, 2)
        self.assertIn((rule, self.sources[0]), latest_held(ledger))
        self.assertIsInstance(ledger.decline_findings(ids[:1], "Keep the name", style_ledger.WaiveByPerson("user"))[ids[0]], style_ledger.CellWaived)
        # The new waive keeps the record of who undid the old one.
        waived, = ledger.held_findings(style_ledger.HeldFindingsInState("waived"))
        self.assertEqual((waived.finding_id, waived.waive_undo), (ids[0], style_ledger.WaiveUndoneBy("nate")))

    def test_unwaive_refuses_a_finding_judged_under_an_older_rule_text(self) -> None:
        rule, _, ids = self.decision_findings()
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        ledger.waive_held(ids[0], style_ledger.WaiveByPerson("nate"))
        definition = self.rule_dir / "decision.md"
        _ = definition.write_text(definition.read_text() + "New rule text.\n")
        self.assertNotEqual(self.blob(rule), ledger.held_findings(style_ledger.HeldFindingsInState("waived"))[0].rule_blob)
        before = self.held_rows(ledger.database)
        with self.assertRaisesRegex(style_ledger.LedgerError, re.escape(f"{ids[0]}: rule changed since judged")):
            _ = ledger.unwaive_held(ids[:1], style_ledger.WaiveUndoneBy("nate"))
        self.assertEqual(self.held_rows(ledger.database), before)

    def test_unwaive_refuses_every_id_when_one_is_refused(self) -> None:
        rule, issue, ids = self.decision_findings()
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        ledger.waive_held(ids[0], style_ledger.WaiveByPerson("nate"))
        built = ledger.hold(rule, self.sources[2], 1, "required change", "type", "u32", "u64", self.blob(rule), "outside")
        ledger.file_held(built.finding_id, issue)
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/beta", [self.sources[2]], [rule],
                          proposal=str(issue), finding_ids=(built.finding_id,))
        ledger.waive_held(built.finding_id, style_ledger.WaiveByPerson("nate"))
        ledger.ticket_add("1001", ticket_owner_id("read"), "read", "names", "crates/beta", [self.sources[3]], [rule])
        ledger.ticket_assign("1001", "main")
        judged = ledger.hold(rule, self.sources[3], 1, "required change", "type", "u32", "u64", self.blob(rule), "1001")
        ledger.waive_held(judged.finding_id, style_ledger.WaiveByPerson("nate"))
        twin = ids[1][:8] + "0" * 8
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("INSERT INTO held_findings SELECT ?,rule,path,line,text,kind,before,after,rule_blob,ticket,"
                                   + "state,proposal,created_at,updated_at,build_ticket,moved_from,withdrawn_by,person_read_by,"
                                   + "duplicate_of,unwaived_by,followed_from,followed_from_line,followed_at,declaration_gone_at,waive_provenance,waived_by,built_at,anchor_commit,followed_from_commit FROM held_findings "
                                   + "WHERE finding_id=?", (twin, ids[1]))
        before = self.held_rows(ledger.database)
        for name, error in (
            (ids[1], f"{ids[1]}: cannot unwaive a filed finding"),
            ("zzzz", "no finding zzzz"),
            (ids[1][:8], f"{ids[1][:8]} matches 2 findings"),
            (built.finding_id, f"{built.finding_id}: build ticket 1 still holds the finding"),
            (judged.finding_id, f"{judged.finding_id}: assigned ticket 1001 still holds the finding"),
        ):
            with self.subTest(name=name), self.assertRaisesRegex(style_ledger.LedgerError, re.escape(error)):
                _ = ledger.unwaive_held((ids[0], name), style_ledger.WaiveUndoneBy("nate"))
            self.assertEqual(self.held_rows(ledger.database), before)

    def test_an_unwaived_finding_with_a_dropped_build_ticket_files_into_a_proposal_again(self) -> None:
        rule, issue, ids = self.decision_findings()
        self.set_tip(self.initial_tip)
        ledger = self.ledger()
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [self.sources[0]], [rule],
                          proposal=str(issue), finding_ids=ids[:1])
        ledger.waive_held(ids[0], style_ledger.WaiveByPerson("nate"))
        ledger.ticket_drop("1")
        with self.assertRaisesRegex(style_ledger.LedgerError, re.escape(f"{ids[0]}: cannot file finding in state waived")):
            ledger.file_held(ids[0], issue)
        self.assertEqual(ledger.unwaive_held(ids[:1], style_ledger.WaiveUndoneBy("nate")), ids[:1])
        unfiled, = ledger.held_findings(style_ledger.HeldFindingsInState("unfiled"))
        self.assertEqual((unfiled.finding_id, unfiled.build_ticket), (ids[0], style_ledger.NoBuildTicket()))
        ledger.file_held(ids[0], issue)
        ledger.ticket_add("2", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [self.sources[0]], [rule],
                          proposal=str(issue), finding_ids=ids[:1])
        filed = next(finding for finding in ledger.proposal_findings(issue) if finding.finding_id == ids[0])
        self.assertEqual((filed.state, filed.build_ticket, filed.waive_undo),
                         (style_ledger.Filed(issue), style_ledger.BuildTicket("2"), style_ledger.WaiveUndoneBy("nate")))

    def test_decision_drop_releases_findings_for_another_ticket(self) -> None:
        rule, issue, ids = self.decision_findings()
        ledger = self.ledger()
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [self.sources[0]], [rule],
                          proposal=str(issue), finding_ids=ids[:1])
        ledger.ticket_assign("1", "main")
        ledger.ticket_drop("1")
        finding = ledger.proposal_findings(issue)[0]
        self.assertEqual(finding.state, style_ledger.Filed(issue))
        self.assertIsInstance(finding.build_ticket, style_ledger.NoBuildTicket)
        ledger.ticket_add("2", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [self.sources[0]], [rule],
                          proposal=str(issue), finding_ids=ids[:1])
        self.assertEqual(ledger.proposal_findings(issue)[0].build_ticket, style_ledger.BuildTicket("2"))
        self.assertEqual(ledger.ticket_origin("1"), style_ledger.ApprovedProposal(issue, style_unit_id("names"), ids[:1]))

    def test_decision_ticket_claim_is_atomic_and_refuses_other_issues_and_live_claims(self) -> None:
        rule, issue, ids = self.decision_findings()
        ledger = self.ledger()
        for proposal in (str(self.root / "wrong.md"), str(issue)):
            if proposal == str(issue):
                ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [self.sources[0]], [rule],
                                  proposal=str(issue), finding_ids=ids[:1])
                ledger.ticket_assign("1", "main")
            with self.subTest(proposal=proposal), self.assertRaises(style_ledger.LedgerError):
                ledger.ticket_add("5001", ticket_owner_id("other"), "proposal", "names", "crates/alpha", list(self.sources[:2]), [rule],
                                  proposal=proposal, finding_ids=ids)
            self.assertEqual(ledger.queued_tickets(ticket_owner_id("other")), ())
            self.assertIsInstance(ledger.proposal_findings(issue)[1].build_ticket, style_ledger.NoBuildTicket)

    def test_decision_move_issue_findings_is_one_transaction_and_idempotent(self) -> None:
        rule, issue, ids = self.decision_findings()
        ledger = self.ledger()
        target = self.root / "combined.md"
        moves = {identity: target for identity in ids}
        with self.assertRaisesRegex(style_ledger.LedgerError, "not filed"):
            ledger.move_issue_findings(self.root / "wrong.md", moves)
        for number, state in enumerate(("queued", "assigned"), 1):
            ticket = str(number)
            ledger.ticket_add(ticket, ticket_owner_id("names"), "proposal", "names", "crates/alpha", [self.sources[1]], [rule],
                              proposal=str(issue), finding_ids=ids[1:])
            if state == "assigned":
                ledger.ticket_assign(ticket, "main")
            with self.subTest(state=state), self.assertRaisesRegex(style_ledger.LedgerError, "live build ticket"):
                ledger.move_issue_findings(issue, moves)
            # The first finding has no ticket, but the refused second one stops the whole move.
            self.assertEqual(tuple(finding.finding_id for finding in ledger.proposal_findings(issue)), ids)
            ledger.ticket_drop(ticket)
        ledger.move_issue_findings(issue, moves)
        ledger.move_issue_findings(issue, moves)
        self.assertEqual(tuple(finding.finding_id for finding in ledger.proposal_findings(target)), ids)
        self.assertEqual(ledger.proposal_findings(issue), ())
        ledger.waive_held(ids[1], style_ledger.WaiveByPerson("nate"))
        with self.assertRaisesRegex(style_ledger.LedgerError, "not filed"):
            ledger.move_issue_findings(target, {ids[1]: issue})

    def test_drop_candidates_removes_every_candidate_with_the_exact_idea(self) -> None:
        rule = self.rule("read")
        self.add_ticket("1", [rule], unit="names")
        ledger = self.ledger()
        for path, idea in ((self.sources[0], "Consider a new rule"), (self.sources[1], "Consider a new rule"),
                           (self.sources[2], "Consider a new rule.")):
            ledger.record_candidate("1", path, 1, idea)
        self.assertEqual(ledger.drop_candidates("Consider a new rule"), 2)
        self.assertEqual(tuple(candidate.idea for candidate in candidates(ledger)), ("Consider a new rule.",))
        with self.assertRaisesRegex(style_ledger.LedgerError, "no rule candidate"):
            _ = ledger.drop_candidates("Consider a new rule")

    def test_decision_candidate_cli_stores_idea_without_a_held_finding(self) -> None:
        rule = self.rule("read")
        self.add_ticket("1", [rule], unit="names")
        result = self.cli("candidate", "--ticket", "1", "--site", self.sources[0] + ":3", "--idea", "Consider a new rule")
        self.assertEqual(result.stdout, "")
        ledger = self.ledger()
        candidate, = candidates(ledger)
        self.assertEqual((candidate.ticket, candidate.unit, candidate.path, candidate.line, candidate.idea),
                         ("1", style_unit_id("names"), self.sources[0], 3, "Consider a new rule"))
        self.assertTrue(candidate.created_at)
        self.assertEqual(ledger.held_findings(style_ledger.AllHeldFindings()), ())
        refused = self.cli("candidate", "--ticket", "35001", "--site", self.sources[0] + ":3", "--idea", "Another idea", success=False)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("unknown ticket", refused.stderr)
        self.assertEqual(candidates(ledger), (candidate,))

    def test_withdrawal_migration_thirteen_keeps_version_twelve_findings_filed(self) -> None:
        rule = self.rule("read")
        database = self.root / "version-twelve.sqlite"
        issue = self.root / "decision.md"
        with closing(sqlite3.connect(database)) as connection:
            for number, migration in sorted(MIGRATIONS.items()):
                if number <= 12:
                    _ = connection.executescript(migration)
            _ = connection.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (12)")
            _ = connection.execute("INSERT INTO held_findings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   ("legacy", rule, self.sources[0], 2, "change", "rename", "old", "new", self.blob(rule),
                                    "1001", "filed", str(issue), "created", "updated", "", ""))
            connection.commit()
        with style_ledger.Ledger(self.repo, database) as ledger:
            finding, = ledger.proposal_findings(issue)
            self.assertEqual(finding.state, style_ledger.Filed(issue))
            self.assertEqual(ledger.held_findings(style_ledger.HeldFindingsInState("withdrawn")), ())
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT version FROM schema_version").fetchone(), (max(MIGRATIONS),))
            self.assertEqual(connection.execute("SELECT withdrawn_by FROM held_findings").fetchone(), (0,))

    def test_person_read_migration_fourteen_keeps_version_thirteen_findings_not_read_by_a_person(self) -> None:
        rule = self.rule("read")
        database = self.root / "version-thirteen.sqlite"
        issue = self.root / "decision.md"
        with closing(sqlite3.connect(database)) as connection:
            for number, migration in sorted(MIGRATIONS.items()):
                if number <= 13:
                    _ = connection.executescript(migration)
            _ = connection.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (13)")
            _ = connection.execute("INSERT INTO held_findings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   ("legacy", rule, self.sources[0], 2, "change", "rename", "old", "new", self.blob(rule),
                                    "1001", "built", str(issue), "created", "updated", "", "", 0))
            connection.commit()
        with style_ledger.Ledger(self.repo, database) as ledger:
            finding, = ledger.proposal_findings(issue)
            self.assertEqual((finding.state, finding.reading), (style_ledger.Built(issue), style_ledger.NotReadByPerson()))
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT version FROM schema_version").fetchone(), (max(MIGRATIONS),))
            self.assertEqual(connection.execute("SELECT person_read_by FROM held_findings").fetchone(), ("",))

    def test_an_unfiled_finding_withdrawn_by_a_newer_judgment_reads_and_lists_as_judged_again(self) -> None:
        finding_id = self.hold_finding(self.rule("read"), 2)
        ledger = self.ledger()
        with closing(sqlite3.connect(ledger.database)) as connection:
            _ = connection.execute("UPDATE held_findings SET state='withdrawn',withdrawn_by=7 WHERE finding_id=?",
                                   (finding_id,))
            connection.commit()
        lines = {line.split("\t")[0]: line.split("\t")[3:] for line in self.cli("held", "list").stdout.splitlines()}
        self.assertEqual(lines[finding_id], ["withdrawn", "judged again in judgment 7"])
        finding, = ledger.held_findings(style_ledger.HeldFindingsInState("withdrawn"))
        self.assertEqual(finding.state, style_ledger.Withdrawn(style_ledger.NoDecision(), style_ledger.JudgedAgain(7)))
        listed = cast(list[dict[str, object]], json.loads(self.cli("held", "list", "--json").stdout))
        self.assertEqual(listed[0]["withdrawn_by"], 7)

    def test_duplicate_migration_fifteen_keeps_version_fourteen_withdrawals_by_their_exception(self) -> None:
        rule = self.rule("read")
        database = self.root / "version-fourteen.sqlite"
        issue = self.root / "decision.md"
        with closing(sqlite3.connect(database)) as connection:
            for number, migration in sorted(MIGRATIONS.items()):
                if number <= 14:
                    _ = connection.executescript(migration)
            _ = connection.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (14)")
            _ = connection.execute("INSERT INTO held_findings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   ("legacy", rule, self.sources[0], 2, "change", "rename", "old", "new", self.blob(rule),
                                    "1001", "withdrawn", str(issue), "created", "updated", "", "", 7, ""))
            connection.commit()
        with style_ledger.Ledger(self.repo, database) as ledger:
            finding, = ledger.proposal_findings(issue)
            self.assertEqual(finding.state, style_ledger.Withdrawn(issue, style_ledger.ExceptionVerdict(7)))
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT version FROM schema_version").fetchone(), (max(MIGRATIONS),))
            self.assertEqual(connection.execute("SELECT withdrawn_by,duplicate_of FROM held_findings").fetchone(), (7, ""))

    def test_unwaive_migration_sixteen_keeps_version_fifteen_waived_findings_not_unwaived(self) -> None:
        rule = self.rule("read")
        database = self.root / "version-fifteen.sqlite"
        issue = self.root / "decision.md"
        with closing(sqlite3.connect(database)) as connection:
            for number, migration in sorted(MIGRATIONS.items()):
                if number <= 15:
                    _ = connection.executescript(migration)
            _ = connection.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (15)")
            _ = connection.execute("INSERT INTO held_findings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   ("legacy", rule, self.sources[0], 2, "change", "rename", "old", "new", self.blob(rule),
                                    "1001", "waived", str(issue), "created", "updated", "", "", 0, "", ""))
            connection.commit()
        with style_ledger.Ledger(self.repo, database) as ledger:
            finding, = ledger.proposal_findings(issue)
            self.assertEqual((finding.state, finding.waive_undo), (style_ledger.Waived(), style_ledger.NoWaiveUndo()))
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT version FROM schema_version").fetchone(), (max(MIGRATIONS),))
            self.assertEqual(connection.execute("SELECT unwaived_by FROM held_findings").fetchone(), ("",))

    def test_follow_migration_seventeen_keeps_version_sixteen_findings_not_followed(self) -> None:
        rule = self.rule("read")
        database = self.root / "version-sixteen.sqlite"
        issue = self.root / "decision.md"
        with closing(sqlite3.connect(database)) as connection:
            for number, migration in sorted(MIGRATIONS.items()):
                if number <= 16:
                    _ = connection.executescript(migration)
            _ = connection.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (16)")
            _ = connection.execute("INSERT INTO held_findings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   ("legacy", rule, self.sources[0], 2, "change", "rename", "old", "new", self.blob(rule),
                                    "1001", "withdrawn", str(issue), "created", "updated", "", "", 7, "", "", ""))
            connection.commit()
        with style_ledger.Ledger(self.repo, database) as ledger:
            finding, = ledger.proposal_findings(issue)
            self.assertEqual((finding.state, finding.follow),
                             (style_ledger.Withdrawn(issue, style_ledger.ExceptionVerdict(7)), style_ledger.NotFollowed()))
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT version FROM schema_version").fetchone(), (max(MIGRATIONS),))
            self.assertEqual(connection.execute("SELECT followed_from,followed_from_line,followed_at,declaration_gone_at "
                                                + "FROM held_findings").fetchone(), ("", 0, "", ""))

    def test_hold_of_a_followed_finding_site_returns_the_followed_finding(self) -> None:
        rule, issue, ids = self.decision_findings()
        ledger = self.ledger()
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET path=?,line=7,followed_from=?,followed_from_line=1,followed_at=? "
                                   + "WHERE finding_id=?", (self.sources[2], self.sources[0], self.initial_tip, ids[0]))
        count = len(ledger.held_findings(style_ledger.AllHeldFindings()))
        held = ledger.hold(rule, self.sources[2], 8, "required change", "rename", "Outcome::Old", "Outcome::New",
                           self.blob(rule), "1002")
        self.assertEqual((held.finding_id, held.state, held.line), (ids[0], style_ledger.Filed(issue), 7))
        self.assertEqual(len(ledger.held_findings(style_ledger.AllHeldFindings())), count)

    def test_held_findings_keep_two_sites_per_cell_and_preserve_idempotent_state(self) -> None:
        rule_id = self.rule("read")
        self.set_tip(self.initial_tip)
        first = self.hold_finding(rule_id, 1)
        second = self.hold_finding(rule_id, 2)
        self.assertNotEqual(first, second)
        self.assertRegex(first, r"^[0-9a-f]{16}$")
        self.assertEqual(self.hold_finding(rule_id, 1), first)
        ledger = self.ledger()
        self.assertEqual({finding.finding_id for finding in ledger.held_findings(style_ledger.AllHeldFindings())}, {first, second})
        self.assertTrue(all(isinstance(finding.state, style_ledger.Unfiled) for finding in ledger.held_findings(style_ledger.AllHeldFindings())))
        original = next(finding for finding in ledger.held_findings(style_ledger.AllHeldFindings()) if finding.finding_id == first)
        duplicate = ledger.hold(rule_id, self.sources[0], 1, "pub fn old_name_1() {}", "type",
                                "different before", "different after", self.blob(rule_id), "another-ticket")
        # A different change at the same site is its own row, and the first row keeps its change.
        self.assertNotEqual(duplicate.finding_id, first)
        self.assertEqual((duplicate.kind, duplicate.before, duplicate.after),
                         ("type", "different before", "different after"))
        self.assertEqual(ledger.named_held((first,))[0], original)
        proposal = self.root / "issues/rename.md"
        for finding in (first, second, duplicate.finding_id):
            for _ in range(2):
                _ = self.cli("held", "file", "--id", finding, "--proposal", str(proposal))
        self.assertEqual(self.summary_report()["proposals"], 1)
        self.assertEqual(self.hold_finding(rule_id, 1), first)
        filed = ledger.held_findings(style_ledger.AllHeldFindings())
        self.assertTrue(all(isinstance(finding.state, style_ledger.Filed) for finding in filed))
        for finding in filed:
            if isinstance(finding.state, style_ledger.Filed):
                self.assertEqual(finding.state.proposal, proposal)
        refused = self.cli("held", "file", "--id", first, "--proposal", str(self.root / "other.md"), success=False)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("filed", refused.stderr)
        for _ in range(2):
            _ = self.cli("held", "waive", "--id", first, "--person", "nate")
        refused = self.cli("held", "file", "--id", first, "--proposal", str(proposal), success=False)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("waived", refused.stderr)
        self.assertEqual(self.hold_finding(rule_id, 1), first)
        self.assertEqual(sum(isinstance(finding.state, style_ledger.Waived) for finding in ledger.held_findings(style_ledger.AllHeldFindings())), 1)
        filtered = cast(list[dict[str, object]], json.loads(self.cli("held", "list", "--state", "waived", "--json").stdout))
        self.assertEqual([finding["finding_id"] for finding in filtered], [first])

    def test_held_can_waive_unfiled_and_rejects_unknown_unclassified_or_wrong_pin(self) -> None:
        rule_id = self.rule("read")
        legacy = self.rule("legacy", "mechanism: llm\n")
        self.set_tip(self.initial_tip)
        self.add_ticket("1001", [rule_id])
        blob = self.blob(rule_id)
        finding = self.hold_finding(rule_id, 1, ticket="1001")
        for _ in range(2):
            _ = self.cli("held", "waive", "--id", finding, "--person", "nate")
        self.assertIsInstance(self.ledger().held_findings(style_ledger.AllHeldFindings())[0].state, style_ledger.Waived)
        for invalid, supplied in ((legacy, self.blob(legacy)), ("global:rust/missing.md", blob), (rule_id, "wrong-blob")):
            with self.subTest(rule=invalid, blob=supplied):
                refused = self.cli(
                    "held", "add", "--rule", invalid, "--path", self.sources[0], "--line", "3",
                    "--text", "old", "--kind", "rename", "--before", "old", "--after", "new",
                    "--rule-blob", supplied, "--ticket", "1001", success=False,
                )
                self.assertEqual(refused.returncode, 2)
                self.assertIn(invalid, refused.stderr)
        self.assertEqual(len(self.ledger().held_findings(style_ledger.AllHeldFindings())), 1)

    def test_pinned_rule_bytes_survive_edits_reopen_and_pseudo_rules_share_the_parent(self) -> None:
        partial = self.rule(
            "partial", "tier: B\nfamily: names\ncandidates:\n  kind: regex\n  pattern: value\n"
            + "  surface: partial\n  uncovered: other names\n",
        )
        path = self.rule_dir / "partial.md"
        original = path.read_bytes() + b"Exact bytes: \xc3\xa9\r\n"
        _ = path.write_bytes(original)
        blob = self.blob(partial)
        with style_ledger.open_ledger(self.repo) as ledger:
            ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha",
                              list(self.sources[:2]), [partial, partial + "#uncovered"])
        _ = path.write_text(path.read_text() + "Changed after ticket creation\n")

        with style_ledger.open_ledger(self.repo) as ledger:
            # A repeated add must preserve the old ticket, including its pinned bytes.
            ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha",
                              list(self.sources[:2]), [partial, partial + "#uncovered"])
            texts = ledger.pinned_rule_texts("1")

        self.assertEqual(texts, (
            style_ledger.PinnedRuleText(partial, blob, original),
            style_ledger.PinnedRuleText(partial + "#uncovered", blob, original),
        ))
        with closing(sqlite3.connect(self.root / "state/sample/ledger.sqlite")) as connection:
            stored = cast(list[tuple[str, bytes]], connection.execute("SELECT blob,text FROM rule_texts").fetchall())
        self.assertEqual(stored, [(blob, original)])

    def test_local_argument_attributes_only_block_conditional_identity(self) -> None:
        for attribute in ("#[derive(Clone)]", "#[derive(Clone)]\n", "#[cfg(test)]", "#[cfg_attr(test, derive(Clone))]"):
            with self.subTest(attribute=attribute):
                with style_ledger.Ledger(self.repo, self.root / f"argument-attribute-{len(attribute)}.db") as ledger:
                    source = (f"{attribute} struct Arg;\nstruct Holder<T>(T);\n"
                              + "impl crate::a::Holder<Arg> {\n"
                              + "    fn original(&self) -> u32 {\n        7\n    }\n}\n")
                    line = source.splitlines().index("    fn original(&self) -> u32 {") + 1
                    _ = self.commit_tip(ledger, {PARENT_FILE: source})
                    _, (finding_id,) = self.judge_parent(ledger, ((line, "fn original(&self) -> u32 {"),), kind="restructure")
                    _ = self.commit_tip(ledger, {PARENT_FILE: source.replace("fn original", "fn renamed")})
                    before = self.held_rows(ledger.database)
                    outcome, = self.follow_approved(ledger, [finding_id])
                    if "cfg" in attribute:
                        self.assertIsInstance(outcome, style_ledger.OutsideRenameUnresolved)
                        self.assertIn(style_ledger.OutsideFailure.WRONG_OWNER, repr(outcome))
                        self.assertEqual(self.held_rows(ledger.database), before)
                    else:
                        self.assertIsInstance(outcome, style_ledger.DeclarationMoved)
                        row = next(row for row in ledger.held_findings(style_ledger.AllHeldFindings()) if row.finding_id == finding_id)
                        self.assertEqual((row.path, row.line, row.state),
                                         (PARENT_FILE, line, style_ledger.Filed(self.root / "decision.md")))

    def test_a_typed_closures_retained_parameter_follows_its_renamed_function_under_lock(self) -> None:
        ledger = self.ledger()
        source = ("fn original() {\n    common_one();\n    common_two();\n"
                  + "    let handler: fn(u32) =\n        move |answers| {\n"
                  + "            consume(answers);\n        };\n    common_three();\n    common_four();\n}\n")
        _ = self.commit_tip(ledger, {PARENT_FILE: source})
        _, (finding_id,) = self.judge_parent(ledger, ((5, "move |answers| {"),), kind="restructure")
        original, = ledger.held_findings(style_ledger.AllHeldFindings())
        tip = self.commit_tip(ledger, {PARENT_FILE: source.replace("fn original", "fn renamed")})
        outcome, = self.follow_approved(ledger, [finding_id])
        self.assertIsInstance(outcome, style_ledger.DeclarationMoved)
        row, = ledger.held_findings(style_ledger.AllHeldFindings())
        self.assertEqual((row.finding_id, row.path, row.line, row.state, row.text, row.before, row.after),
                         (original.finding_id, PARENT_FILE, 5, original.state, original.text, original.before, original.after))
        self.assertEqual(row.follow, style_ledger.FollowedDeclaration(PARENT_FILE, 5, tip))
        before = self.held_rows(ledger.database)
        _ = self.follow_approved(ledger, [finding_id])
        self.assertEqual(self.held_rows(ledger.database), before)

    def test_retained_children_follow_a_renamed_function_with_changed_closure_call_arguments(self) -> None:
        source = """    fn uncached_completed_rows_arrive_before_hierarchy_discovery_is_released() {
        struct GatedHierarchy {
            entered: Sender<()>,
            release: Mutex<Receiver<()>>,
        }
        impl HierarchyRunner for GatedHierarchy {
            fn run(&self, _: &str, _: Duration) -> Result<HierarchyEdges, HierarchyError> {
                self.entered.send(()).expect("signal discovery");
                self.release
                    .lock()
                    .expect("release lock")
                    .recv()
                    .expect("release discovery");
                Err(HierarchyError::TimedOut)
            }
        }
        let (entered, waiting) = mpsc::channel();
        let (release, released) = mpsc::channel();
        let expected = vec![session_row("worker", 2)];
        let rows = expected.clone();
        let updates = spawn_with_test_source(
            HierarchyCommand::new(HierarchySource::Command("fixture".to_string())),
            Arc::new(GatedHierarchy {
                entered,
                release: Mutex::new(released),
            }),
            move |answers| {
                answers
                    .publish(ScanStage::Completed, rows.clone())
                    .expect("publish completion");
            },
        );
        waiting
            .recv_timeout(Duration::from_millis(200))
            .expect("discovery starts");
        let early = updates.try_recv();
        release
            .send(())
            .expect("release discovery before assertions");
        assert_eq!(
            early.expect("uncached completed rows precede discovery"),
            CensusUpdate::Local {
                rows:      expected.clone(),
                hierarchy: HierarchyEdges::default().into(),
                stage:     ScanStage::Classified,
            }
        );
        assert_eq!(
            updates
                .recv_timeout(Duration::from_millis(200))
                .expect("failed discovery answers"),
            noted(expected, HierarchyNotice::Failed(HierarchyError::TimedOut))
        );
    }
"""
        target = """    fn uncached_first_publication_respects_its_budget_and_holds_claude_rows() {
        struct GatedHierarchy {
            entered: Sender<()>,
            release: Mutex<Receiver<()>>,
        }
        impl HierarchyRunner for GatedHierarchy {
            fn run(&self, _: &str, _: Duration) -> Result<HierarchyEdges, HierarchyError> {
                self.entered.send(()).expect("signal discovery");
                self.release
                    .lock()
                    .expect("release lock")
                    .recv()
                    .expect("release discovery");
                Err(HierarchyError::TimedOut)
            }
        }
        let (entered, waiting) = mpsc::channel();
        let (release, released) = mpsc::channel();
        let expected = vec![session_row("worker", 2)];
        let rows = expected.clone();
        let budget = HIERARCHY_FIRST_PUBLISH_BUDGET / 100;
        let deadline = budget + HIERARCHY_FIRST_PUBLISH_BUDGET / 5;
        let (finish, details) = mpsc::channel();
        let started = Instant::now();
        let updates = spawn_with_test_source_and_budget(
            HierarchyCommand::new(HierarchySource::Command("fixture".to_string())),
            Arc::new(GatedHierarchy {
                entered,
                release: Mutex::new(released),
            }),
            budget,
            move |answers| {
                answers
                    .publish(ScanStage::Completed, rows.clone())
                    .expect("publish completion");
                details
                    .recv()
                    .expect("keep the scan open for the late answer");
            },
        );
        waiting
            .recv_timeout(Duration::from_millis(200))
            .expect("discovery starts");
        let early = updates.recv_timeout(deadline);
        let elapsed = started.elapsed();
        eprintln!("bounded first publication: {} ms", elapsed.as_millis());
        release
            .send(())
            .expect("release discovery before assertions");
        assert!(elapsed < deadline, "first publication took {elapsed:?}");
        assert_eq!(
            early.expect("safe rows publish inside the startup budget"),
            CensusUpdate::Local {
                rows:      Vec::new(),
                hierarchy: HierarchySnapshot::default(),
                stage:     ScanStage::Completed,
            }
        );
        let late = updates.recv_timeout(deadline);
        finish.send(()).expect("release details before assertions");
        assert_eq!(
            late.expect("failed discovery answers during detail reads"),
            noted(expected, HierarchyNotice::Failed(HierarchyError::TimedOut))
        );
    }
"""
        ledger = self.ledger()
        _ = self.commit_tip(ledger, {PARENT_FILE: source})
        _, findings = self.judge_parent(ledger, ((19, "let rows = expected.clone();"), (27, "move |answers| {")), kind="restructure")
        before = {row.finding_id: row for row in ledger.held_findings(style_ledger.AllHeldFindings())}
        _ = self.commit_tip(ledger, {PARENT_FILE: target})
        outcomes = self.follow_approved(ledger, list(findings))
        self.assertEqual(len(outcomes), 2)
        for outcome, line in zip(outcomes, (19, 32), strict=True):
            self.assertIsInstance(outcome, style_ledger.DeclarationMoved)
            moved = cast(style_ledger.DeclarationMoved, outcome)
            self.assertEqual((moved.path, moved.line), (PARENT_FILE, line))
            row = next(row for row in ledger.held_findings(style_ledger.AllHeldFindings()) if row.finding_id == moved.finding.finding_id)
            original = before[row.finding_id]
            self.assertEqual((row.state, row.before, row.after, row.text, row.ticket),
                             (original.state, original.before, original.after, original.text, original.ticket))
            self.assertIsInstance(row.follow, style_ledger.FollowedDeclaration)
        again = self.follow_approved(ledger, list(findings))
        self.assertTrue(all(isinstance(outcome, style_ledger.DeclarationInPlace) for outcome in again))

    def test_an_impl_member_inherits_only_a_proven_outside_trait_rename(self) -> None:
        for fails in (False, True):
            with self.subTest(body_fails=fails):
                with style_ledger.Ledger(self.repo, self.root / f"outside-trait-{fails}.db") as ledger:
                    source = ("pub struct Type;\ntrait OldTrait {\n    fn child(&self);\n    const ONE: u32 = 1;\n"
                              + "    const TWO: u32 = 2;\n}\nimpl OldTrait for Type {\n    fn child(&self) { 7 }\n}\n")
                    _ = self.commit_tip(ledger, {PARENT_FILE: source})
                    _, (finding_id,) = self.judge_parent(ledger, ((8, "7"),), kind="restructure")
                    target = source.replace("OldTrait", "NewTrait")
                    if fails:
                        target = target.replace("const ONE: u32 = 1", "const THREE: u32 = 3").replace("const TWO: u32 = 2", "const FOUR: u32 = 4")
                    _ = self.commit_tip(ledger, {PARENT_FILE: target})
                    before = self.held_rows(ledger.database)
                    outcome, = self.follow_approved(ledger, [finding_id])
                    if fails:
                        self.assertIsInstance(outcome, style_ledger.OutsideRenameUnresolved)
                        self.assertEqual(self.held_rows(ledger.database), before)
                        self.assertIn(style_ledger.OutsideFailure.BODY_FAILED, repr(outcome))
                    else:
                        self.assertIsInstance(outcome, style_ledger.DeclarationMoved)
                        row, = ledger.held_findings(style_ledger.AllHeldFindings())
                        self.assertEqual((row.line, row.state), (8, style_ledger.Filed(self.root / "decision.md")))
                        self.assertIsInstance(row.follow, style_ledger.FollowedDeclaration)

    def test_different_qualified_impl_types_do_not_share_an_outside_method_rename(self) -> None:
        ledger = self.ledger()
        source = ("mod one { pub struct Type; }\nmod two { pub struct Type; }\nimpl one::Type {\n"
                  + "    fn original(&self) -> u32 {\n        1\n    }\n}\n")
        _ = self.commit_tip(ledger, {PARENT_FILE: source})
        _, (finding_id,) = self.judge_parent(ledger, ((4, "fn original(&self) -> u32 {"),), kind="restructure")
        _ = self.commit_tip(ledger, {PARENT_FILE: source.replace("impl one::Type", "impl two::Type").replace("fn original", "fn renamed")})
        before = self.held_rows(ledger.database)
        outcome, = self.follow_approved(ledger, [finding_id])
        self.assertIsInstance(outcome, style_ledger.OutsideRenameUnresolved)
        self.assertEqual(self.held_rows(ledger.database), before)
        self.assertIn(style_ledger.OutsideFailure.WRONG_OWNER, repr(outcome))

    def test_removed_parameters_and_fields_do_not_inherit_an_outside_owner_rename(self) -> None:
        cases = (
            ("fn original(\n    input: u32,\n) -> u32 {\n    let retained = 1;\n    input + retained\n}\n",
             "fn renamed(\n    replacement: u32,\n) -> u32 {\n    let retained = 1;\n    replacement + retained\n}\n"),
            ("struct Original {\n    selected: u32,\n    common_one: u32,\n    common_two: u32,\n}\n",
             "struct Renamed {\n    replacement: u64,\n    common_one: u32,\n    common_two: u32,\n}\n"),
        )
        for index, (source, target) in enumerate(cases):
            with self.subTest(source=source):
                with style_ledger.Ledger(self.repo, self.root / f"outside-removed-child-{index}.db") as ledger:
                    _ = self.commit_tip(ledger, {PARENT_FILE: source})
                    _, (finding_id,) = self.judge_parent(ledger, ((2, source.splitlines()[1]),), kind="restructure")
                    _ = self.commit_tip(ledger, {PARENT_FILE: target})
                    before = self.held_rows(ledger.database)
                    outcome, = self.follow_approved(ledger, [finding_id])
                    self.assertIsInstance(outcome, style_ledger.OutsideRenameUnresolved)
                    self.assertEqual(self.held_rows(ledger.database), before)
                    self.assertIn(style_ledger.OutsideFailure.CHILD_UNPROVED, repr(outcome))

    def test_a_closure_parameter_does_not_follow_into_a_different_closure_under_lock(self) -> None:
        ledger = self.ledger()
        source = ("fn original() {\n    common_one();\n    common_two();\n    consume(move |answers| {\n"
                  + "        first(answers);\n    });\n    consume(move |other| {\n        second(other);\n"
                  + "    });\n    common_three();\n    common_four();\n}\n")
        _ = self.commit_tip(ledger, {PARENT_FILE: source})
        _, (finding_id,) = self.judge_parent(ledger, ((4, "consume(move |answers| {"),), kind="restructure")
        target = (source.replace("fn original", "fn renamed").replace("|answers|", "|removed|")
                  .replace("first(answers)", "first(removed)").replace("|other|", "|answers|")
                  .replace("second(other)", "second(answers)"))
        _ = self.commit_tip(ledger, {PARENT_FILE: target})
        before = self.held_rows(ledger.database)
        outcome, = self.follow_approved(ledger, [finding_id])
        self.assertIsInstance(outcome, style_ledger.OutsideRenameUnresolved)
        self.assertEqual(self.held_rows(ledger.database), before)
        self.assertIn(style_ledger.OutsideFailure.CHILD_UNPROVED, repr(outcome))

    def test_a_deleted_closures_parameter_does_not_follow_into_the_surviving_call_under_lock(self) -> None:
        ledger = self.ledger()
        source = ("fn original() {\n    common_one();\n    common_two();\n    first(move |answers| {\n"
                  + "        consume(answers);\n    });\n    second(move |other| {\n        consume(other);\n"
                  + "    });\n    common_three();\n    common_four();\n}\n")
        target = ("fn renamed() {\n    common_one();\n    common_two();\n    second(move |answers| {\n"
                  + "        consume(answers);\n    });\n    common_three();\n    common_four();\n}\n")
        _ = self.commit_tip(ledger, {PARENT_FILE: source})
        _, (finding_id,) = self.judge_parent(ledger, ((4, "first(move |answers| {"),), kind="restructure")
        _ = self.commit_tip(ledger, {PARENT_FILE: target})
        before = self.held_rows(ledger.database)
        outcome, = self.follow_approved(ledger, [finding_id])
        self.assertIsInstance(outcome, style_ledger.OutsideRenameUnresolved)
        self.assertIn(style_ledger.OutsideFailure.CHILD_UNPROVED, repr(outcome))
        self.assertEqual(self.held_rows(ledger.database), before)

    def test_a_filed_and_an_unfiled_finding_follow_a_proven_outside_rename(self) -> None:
        for index, (filed, destination) in enumerate((
            (False, PARENT_FILE), (True, PARENT_FILE), (False, MOVED_FILE), (True, MOVED_FILE),
        )):
            with self.subTest(filed=filed, destination=destination):
                ledger = style_ledger.Ledger(self.repo, self.root / f"outside-{index}.db")
                source = "fn original() {\n    first();\n    second();\n    third();\n    fourth();\n}\n"
                target = source.replace("original", "renamed").replace("third();", "changed_third();").replace("fourth();", "changed_fourth();")
                _ = self.commit_tip(ledger, {PARENT_FILE: source, MOVED_FILE: "// empty\n", TWIN_FILE: target})
                hold = self.judge_parent if filed else self.hold_parent
                _, (finding_id,) = hold(ledger, ((1, "fn original() {"),), kind="restructure", before="keep this request", after="use a type")
                original, = ledger.held_findings(style_ledger.AllHeldFindings())
                changes: dict[str, str | None] = {PARENT_FILE: "// owner moved\n", destination: target,
                                                   TWIN_FILE: target + "// changed pre-existing twin\n"}
                tip = self.commit_tip(ledger, changes)
                outcome, = self.follow_approved(ledger, [finding_id])
                self.assertIsInstance(outcome, style_ledger.DeclarationMoved)
                database = ledger.database
                ledger.close()
                with style_ledger.Ledger(self.repo, database) as reopened:
                    row, = reopened.held_findings(style_ledger.AllHeldFindings())
                    self.assertEqual((row.finding_id, row.path, row.line, row.state, row.before, row.after,
                                      row.rule_blob, row.kind, row.text, row.ticket, row.reading, row.follow),
                                     (finding_id, destination, 1, original.state, original.before, original.after,
                                      original.rule_blob, original.kind, original.text, original.ticket, original.reading,
                                      style_ledger.FollowedDeclaration(PARENT_FILE, 1, tip)))
                    before = self.held_rows(database)
                    again, = self.follow_approved(reopened, [finding_id])
                    self.assertIsInstance(again, style_ledger.DeclarationInPlace)
                    self.assertEqual(self.held_rows(database), before)

    def test_an_outside_rename_needs_every_check_and_reports_its_mapped_declaration(self) -> None:
        source = "fn original() {\n    first();\n    second();\n    third();\n}\n"
        good = source.replace("original", "renamed")
        cases: tuple[tuple[str, str, dict[str, str | None], bool], ...] = (
            ("only call uses the old name", source, {PARENT_FILE: good + "fn caller() { original(); }\n"}, True),
            ("old declaration only in another crate", source, {PARENT_FILE: good, self.sources[2]: source}, True),
            ("one of three", source, {PARENT_FILE: good.replace("second();", "different();").replace("third();", "other();")}, False),
            ("changed keyword", "struct Original {\n    first: u32,\n    second: u32,\n}\n", {PARENT_FILE: "enum Renamed {\n    First,\n    Second,\n}\n"}, False),
            ("wrong impl owner", "impl Type {\n    fn original() {\n        first();\n        second();\n    }\n}\n", {PARENT_FILE: "impl Other {\n    fn renamed() {\n        first();\n        second();\n    }\n}\n"}, False),
            ("wrong implemented trait", "impl crate::First for Type {\n    fn original() {\n        first();\n        second();\n    }\n}\n", {PARENT_FILE: "impl crate::Second for Type {\n    fn renamed() {\n        first();\n        second();\n    }\n}\n"}, False),
            ("ambiguous mapped line", source, {PARENT_FILE: "fn renamed() { first(); second(); third(); } fn another() { first(); second(); third(); }\n"}, False),
            ("empty", "fn original() {}\n", {PARENT_FILE: "fn renamed() {}\n"}, False),
            ("semicolon has no body", "type Original = u32;\nfn nearby() { first(); }\n", {PARENT_FILE: "type Renamed = u32;\nfn nearby() { first(); }\n"}, False),
            ("one-line body changed", "fn original() { first(); }\n", {PARENT_FILE: "fn renamed() { other(); }\n"}, False),
            ("repeated lines count once", "fn original() {\n    same();\n    same();\n    same();\n}\n", {PARENT_FILE: "fn renamed() {\n    same();\n    other();\n    last();\n}\n"}, False),
            ("deleted site and zero targets", source, {PARENT_FILE: None}, False),
            ("two passing files", source, {PARENT_FILE: "// removed\n", MOVED_FILE: good, TWIN_FILE: good}, False),
            ("two items in one gained file", source, {PARENT_FILE: "// removed\n", MOVED_FILE: good + good.replace("renamed", "another")}, False),
            ("different crate only", source, {PARENT_FILE: "// removed\n", self.sources[2]: good}, False),
            ("original file counts beside gained file", source, {PARENT_FILE: "// mapped away\nfn unrelated() {}\n" + good, MOVED_FILE: good}, False),
        )
        for index, (name, old, changes, follows) in enumerate(cases):
            with self.subTest(case=name):
                with style_ledger.Ledger(self.repo, self.root / f"outside-limit-{index}.db") as ledger:
                    _ = self.commit_tip(ledger, {PARENT_FILE: old, MOVED_FILE: "// empty\n", TWIN_FILE: "// empty\n",
                                               self.sources[2]: source if name == "old declaration only in another crate" else "// empty\n"})
                    site_line = 2 if name.startswith("wrong ") else 1
                    _, (finding_id,) = self.hold_parent(ledger, ((site_line, old.splitlines()[site_line - 1]),), kind="restructure")
                    _ = self.commit_tip(ledger, changes)
                    before = self.held_rows(ledger.database)
                    outcome, = self.follow_approved(ledger, [finding_id])
                    if follows:
                        self.assertIsInstance(outcome, style_ledger.DeclarationMoved)
                        if isinstance(outcome, style_ledger.DeclarationMoved):
                            self.assertEqual(outcome.path, PARENT_FILE)
                    else:
                        self.assertEqual(self.held_rows(ledger.database), before)
                        self.assertIsInstance(outcome, style_ledger.OutsideRenameUnresolved)
                        self.assertEqual(ledger.held_findings(style_ledger.AllHeldFindings())[0].state, style_ledger.Unfiled())
                        if isinstance(outcome, style_ledger.OutsideRenameUnresolved):
                            evidence = outcome.evidence
                            if name == "deleted site and zero targets":
                                self.assertIsInstance(evidence.mapped, declarations.UnmappedSite)
                                self.assertIsInstance(evidence.candidates, style_ledger.NoOutsideCandidates)
                            elif name == "ambiguous mapped line":
                                self.assertEqual(evidence.mapped, declarations.UnmappedSite(declarations.MappingFailure.AMBIGUOUS))
                            elif PARENT_FILE in changes and changes[PARENT_FILE] != "// removed\n":
                                self.assertIsInstance(evidence.mapped, declarations.MappedDeclaration)
                            if isinstance(evidence.candidates, style_ledger.OutsideCandidates):
                                paths = [item.path for item in evidence.candidates.items]
                                self.assertEqual(paths, sorted(paths))
                                if MOVED_FILE in changes:
                                    self.assertIn(MOVED_FILE, paths)
                                if name == "one of three":
                                    candidate, = evidence.candidates.items
                                    self.assertEqual((candidate.unchanged, candidate.old_nonblank_count), (1, 3))
                                    self.assertIn(style_ledger.OutsideFailure.BODY_FAILED, candidate.checks)
                                if name == "two passing files":
                                    self.assertEqual({item.path for item in evidence.candidates.items if not item.checks},
                                                     {MOVED_FILE, TWIN_FILE})
        for index, old_elsewhere in enumerate((source, "#[cfg(test)] mod tests {\n" + source + "}\n")):
            with self.subTest(old_elsewhere=old_elsewhere):
                with style_ledger.Ledger(self.repo, self.root / f"outside-old-{index}.db") as ledger:
                    _ = self.commit_tip(ledger, {PARENT_FILE: source, MOVED_FILE: old_elsewhere, TWIN_FILE: "// empty\n"})
                    _, (finding_id,) = self.judge_parent(ledger, ((1, "fn original() {"),), kind="restructure")
                    _ = self.commit_tip(ledger, {PARENT_FILE: good})
                    before = self.held_rows(ledger.database)
                    outcome, = self.follow_approved(ledger, [finding_id])
                    self.assertNotIsInstance(outcome, style_ledger.DeclarationMoved)
                    self.assertEqual(self.held_rows(ledger.database), before)

        for filed in (False, True):
            with self.subTest(preexisting_destination=True, filed=filed):
                with style_ledger.Ledger(self.repo, self.root / f"outside-preexisting-{filed}.db") as ledger:
                    _ = self.commit_tip(ledger, {PARENT_FILE: source, MOVED_FILE: good, TWIN_FILE: "// empty\n"})
                    hold = self.judge_parent if filed else self.hold_parent
                    _, (finding_id,) = hold(ledger, ((1, "fn original() {"),), kind="restructure")
                    _ = self.commit_tip(ledger, {PARENT_FILE: None, MOVED_FILE: good + "// edited twin\n"})
                    before = self.held_rows(ledger.database)
                    outcome, = self.follow_approved(ledger, [finding_id])
                    self.assertIsInstance(outcome, style_ledger.OutsideRenameUnresolved)
                    self.assertEqual(self.held_rows(ledger.database), before)
                    self.assertIn(MOVED_FILE, repr(outcome))
                    self.assertIn("declaration not gained", repr(outcome))

    def test_children_follow_only_when_their_renamed_owner_is_proven(self) -> None:
        cases = (
            ("let", "fn original() {\n    let rows = collect();\n    publish(rows);\n    finish();\n}\n", 2, "rows", True),
            ("closure", "fn original() {\n    serve(move |answers| {\n        publish(answers);\n    });\n    finish();\n}\n", 2, "answers", True),
            ("method", "struct Original {\n    value: u32,\n}\nimpl Original {\n    fn child(&self) {\n        first();\n        second();\n    }\n}\n", 5, "child", True),
            ("trait associated item", "trait Original {\n    const CHILD: u32 = 7;\n    fn child() { first(); }\n}\n", 2, "CHILD", True),
            ("child renamed", "fn original() {\n    let rows = collect();\n    publish(rows);\n    finish();\n}\n", 2, "rows", False),
            ("owner still declared", "struct Original {\n    value: u32,\n}\nimpl Original {\n    fn child(&self) { first(); }\n}\n", 5, "child", False),
            ("call belongs to function", "fn original() {\n    rows();\n    finish();\n}\n", 2, "rows", True),
            ("shadowed binding", "fn original() {\n    let rows = collect();\n    { let rows = other(); publish(rows); }\n    finish();\n}\n", 2, "rows", False),
        )
        for index, (name, source, line, child, follows) in enumerate(cases):
            for moved in (False, True):
                with self.subTest(case=name, moved=moved):
                    with style_ledger.Ledger(self.repo, self.root / f"outside-child-{index}-{moved}.db") as ledger:
                        _ = self.commit_tip(ledger, {PARENT_FILE: source, MOVED_FILE: "// empty\n", TWIN_FILE: "// empty\n"})
                        _, (finding_id,) = self.judge_parent(ledger, ((line, source.splitlines()[line - 1].strip()),),
                                                           before=child, after="a better name", kind="restructure")
                        target = source.replace("original", "renamed").replace("Original", "Renamed")
                        if name == "child renamed":
                            target = target.replace("rows", "entries")
                        if name == "owner still declared":
                            target += "struct Original;\n"
                        destination = MOVED_FILE if moved else PARENT_FILE
                        changes: dict[str, str | None] = {PARENT_FILE: "// owner moved\n", destination: target}
                        tip = self.commit_tip(ledger, changes)
                        before = self.held_rows(ledger.database)
                        outcome, = self.follow_approved(ledger, [finding_id])
                        if follows:
                            self.assertIsInstance(outcome, style_ledger.DeclarationMoved)
                            row, = ledger.held_findings(style_ledger.AllHeldFindings())
                            self.assertEqual((row.path, row.line, row.state, row.follow),
                                             (destination, line, style_ledger.Filed(self.root / "decision.md"),
                                              style_ledger.FollowedDeclaration(PARENT_FILE, line, tip)))
                        else:
                            self.assertNotIsInstance(outcome, style_ledger.DeclarationMoved)
                            self.assertEqual(self.held_rows(ledger.database), before)

    def test_outside_follow_preserves_existing_follow_authority_and_write_rechecks(self) -> None:
        ledger = self.ledger()
        source = "fn original() {\n    first();\n    second();\n}\n"
        _ = self.commit_tip(ledger, {PARENT_FILE: source})
        _, (finding_id,) = self.hold_parent(ledger, ((1, "fn original() {"),), kind="restructure")
        read = ledger.synced_commit()
        planned = self.commit_tip(ledger, {PARENT_FILE: source.replace("original", "renamed")})
        before = self.held_rows(ledger.database)
        with self.assertRaisesRegex(style_ledger.LedgerError, "synced tip moved"):
            _ = ledger.follow_declarations([finding_id], read, lambda _: True)
        self.assertEqual(self.held_rows(ledger.database), before)
        original_read = declarations.read_declarations
        changed = False

        def read_during_sync(text: str) -> declarations.DeclaredFile:
            nonlocal changed
            if not changed:
                changed = True
                _ = self.commit_tip(ledger, {MOVED_FILE: "fn helper() {}\n"})
            return original_read(text)

        with (mock.patch.object(style_ledger, "read_declarations", read_during_sync),
              self.assertRaisesRegex(style_ledger.LedgerError, "synced tip moved")):
            _ = ledger.follow_declarations([finding_id], planned, lambda _: True)
        self.assertEqual(self.held_rows(ledger.database), before)
        outcome, = self.follow_approved(ledger, [finding_id])
        self.assertIsInstance(outcome, style_ledger.DeclarationMoved)

        with style_ledger.Ledger(self.repo, self.root / "outside-row-recheck.db") as other:
            _ = self.commit_tip(other, {PARENT_FILE: source, MOVED_FILE: "// empty\n", TWIN_FILE: "// empty\n"})
            _, (finding_id,) = self.hold_parent(other, ((1, "fn original() {"),), kind="restructure")
            _ = self.commit_tip(other, {PARENT_FILE: source.replace("original", "renamed")})
            judged = style_ledger.Ledger.finding_anchor
            wrote = False

            def read_during_row_change(reader: style_ledger.Ledger, finding: style_ledger.HeldFinding) -> style_ledger.FindingAnchor | style_ledger.NeedsJudgment:
                nonlocal wrote
                if not wrote:
                    wrote = True
                    with closing(sqlite3.connect(other.database)) as connection, connection:
                        _ = connection.execute("UPDATE held_findings SET text='fresh request' WHERE finding_id=?", (finding_id,))
                return judged(reader, finding)

            with mock.patch.object(style_ledger.Ledger, "finding_anchor", read_during_row_change):
                outcome, = self.follow_approved(other, [finding_id])
            self.assertIsInstance(outcome, style_ledger.DeclarationMoved)
            row, = other.held_findings(style_ledger.AllHeldFindings())
            self.assertEqual(row.text, "fresh request")

    def test_live_outside_rename_examples_follow_only_the_two_retained_children(self) -> None:
        self._assert_live_outside_rename_examples()

    def _assert_live_outside_rename_examples(self) -> None:
        ledger = self.ledger()
        old_body = ["    let rows = collect();", "    serve(move |answers| publish(answers));"]
        old_body.extend(f"    step_{index}();" for index in range(50))
        new_body = old_body[:43] + [f"    replacement_{index}();" for index in range(9)]
        old_name = "uncached_completed_rows_arrive_before_hierarchy_discovery_is_released"
        new_name = "uncached_first_publication_respects_its_budget_and_holds_claude_rows"
        source = f"fn {old_name}() {{\n" + "\n".join(old_body) + "\n}\n"
        _ = self.commit_tip(ledger, {PARENT_FILE: source})
        _, ids = self.judge_parent(ledger, ((2, old_body[0].strip()), (3, old_body[1].strip())), kind="restructure")
        target = f"fn {new_name}() {{\n" + "\n".join(new_body) + "\n}\n"
        tip = self.commit_tip(ledger, {PARENT_FILE: "// relocated\n" + target})
        outcomes = self.follow_approved(ledger, list(ids))
        self.assertEqual([type(outcome) for outcome in outcomes], [style_ledger.DeclarationMoved] * 2)
        rows = ledger.held_findings(style_ledger.AllHeldFindings())
        self.assertEqual([(row.finding_id, row.line, row.state, row.follow) for row in rows],
                         [(finding_id, line + 1, style_ledger.Filed(self.root / "decision.md"),
                           style_ledger.FollowedDeclaration(PARENT_FILE, line, tip)) for finding_id, line in zip(ids, (2, 3))])
        cases = (
            ("device", "fn device_line() { Device::new() }\n", "fn total_line() { Total::new() }\n"),
            ("CPU test", "fn original() {\n" + "\n".join(f"    check_{i}();" for i in range(8)) + "\n}\n",
             "fn renamed() {\n" + "\n".join([f"    check_{i}();" for i in range(3)] + [f"    changed_{i}();" for i in range(5)]) + "\n}\n"),
            ("internal docs count", "struct CratesIoInfo {\n    /// old one\n    a: u32,\n    /// old two\n    b: u32,\n    /// old three\n    /// old four\n    c: u32,\n}\n",
             "struct CratesIoRelease {\n    /// new one\n    a: u32,\n    /// new two\n    b: u32,\n    /// new three\n    /// new four\n    c: u32,\n}\n"),
            ("changed keyword", "struct CratesIoFields {\n" + "\n".join(f"    field_{i}: u32," for i in range(9)) + "\n}\n",
             "enum CratesIoSection {\n    Value,\n}\n"),
        )
        for index, (name, old, after) in enumerate(cases):
            with self.subTest(case=name):
                with style_ledger.Ledger(self.repo, self.root / f"live-limit-{index}.db") as other:
                    _ = self.commit_tip(other, {PARENT_FILE: old, MOVED_FILE: "// empty\n", TWIN_FILE: "// empty\n"})
                    _, (finding_id,) = self.judge_parent(other, ((1, old.splitlines()[0]),), kind="restructure")
                    destination = PARENT_FILE if name == "changed keyword" else MOVED_FILE
                    changes: dict[str, str | None] = {PARENT_FILE: after} if destination == PARENT_FILE else {PARENT_FILE: "// removed\n", MOVED_FILE: after}
                    _ = self.commit_tip(other, changes)
                    before = self.held_rows(other.database)
                    outcome, = self.follow_approved(other, [finding_id])
                    self.assertIsInstance(outcome, style_ledger.OutsideRenameUnresolved)
                    self.assertEqual(self.held_rows(other.database), before)
                    self.assertIn(destination, repr(outcome))
                    if isinstance(outcome, style_ledger.OutsideRenameUnresolved):
                        if name == "changed keyword":
                            self.assertEqual(outcome.evidence.mapped, declarations.MappedDeclaration(
                                PARENT_FILE, 1, declarations.Declaration("enum", "CratesIoSection", declarations.ModuleItem()),
                            ))
                        candidates = outcome.evidence.candidates
                        if isinstance(candidates, style_ledger.OutsideCandidates):
                            counts = {(item.unchanged, item.old_nonblank_count) for item in candidates.items if item.path == destination}
                            if name == "changed keyword":
                                self.assertIn((0, 9), counts)
                            elif name == "internal docs count":
                                self.assertIn((3, 7), counts)
                            elif name == "CPU test":
                                self.assertIn((3, 8), counts)
                            elif name == "device":
                                self.assertIn((0, 1), counts)

        for index, name in enumerate(("account name", "LocalAnswers", "renders_primary_marker")):
            with self.subTest(case=name):
                with style_ledger.Ledger(self.repo, self.root / f"live-existing-{index}.db") as other:
                    if name == "renders_primary_marker":
                        old = "fn renders_primary_marker() {\n    primary();\n    label();\n}\n"
                        existing = old.replace("renders_primary_marker", "worktree_entry_label")
                        target = existing + "// absorbed into the old label function\n"
                    else:
                        old = f"struct {name.replace(' ', '_')} {{\n    value: u32,\n}}\n"
                        existing = old
                        target = old.replace(name.replace(" ", "_"), "Different")
                    _ = self.commit_tip(other, {PARENT_FILE: old, MOVED_FILE: existing, TWIN_FILE: "// empty\n"})
                    _, (finding_id,) = self.judge_parent(other, ((1, old.splitlines()[0]),), kind="restructure")
                    _ = self.commit_tip(other, {PARENT_FILE: target if name != "renders_primary_marker" else "// removed\n",
                                              MOVED_FILE: target if name == "renders_primary_marker" else existing})
                    before = self.held_rows(other.database)
                    outcome, = self.follow_approved(other, [finding_id])
                    self.assertNotIsInstance(outcome, style_ledger.DeclarationMoved)
                    self.assertEqual(self.held_rows(other.database), before)

    def test_a_test_module_glob_does_not_block_a_file_level_trait_impl(self) -> None:
        for index, destination in enumerate((PARENT_FILE, MOVED_FILE)):
            with self.subTest(destination=destination):
                ledger = style_ledger.Ledger(self.repo, self.root / f"module-glob-{index}.db")
                self.addCleanup(ledger.close)
                source = (
                    "use crate::c::Trait;\nimpl Trait for Type {\n    fn method(&self) { 7 }\n}\n"
                    "#[cfg(test)]\nmod tests { use super::*; }\n"
                )
                _ = self.commit_tip(ledger, {PARENT_FILE: source, MOVED_FILE: "pub fn helper() {}\n",
                                           TWIN_FILE: "pub trait Trait { fn method(&self); }\n"})
                _, (finding_id,) = self.judge_parent(ledger, ((3, "7"),), kind="restructure")
                changes: dict[str, str | None]
                if destination == PARENT_FILE:
                    changes = {PARENT_FILE: source + "pub fn unrelated() {}\n"}
                else:
                    changes = {PARENT_FILE: "pub fn unrelated() {}\n", MOVED_FILE: source}
                tip = self.commit_tip(ledger, changes)
                before = self.held_rows(ledger.database)
                outcome, = self.follow_approved(ledger, [finding_id])
                if destination == PARENT_FILE:
                    self.assertIsInstance(outcome, style_ledger.DeclarationInPlace)
                    self.assertEqual(self.held_rows(ledger.database), before)
                else:
                    self.assertIsInstance(outcome, style_ledger.DeclarationMoved)
                    row, = ledger.held_findings(style_ledger.HeldFindingsInState("filed"))
                    self.assertEqual((row.finding_id, row.path, row.line, row.state, row.follow),
                                     (finding_id, destination, 3, style_ledger.Filed(self.root / "decision.md"),
                                      style_ledger.FollowedDeclaration(PARENT_FILE, 3, tip)))

    def test_a_block_import_of_the_trait_name_does_not_block_the_file_level_impl(self) -> None:
        ledger = self.ledger()
        source = (
            "use other::Hittable;\nimpl Hittable<Target> for Pane {\n    fn method(&self) { 7 }\n}\n"
            "#[cfg(test)]\nmod tests { use other::Hittable; }\n"
        )
        _ = self.commit_tip(ledger, {PARENT_FILE: source})
        _, (finding_id,) = self.hold_parent(ledger, ((3, "7"),), kind="restructure")
        _ = self.commit_tip(ledger, {PARENT_FILE: source + "pub fn unrelated() {}\n"})
        before = self.held_rows(ledger.database)
        outcome, = self.follow_approved(ledger, [finding_id])
        self.assertIsInstance(outcome, style_ledger.DeclarationInPlace)
        self.assertEqual(self.held_rows(ledger.database), before)

    def test_a_relative_trait_import_resolves_from_the_file_module(self) -> None:
        cases = (
            ("crates/alpha/src/nested/a.rs", "use super::Trait;", "crate::nested::Trait", "same file"),
            ("crates/alpha/src/nested/a.rs", "use self::inner::Trait;", "crate::nested::a::inner::Trait", "same file"),
            ("crates/alpha/src/nested/deeper/a.rs", "use super::super::Trait;", "crate::nested::Trait", "same file"),
            ("crates/alpha/src/nested/mod.rs", "use self::Trait;", "crate::nested::Trait", "same file"),
            ("crates/alpha/src/nested/a.rs", "use super::Trait;", "crate::nested::Trait", "move"),
            ("crates/alpha/src/nested/a.rs", "use super::Trait;", "crate::different::Trait", "different trait"),
            ("crates/alpha/src/nested/a.rs", "", "self::inner::Trait", "direct header"),
            ("crates/alpha/src/nested/a.rs", "", "super::Trait", "direct header"),
        )
        for index, (path, imported, rooted, action) in enumerate(cases):
            with self.subTest(path=path, imported=imported, action=action, rooted=rooted):
                ledger = style_ledger.Ledger(self.repo, self.root / f"relative-trait-{index}.db")
                self.addCleanup(ledger.close)
                trait = rooted if action == "direct header" else "Trait"
                source = f"{imported}\nimpl {trait} for Type {{\n    fn method(&self) {{ 7 }}\n}}\n"
                parents: dict[str, str | None] = {
                    "crates/alpha/src/lib.rs": "mod nested;\n",
                    "crates/alpha/src/nested/mod.rs": "mod a; mod b; mod deeper;\n",
                    "crates/alpha/src/nested/deeper/mod.rs": "mod a;\n",
                }
                parents[path] = source
                _ = self.commit_tip(ledger, parents)
                _, (finding_id,) = self.judge_parent(ledger, ((3, "7"),), path=path, kind="restructure")
                if action == "direct header":
                    absolute = "crate::nested::a::inner::Trait" if rooted.startswith("self") else "crate::nested::Trait"
                    after = source.replace(rooted, absolute)
                else:
                    after = source.replace(imported, f"use {rooted};")
                destination = "crates/alpha/src/nested/b.rs" if action == "move" else path
                changes: dict[str, str | None] = {destination: after}
                if destination != path:
                    changes[path] = "pub fn unrelated() {}\n"
                tip = self.commit_tip(ledger, changes)
                before = self.held_rows(ledger.database)
                outcome, = self.follow_approved(ledger, [finding_id])
                if action == "different trait":
                    self.assertIsInstance(outcome, (style_ledger.TraitIdentityUncertain, style_ledger.DeclarationGoneFromFile))
                    self.assertEqual(self.held_rows(ledger.database), before)
                elif action == "move":
                    self.assertIsInstance(outcome, style_ledger.DeclarationMoved)
                    row = next(row for row in ledger.held_findings(style_ledger.AllHeldFindings())
                               if row.finding_id == finding_id)
                    self.assertEqual((row.path, row.line, row.state, row.follow),
                                     (destination, 3, style_ledger.Filed(self.root / "decision.md"),
                                      style_ledger.FollowedDeclaration(path, 3, tip)))
                else:
                    self.assertIsInstance(outcome, style_ledger.DeclarationInPlace)
                    self.assertEqual(self.held_rows(ledger.database), before)

    def test_block_and_relative_import_limits_keep_the_finding(self) -> None:
        cases = (
            (PARENT_FILE, "#[cfg(test)]\nmod tests {\nuse super::*;\nimpl Trait for Type {\n    fn method(&self) { 7 }\n}\n}\n", 5),
            (PARENT_FILE, "use crate::c::*;\nimpl Trait for Type {\n    fn method(&self) { 7 }\n}\n", 3),
            (PARENT_FILE, "#[cfg(test)] use crate::c::Trait;\nimpl Trait for Type {\n    fn method(&self) { 7 }\n}\n", 3),
            (PARENT_FILE, "use super::super::Trait;\nimpl Trait for Type {\n    fn method(&self) { 7 }\n}\n", 3),
            ("crates/alpha/examples/a.rs", "use self::Trait;\nimpl Trait for Type {\n    fn method(&self) { 7 }\n}\n", 3),
            (PARENT_FILE, "mod tests {\nuse crate::c::Trait;\nimpl Trait for Type {\n    fn method(&self) { 7 }\n}\n}\n", 4),
            (PARENT_FILE, "mod tests {\nimpl self::Trait for Type {\n    fn method(&self) { 7 }\n}\n}\n", 3),
            (PARENT_FILE, "fn container() {\nuse crate::c::*;\nimpl Trait for Type {\n    fn method(&self) { 7 }\n}\n}\n", 4),
        )
        for index, (path, source, line) in enumerate(cases):
            with self.subTest(path=path, source=source):
                ledger = style_ledger.Ledger(self.repo, self.root / f"trait-import-limit-{index}.db")
                self.addCleanup(ledger.close)
                _ = self.commit_tip(ledger, {path: source, TWIN_FILE: "pub trait Trait {}\n"})
                _, (finding_id,) = self.hold_parent(ledger, ((line, "7"),), path=path, kind="restructure")
                _ = self.commit_tip(ledger, {path: source + "pub fn unrelated() {}\n"})
                before = self.held_rows(ledger.database)
                outcome, = self.follow_approved(ledger, [finding_id])
                self.assertIsInstance(outcome, style_ledger.TraitIdentityUncertain)
                self.assertEqual(self.held_rows(ledger.database), before)

    def test_same_line_built_qualifiers_keep_enclosing_aliases_uncertain(self) -> None:
        sites = (
            "mod imports { use crate::other::Other as Trait; pub fn caller() { Trait::old(); } }",
            "pub fn caller() { use crate::other::Other as Trait; Trait::old(); }",
            "pub fn caller() { Trait::old(); } mod imports { use crate::other::Other as Trait; pub fn caller() { Trait::old(); } }",
        )
        for index, site in enumerate(sites):
            with self.subTest(site=site):
                ledger = style_ledger.Ledger(self.repo, self.root / f"same-line-{index}.db")
                self.addCleanup(ledger.close)
                source = "impl crate::b::Trait for Type {\n    fn old(&self) { 7 }\n}\n"
                _ = self.commit_tip(ledger, {PARENT_FILE: source, MOVED_FILE: "pub trait Trait {}\n",
                                           TWIN_FILE: site + "\n"})
                _, (finding_id,) = self.judge_parent(ledger, ((2, "7"),), kind="restructure")
                _ = self.built_finding(ledger, TWIN_FILE, "Trait::old", "Trait::new")
                _ = self.commit_tip(ledger, {PARENT_FILE: source.replace("fn old", "fn new")})
                before = self.held_rows(ledger.database)
                outcome, = self.follow_approved(ledger, [finding_id])
                self.assertIsInstance(outcome, style_ledger.TraitIdentityUncertain)
                self.assertEqual(self.held_rows(ledger.database), before)

    def test_unproved_module_layouts_keep_relative_trait_findings_unchanged(self) -> None:
        root = "crates/alpha/src/"
        cases: tuple[tuple[str, str, dict[str, str]], ...] = (
            ("nested/main.rs", "crate::nested::Trait", {"lib.rs": "mod nested;", "nested/mod.rs": "pub mod main;"}),
            ("nested/lib.rs", "crate::nested::Trait", {"lib.rs": "mod nested;", "nested/mod.rs": "pub mod lib;"}),
            ("bin/tool.rs", "crate::bin::tool::Trait", {}),
            ("actual.rs", "crate::actual::Trait", {"lib.rs": '#[path="actual.rs"] mod renamed;'}),
            ("missing/a.rs", "crate::missing::a::Trait", {}),
            ("guarded.rs", "crate::guarded::Trait", {"lib.rs": "#[cfg(test)] mod guarded;"}),
            ("custom.rs", "crate::custom::Trait", {"lib.rs": "mod custom;"}),
        )
        for index, (relative, rooted, parents) in enumerate(cases):
            with self.subTest(relative=relative):
                ledger = style_ledger.Ledger(self.repo, self.root / f"layout-{index}.db")
                self.addCleanup(ledger.close)
                source = "impl self::Trait for Type {\n    fn method(&self) { 7 }\n}\n"
                path = root + relative
                files: dict[str, str | None] = {root + name: text + "\n" for name, text in parents.items()}
                files[path] = source
                if relative == "custom.rs":
                    files["crates/alpha/Cargo.toml"] = ('[package]\nname="alpha"\nversion="0.1.0"\n'
                                                       '[lib]\npath="src/custom.rs"\n')
                _ = self.commit_tip(ledger, files)
                _, (finding_id,) = self.hold_parent(ledger, ((2, "7"),), path=path, kind="restructure")
                _ = self.commit_tip(ledger, {path: source.replace("self::Trait", rooted)})
                before = self.held_rows(ledger.database)
                outcome, = self.follow_approved(ledger, [finding_id])
                self.assertIsInstance(outcome, style_ledger.TraitIdentityUncertain)
                self.assertEqual(self.held_rows(ledger.database), before)

    def test_a_nested_main_module_does_not_move_a_finding_to_its_parent_trait(self) -> None:
        ledger = self.ledger()
        root = "crates/alpha/src/"
        path = root + "nested/main.rs"
        destination = root + "destination.rs"
        source = "impl self::Trait for Type {\n    fn method(&self) { 7 }\n}\n"
        _ = self.commit_tip(ledger, {root + "lib.rs": "mod nested; mod destination;\n",
                                   root + "nested/mod.rs": "pub mod main;\n", path: source})
        _, (finding_id,) = self.judge_parent(ledger, ((2, "7"),), path=path, kind="restructure")
        _ = self.commit_tip(ledger, {path: "pub fn unrelated() {}\n",
                                   destination: source.replace("self::Trait", "crate::nested::Trait")})
        before = self.held_rows(ledger.database)
        outcome, = self.follow_approved(ledger, [finding_id])
        self.assertIsInstance(outcome, style_ledger.TraitIdentityUncertain)
        self.assertEqual(self.held_rows(ledger.database), before)

    def test_a_plain_main_module_chain_keeps_relative_shortcuts_identity(self) -> None:
        ledger = self.ledger()
        root = "crates/alpha/src/"
        path = root + "tui/keys/output.rs"
        destination = root + "tui/keys/other.rs"
        source = "use super::Shortcuts;\nimpl Shortcuts for Pane {\n    fn method(&self) { 7 }\n}\n"
        _ = self.commit_tip(ledger, {
            root + "lib.rs": None,
            root + "main.rs": "mod tui;\n",
            root + "tui/mod.rs": "mod keys;\n",
            root + "tui/keys.rs": "mod output; mod other; pub trait Shortcuts {}\n",
            path: source,
            destination: "pub fn unrelated() {}\n",
        })
        _, (finding_id,) = self.judge_parent(ledger, ((3, "7"),), path=path, kind="restructure")
        _ = self.commit_tip(ledger, {path: "pub fn unrelated() {}\n", destination: source.replace(
            "super::Shortcuts", "crate::tui::keys::Shortcuts")})
        outcome, = self.follow_approved(ledger, [finding_id])
        self.assertIsInstance(outcome, style_ledger.DeclarationMoved)
        row = next(row for row in ledger.held_findings(style_ledger.AllHeldFindings()) if row.finding_id == finding_id)
        self.assertEqual((row.path, row.line, row.state), (destination, 3, style_ledger.Filed(self.root / "decision.md")))



if __name__ == "__main__":
    _ = unittest.main()
