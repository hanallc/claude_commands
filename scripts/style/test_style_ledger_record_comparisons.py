"""Compare the ledger decisions that select and record work."""

from __future__ import annotations

import io
import json
import sqlite3
import unittest
from collections import Counter
from collections.abc import Callable
from contextlib import AbstractContextManager, closing, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from typing import cast, final
from unittest import mock

from scripts.style.style_reader_test_support import listed_sites, latest_held
from scripts.production import style_units
from scripts.style import (_rule_request, coverage_report, rules, style_ledger, style_plan, style_proposals,
                           style_reader, unit_plans)
from scripts.style import ledger_test_support
from scripts.style.ledger_test_support import LedgerTestCase, TicketResultCase, ticket_owner_id
from scripts.style.style_next_adapter import PresentLedgerRevision
from scripts.style.style_plan_test_support import StylePlanFixture


@final
class TicketReplyTests(unittest.TestCase):
    def check_reply(self, reply: object, expected: str) -> None:
        """Check the stored text of a reply from a ledger at revision 15."""
        ticket_result = cast(Callable[..., object], getattr(ledger_test_support, "_TicketResult"))
        ticket_changes = cast(Callable[..., list[str]], getattr(ledger_test_support, "_ticket_changes"))
        result = ticket_result(reply, (), Counter[str](), 15, 15)
        self.assertEqual(ticket_changes(Path("/fixture"), Counter[str](), [result])[0], "reply " + expected)

    def test_only_the_revision_gets_the_revision_name(self) -> None:
        self.check_reply("1234567 at 15:15 +07", "'<printed1>'")
        self.check_reply((15, "15 files"), "(15, '15 files')")
        self.check_reply((PresentLedgerRevision(15), 'INSERT INTO "ledger_revision" VALUES(1,15);'),
                         "(<revision>, 'INSERT INTO \"ledger_revision\" VALUES(1,<revision>);')")
        self.check_reply((PresentLedgerRevision(16), 'INSERT INTO "ledger_revision" VALUES(1,16);'),
                         "(PresentLedgerRevision(value=16), 'INSERT INTO \"ledger_revision\" VALUES(1,16);')")


@final
class RecordComparisons(LedgerTestCase):
    def test_build_inputs(self) -> None:
        seed, _, _, ids, checkpoint = self.checkpointed_decision_ticket()
        reading = style_ledger.ReadByPerson("ana")

        def build(copy: style_ledger.Ledger) -> object:
            with self.assertRaisesRegex(style_ledger.LedgerError, "still holds") as single:
                copy.mark_built(ids[0])
            with self.assertRaisesRegex(style_ledger.LedgerError, "still holds") as batch:
                _ = copy.mark_built_at_merge(ids, checkpoint, reading)
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("UPDATE tickets SET state='merged' WHERE id='1'")
            copy.mark_built(ids[0])
            copy.mark_built(ids[0])
            result = copy.mark_built_at_merge(ids[1:], checkpoint, reading)
            return str(single.exception), str(batch.exception), result, copy.named_held(ids)

        self.check_recorded_tickets(seed, ("build-change", "build-change"), build,
                                    proves=("decide-build-inputs/mark_built", "decide-build-inputs/mark_built_at_merge"),
                                    other_writer=True)

        def refused(copy: style_ledger.Ledger) -> str:
            copy.mark_built(ids[0])
            return "accepted"

        decide = cast(Callable[..., object], getattr(style_ledger, "_decision"))

        def change(writer: object, action: str, *inputs: object) -> object:
            if action == "build-inputs":
                with self.assertRaises(style_ledger.LedgerError):
                    _ = decide(writer, action, *inputs)
                return {"effects": []}
            return decide(writer, action, *inputs)

        with mock.patch.object(style_ledger, "_decision", change), self.assertRaisesRegex(AssertionError, "accepted"):
            self.check_recorded_tickets(seed, (), refused, read_only=True, proves=("decide-build-inputs/mark_built",))

    def test_build_rollback(self) -> None:
        seed, _, _, ids, checkpoint = self.checkpointed_decision_ticket()
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET state='merged' WHERE id='1'")
            _ = db.execute("""
                CREATE TRIGGER refuse_second BEFORE UPDATE OF state ON held_findings
                WHEN NEW.state='built' AND EXISTS(SELECT 1 FROM held_findings WHERE state='built')
                BEGIN SELECT RAISE(ABORT,'second build refused'); END
            """)

        def rollback(copy: style_ledger.Ledger) -> object:
            before = self.ledger_contents(copy)
            with self.assertRaisesRegex((sqlite3.Error, style_ledger.LedgerError), "second build refused") as refused:
                _ = copy.mark_built_at_merge(ids, checkpoint, style_ledger.NotReadByPerson())
            self.assertEqual(self.ledger_contents(copy), before)
            return str(refused.exception), copy.named_held(ids)

        self.check_recorded_tickets(seed, ("build-change",), rollback, read_only=True,
                                    proves=("decide-build-inputs/mark_built_at_merge", "build-change/built"))

    def test_schema(self) -> None:
        def open_schema(copy: style_ledger.Ledger) -> object:
            target = copy.database.with_suffix(".empty")
            with closing(sqlite3.connect(target)):
                pass
            with closing(style_ledger.Ledger(self.repo, target)) as fresh:
                schema = tuple(row for row in self.ledger_contents(fresh) if '"ledger_revision"' not in row)
            with closing(sqlite3.connect(target)) as db, db:
                _ = db.execute("UPDATE schema_version SET version=9999")
            with self.assertRaisesRegex(style_ledger.CheckCouldNotRun, "unsupported ledger schema") as error:
                _ = style_ledger.Ledger(self.repo, target)
            return schema, str(error.exception)

        self.check_recorded_tickets(self.ledger(), (), open_schema, read_only=True, proves=("schema",))

    def test_revision_and_recovery(self) -> None:
        seed = self.ledger()
        rule = self.rule("batch")
        seed.set_tip(self.initial_tip)
        owner = style_ledger.BatchOwner("batch")
        seed.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha",
                        list(self.sources[:2]), [rule], batch_owner=owner)
        revision = seed.revision()

        def recover(copy: style_ledger.Ledger) -> object:
            before = copy.revision()
            self.assertEqual(before, revision)
            copy.ticket_drop_batch("999", owner)
            with self.assertRaises(style_ledger.TicketBatchMismatch) as mismatch:
                copy.ticket_drop_batch("1", style_ledger.BatchOwner("other"))
            self.assertEqual(copy.revision(), before)
            copy.ticket_drop_batch("1", owner)
            return PresentLedgerRevision(before), str(mismatch.exception), copy.ticket_get("1"), copy.revision() != before

        def compare() -> None:
            self.check_recorded_tickets(seed, ("recover",), recover, proves=("decide-revision", "recover"))

        compare()
        _reject_decision_change(self, compare, "revision", -1)

    def test_unit_report(self) -> None:
        seed = self.ledger()
        now = datetime.now(UTC)

        def report(copy: style_ledger.Ledger) -> object:
            return style_units.read_snapshot(copy.database, now, self.root, {})

        def compare() -> None:
            self.check_recorded_tickets(seed, ("decide-shared",), report, read_only=True,
                                        proves=("decide-shared/unit_report",))

        compare()
        rule = self.rule("unit")
        seed.set_tip(self.initial_tip)
        seed.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [self.sources[0]], [rule])
        seed.ticket_assign("1", "main")
        compare()
        _reject_writer_change(self, compare, "decide-shared", {"tickets": [], "refills": [], "splits": []})

    def test_proposal_inputs(self) -> None:
        rule, issue, ids = self.decision_findings()
        seed = self.ledger()
        seed.set_tip(self.initial_tip, "main")
        owner = ticket_owner_id("names")

        def proposal(copy: style_ledger.Ledger) -> object:
            with self.assertRaises(style_ledger.LedgerError) as error:
                copy.ticket_add("1", owner, "proposal", "names", "crates/alpha", list(self.sources[:2]),
                                [rule], proposal=str(issue), finding_ids=("missing",))
            copy.ticket_add("1", owner, "proposal", "names", "crates/alpha", list(self.sources[:2]),
                            [rule], proposal=str(issue), finding_ids=ids)
            ticket = copy.ticket_get("1")
            empty = copy.held_findings_for_reservation({**ticket, "finding_ids": []})
            members = copy.held_findings_for_reservation(ticket)
            return (str(error.exception), empty, members, copy.pinned_rule_texts("1"), copy.proposal_cells("1"),
                    copy.unjudged_ticket_cells("1", self.initial_tip, lambda path: True))

        self.check_recorded_tickets(seed, ("add",), proposal,
                                    proves=("decide-record-proposal", "decide-record-proposal-cells",
                                            "decide-record-components", "decide-record-draft", "decide-record-rules",
                                            "decide-record-pins", "decide-texts", "decide-reservation-findings"))

    def test_widen(self) -> None:
        seed, _ = self.widen_ticket()
        path = "crates/alpha/src/changed.rs"

        def widen(copy: style_ledger.Ledger) -> object:
            with self.assertRaises(style_ledger.LedgerError) as refused:
                _ = copy.ticket_widen("1", (path,), "move", "worker", lambda: frozenset((path,)))
            added = copy.ticket_widen("1", (path,), "move", "worker", frozenset[str])
            repeat = copy.ticket_widen("1", (path,), "move", "worker", frozenset[str])
            return str(refused.exception), added, repeat, copy.open_ticket_reservation(copy.ticket_get("1"))

        self.check_recorded_tickets(seed, ("widen",), widen,
                                    proves=("decide-reservation-approved", "decide-reservation-authorize",
                                            "decide-reservation-widened-plan"))

    def test_reservation_paths(self) -> None:
        seed, _, _, ids, _ = self.checkpointed_decision_ticket()
        seed.finding_need(ids[0], self.sources[1])

        def needs(copy: style_ledger.Ledger) -> object:
            return copy.finding_needs(ids[0]), copy.finding_needs("unknown")

        def compare() -> None:
            self.check_recorded_tickets(seed, (), needs, read_only=True, proves=("decide-reservation-finding-paths",))

        compare()
        _reject_decision_change(self, compare, "reservation-finding-paths", [])

    def test_restore(self) -> None:
        seed, _, _, ids, _ = self.withdrawn_checkpointed_ticket()

        def restore(copy: style_ledger.Ledger) -> object:
            with self.assertRaises(style_ledger.LedgerError) as missing:
                copy.ticket_restore_checkpoint("missing")
            copy.ticket_restore_checkpoint("1")
            return str(missing.exception), copy.ticket_get("1"), copy.named_held(ids)

        self.check_recorded_tickets(seed, ("restore-checkpoint",), restore, proves=("decide-reservation-overlap",))

    def test_publication(self) -> None:
        seed, rule, base = self.removed_ticket()
        for path in self.sources[:2]:
            self.record(rule, path, base, ticket="1")
        path = self.sources[0]
        self.write(path, "pub fn changed() {}\n")
        checkpoint = self.commit("Change the first file")
        branch = "refs/heads/main"
        publication = style_ledger.PendingPublication("1", branch, base, checkpoint, (path,), str(self.root), "7")

        def publish(copy: style_ledger.Ledger) -> object:
            ticket = copy.ticket_get("1")
            plan = copy.open_ticket_reservation(ticket)
            copy.prepare_publication("1", publication, ticket, plan)
            with self.assertRaisesRegex(style_ledger.LedgerError, "publication is pending") as duplicate:
                copy.prepare_publication("1", publication, ticket, plan)
            copy.ticket_checkpoint("1", checkpoint, str(self.root), "7")
            with self.assertRaisesRegex(style_ledger.LedgerError, "publication is pending") as pending:
                _ = copy.ticket_merge("1")
            return copy.pending_publication(branch), str(duplicate.exception), str(pending.exception)

        self.check_recorded_tickets(seed, ("prepare-publication", "checkpoint"), publish,
                                    proves=("decide-checkpoint/base", "decide-reservation-publication",
                                            "decide-reservation-plan/update"))

    def test_checkpoint_and_merge(self) -> None:
        seed, rule, base = self.removed_ticket()
        for path in self.sources[:2]:
            self.record(rule, path, base, ticket="1")
        self.write(self.sources[0], "pub fn changed() {}\n")
        checkpoint = self.commit("Change the first file")

        def checkpoint_ticket(copy: style_ledger.Ledger) -> object:
            ticket = copy.ticket_get("1")
            before = copy.latest_ticket_judgments("1")
            binding = copy.binding_carry_forward(ticket, checkpoint)
            empty = copy.checkpoint_restamps(ticket, base)
            carry = copy.checkpoint_restamps(ticket, checkpoint)
            assert isinstance(carry, style_ledger.CheckpointRestamps)
            copy.ticket_checkpoint("1", checkpoint)
            copy.ticket_checkpoint("1", checkpoint)
            saved = copy.ticket_get("1")
            merged = copy.ticket_merge("1")
            return before, binding, empty, carry.carried, saved, merged, copy.latest_ticket_judgments("1")

        self.check_recorded_tickets(seed, ("checkpoint", "merge"), checkpoint_ticket,
                                    proves=("decide-checkpoint/arrived",
                                            "decide-checkpoint/binding_start", "decide-checkpoint/latest",
                                            "decide-checkpoint/missing", "decide-checkpoint/probe",
                                            "decide-checkpoint/publication", "decide-checkpoint/removals",
                                            "decide-checkpoint/require", "decide-history/carry",
                                            "decide-history/gaps", "decide-history/merge_branch",
                                            "decide-history/progress", "decide-history/restamp",
                                            "decide-reservation-at-tip", "decide-reservation-open"),
                                    other_writer=True)

    def test_missing_judgments(self) -> None:
        seed, _, tip = self.removed_ticket()

        def gaps(copy: style_ledger.Ledger) -> object:
            missing = copy.unjudged_ticket_cells("1", tip, lambda path: True)
            with self.assertRaises(style_ledger.LedgerError) as refused:
                copy.ticket_checkpoint("1", tip)
            return missing, str(refused.exception), copy.latest_ticket_judgments("1")

        def compare() -> None:
            self.check_recorded_tickets(seed, (), gaps, read_only=True,
                                        proves=("decide-checkpoint/missing", "decide-history/gaps"))

        compare()
        _reject_decision_change(self, compare, "checkpoint", [], "missing")
        _reject_decision_change(self, compare, "history", [], "gaps")

    def test_record(self) -> None:
        seed, rule, tip = self.removed_ticket()
        kept, removed = self.sources[:2]
        (self.repo / removed).unlink()
        deleting = self.commit("Delete the second file")
        blob = self.blob(rule)

        def record(copy: style_ledger.Ledger) -> object:
            with self.assertRaises(style_ledger.LedgerError) as outside:
                self.record_removed(copy, rule, "elsewhere.rs", deleting)
            copy.record(rule, kept, tip, blob, "clean", ticket="1", worker="judge",
                        input_scope=style_ledger.DeclaredInputScope.RULE)
            self.record_removed(copy, rule, removed, deleting)
            return str(outside.exception), copy.latest_ticket_judgments("1"), self.cell_rows(copy, removed)

        def compare() -> None:
            self.check_recorded_tickets(seed, ("generation", "record") * 2, record,
                                        proves=("decide-record-begin", "decide-record-cell", "decide-record-conflicts",
                                                "decide-record-deletion-scope", "decide-record-generation",
                                                "decide-record-inputs", "decide-record-listed", "decide-record-lock",
                                                "decide-record-paths", "decide-record-source"))

        compare()
        _reject_decision_change(self, compare, "record-generation", 99)

    def _write_before_the_lock(self, copy: style_ledger.Ledger, method: str, change: str) -> AbstractContextManager[mock.MagicMock]:
        """Let another session write once, after the named step has read and before the write lock."""
        step = cast(Callable[..., object], getattr(copy, method))
        written = False

        def read_then_change(*args: object, **options: object) -> object:
            nonlocal written
            result = step(*args, **options)
            if not written and not cast(sqlite3.Connection, getattr(copy, "_connection")).in_transaction:
                with closing(sqlite3.connect(copy.database)) as peer, peer:
                    _ = peer.execute(change)
                    _ = peer.execute("UPDATE ledger_revision SET revision=revision+1")
                written = True
            return result

        return mock.patch.object(copy, method, side_effect=read_then_change)

    def test_record_beside_another_writer(self) -> None:
        seed, rule, tip = self.removed_ticket()
        kept, removed = self.sources[:2]
        (self.repo / removed).unlink()
        deleting = self.commit("Delete the second file")
        blob = self.blob(rule)

        def record(copy: style_ledger.Ledger) -> object:
            change = "UPDATE sync SET synced_at=synced_at || '+'"
            with self._write_before_the_lock(copy, "_tip", change):
                copy.record(rule, kept, tip, blob, "clean", ticket="1", worker="judge",
                            input_scope=style_ledger.DeclaredInputScope.RULE)
            with self._write_before_the_lock(copy, "_tip", change):
                self.record_removed(copy, rule, removed, deleting)
            with closing(sqlite3.connect(copy.database)) as db:
                self.assertTrue(cast(tuple[str], db.execute("SELECT synced_at FROM sync").fetchone())[0].endswith("++"))
            return [(item.rule, item.path, item.commit, item.verdict) for item in copy.latest_ticket_judgments("1")]

        def rows(copy: style_ledger.Ledger) -> object:
            result = record(copy)
            with closing(sqlite3.connect(copy.database)) as peer, peer:
                _ = peer.execute("UPDATE sync SET synced_at=''")
            return result

        self.check_recorded_tickets(seed, ("generation", "record") * 2, rows, proves=("decide-record-lock",))

    def test_lint_beside_another_writer(self) -> None:
        _ = self.rule("locked", "tier: A\nmechanism: clippy\n")
        self.set_tip(self.initial_tip)

        def lint(copy: style_ledger.Ledger) -> object:
            read = _rule_request.read

            def read_then_change(operation: str, **inputs: object) -> dict[str, object]:
                reply = read(operation, **inputs)
                with closing(sqlite3.connect(copy.database)) as peer, peer:
                    _ = peer.execute("UPDATE ledger_revision SET revision=revision+1")
                return reply

            with mock.patch.object(_rule_request, "read", side_effect=read_then_change):
                copy.lint_record(self.initial_tip, "clippy", True, {self.sources[0]: 1})
            with closing(sqlite3.connect(copy.database)) as db:
                return db.execute("SELECT tip,tree,tool,config_hash,passed,diagnostics_json,rule_blobs_json FROM lint_runs").fetchall()

        self.check_recorded_tickets(self.ledger(), ("lint",), lint, proves=("lint",))

    def test_sync_beside_another_writer(self) -> None:
        seed, _, _, _, checkpoint = self.checkpointed_decision_ticket()
        with closing(sqlite3.connect(seed.database)) as db:
            plan = cast(dict[str, object], json.loads(cast(tuple[str], db.execute(
                "SELECT plan FROM ticket_reservations WHERE ticket='1'").fetchone())[0]))
        self.write("docs/later.md", "The file names LaterName.\n")
        tip = self.commit("Name the later item")
        self.assertNotEqual(tip, checkpoint)
        plan["names"] = ["LaterName"]
        change = "UPDATE ticket_reservations SET plan='" + json.dumps(plan).replace("'", "''") + "' WHERE ticket='1'"

        def sync(copy: style_ledger.Ledger) -> object:
            with self._write_before_the_lock(copy, "_refresh_sites", change) as reads:
                copy.set_tip(tip, "main")
                self.assertEqual(reads.call_count, 1)
            with closing(sqlite3.connect(copy.database)) as db:
                saved = cast(tuple[str], db.execute("SELECT plan FROM ticket_reservations WHERE ticket='1'").fetchone())[0]
            # The lock reads the plan of the other session, so the new reference is part of the reservation.
            self.assertIn("docs/later.md", saved)
            return copy.synced_commit(), copy.open_ticket_reservation(copy.ticket_get("1"))

        self.check_recorded_tickets(seed, ("set-tip", "reservation"), sync, proves=("decide-sync",))

    def test_listing_beside_another_writer(self) -> None:
        rule = self.rule("listed", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
                         + "  kind: regex\n  pattern: value\n  surface: partial\n  uncovered: other names\n")
        seed = self.ledger()

        def sites(copy: style_ledger.Ledger) -> object:
            with self._write_before_the_lock(copy, "_rust_listed_sites", "DELETE FROM sync") as reads:
                copy.set_tip(self.initial_tip, "main")
                self.assertEqual(reads.call_count, 1)
            return listed_sites(copy, rule)

        self.check_recorded_tickets(seed, ("listed-sites", "set-tip"), sites, proves=("decide-listing",))

    def test_correction(self) -> None:
        rule = self.rule("correct")
        path = self.sources[0]
        seed = self.ledger()
        seed.set_tip(self.initial_tip, "main")
        seed.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        seed.ticket_assign("1", "main")
        _ = seed.ticket_base("1")
        seed.record(rule, path, self.initial_tip, self.blob(rule), "clean", ticket="1", worker="judge")
        finding = seed.hold(rule, path, 1, "pub fn value() -> u32 { 1 }", "restructure", "before", "after",
                            self.blob(rule), "1")
        seed.file_held(finding.finding_id, self.root / "decision.md")
        seed.ticket_checkpoint("1", self.initial_tip)
        _ = seed.ticket_merge("1")

        def correct(copy: style_ledger.Ledger) -> object:
            before = latest_held(copy)
            with self.assertRaises(style_ledger.LedgerError) as missing:
                _ = copy.correct_clean_to_held("1", rule, "missing.rs")
            changed = copy.correct_clean_to_held("1", rule, path)
            return before, str(missing.exception), changed, latest_held(copy)

        self.check_recorded_tickets(seed, ("correct",), correct,
                                    proves=("decide-record-correctable",))

    def test_listing(self) -> None:
        rule = self.rule("listed", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
                         + "  kind: regex\n  pattern: value\n  surface: partial\n  uncovered: other names\n")
        seed = self.ledger()

        def sites(copy: style_ledger.Ledger) -> object:
            copy.set_tip(self.initial_tip)
            with copy.selection_write():
                return listed_sites(copy, rule), listed_sites(copy, rule, "absent")

        def compare() -> None:
            self.check_recorded_tickets(seed, ("listed-sites", "set-tip"), sites,
                                        proves=("decide-listing", "decide-record-listing"))

        compare()
        _reject_decision_change(self, compare, "listing", "legacy")

    def test_status_parts(self) -> None:
        partial = self.rule("partial", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
                            + "  kind: regex\n  pattern: value\n  surface: partial\n  uncovered: other names\n")
        part = partial + "#uncovered"
        read = self.rule("read")
        lint = self.rule("lint", "tier: A\nmechanism: clippy\n")
        manifest = self.rule("manifest", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        legacy = self.rule("legacy", "mechanism: llm\n")
        self.set_tip(self.initial_tip)
        _ = self.hold_finding(part, 1)
        for path in self.sources:
            self.record(part, path, self.initial_tip, "held" if path == self.sources[0] else "clean")
        self.record(read, self.sources[0], self.initial_tip)
        self.write(self.sources[1], "pub fn later() {}\n")
        self.set_tip(self.commit("Change a judged file"))
        seed = self.ledger()
        counts: list[tuple[tuple[int, int, int], ...]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            def answers() -> object:
                replies: list[object] = []
                for rule in (None, partial, part, read, lint, manifest, legacy, read + "#uncovered", "global:rust/absent.md"):
                    for scope in (style_ledger.WholeRepository(), style_ledger.CrateCoverage("crates/alpha"),
                                  style_ledger.CrateCoverage("absent")):
                        for as_json in (False, True):
                            output = io.StringIO()
                            refusal = ""
                            with redirect_stdout(output):
                                try:
                                    copy.status(rule, scope, as_json)
                                except style_ledger.LedgerError as error:
                                    refusal = str(error)
                            replies.append((rule, scope, as_json, output.getvalue(), refusal))
                return replies

            copy.tip_done(self.initial_tip)
            outside = answers()
            with copy.selection_write(), copy.selection_effect():
                self.assertEqual(answers(), outside)
            count = cast(Callable[[style_ledger.CoverageScope, str], tuple[style_ledger.RuleCounts, ...]],
                         getattr(copy, "_rule_counts"))
            counts.append(tuple((row.current, row.stale, row.open)
                                for rule in (partial, part) for row in count(style_ledger.WholeRepository(), rule)
                                if row.rule_id == partial))
            return outside

        self.check_recorded_tickets(seed, ("tip-done",), exercise,
                                    proves=("decide-coverage/counts", "decide-coverage/history"))
        self.assertEqual(counts, [((3, 1, 3), (3, 1, 0))])

    def test_unreadable_commit(self) -> None:
        """A Git object that nobody can read is a failed check, never a refusal."""
        rule = self.rule("modules", "tier: C\nfamily: modules\ninput_scope: crate\n")
        # The template objects are in one pack. This commit gives the test an object file that it can hide.
        self.write(self.sources[0], "pub fn earlier() {}\n")
        self.initial_tip = self.commit("Write the file to judge")
        self.set_tip(self.initial_tip)
        self.record(rule, self.sources[0], self.initial_tip)
        self.write(self.sources[0], "pub fn later() {}\n")
        self.set_tip(self.commit("Change the judged file"))
        finding, _ = self.file_rename_finding()
        blob = self.git("rev-parse", f"{self.initial_tip}:{self.sources[0]}")
        stored = self.repo / ".git/objects" / blob[:2] / blob[2:]

        def exercise(copy: style_ledger.Ledger) -> object:
            copy.tip_done(self.initial_tip)
            with self.assertRaises(style_ledger.CheckCouldNotRun):
                _ = copy.applied_check(finding, "0" * 40)
            with self.assertRaises(style_ledger.CheckCouldNotRun):
                _ = copy.proposal_applied_check(finding, "0" * 40)
            hidden = stored.rename(stored.with_suffix(".hidden"))
            try:
                with self.assertRaises(style_ledger.CheckCouldNotRun):
                    copy.status(rule, style_ledger.WholeRepository(), True)
            finally:
                _ = hidden.rename(stored)
            return None

        self.check_recorded_tickets(self.ledger(), ("tip-done",), exercise, proves=("tip-done",))

    def test_read_commands(self) -> None:
        self.write("tools/check.rs", "pub fn check() {}\n")
        self.initial_tip = self.commit("Add a file outside each member")
        seed, rule, _, ids, checkpoint = self.checkpointed_decision_ticket()
        manifest = self.rule("manifest", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        owner = ticket_owner_id("names")
        seed.record(rule, self.sources[2], checkpoint, self.blob(rule), "clean", ticket="outside", worker="test",
                    input_scope=style_ledger.DeclaredInputScope.RULE)
        seed.ticket_add("2", owner, "read", "names", "crates/beta", [self.sources[3]], [rule])
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET base=? WHERE id='1'", (self.initial_tip,))
        seed.ticket_assign("2", "main")
        seed.ticket_add("3", owner, "read", "names", "crates/beta", [self.sources[2]], [rule])
        _ = seed.hold(rule, self.sources[3], 1, "unfiled", "restructure", "before", "after", self.blob(rule), "outside")
        withdrawn = seed.hold(rule, self.sources[3], 2, "withdrawn", "restructure", "before", "after", self.blob(rule), "outside")
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE held_findings SET state='withdrawn',declaration_gone_at=? WHERE finding_id=?",
                           (checkpoint, withdrawn.finding_id))
        built: list[tuple[str, ...]] = []

        def exercise(copy: style_ledger.Ledger) -> object:
            def answer(read: Callable[[], object]) -> object:
                try:
                    return read()
                except style_ledger.LedgerError as error:
                    return type(error).__name__, str(error)

            def printed(*arguments: str) -> tuple[int, str, str]:
                result = self.cli(*arguments, success=False)
                return result.returncode, result.stdout, result.stderr

            def answers() -> tuple[object, ...]:
                findings = copy.named_held(ids)
                commands = (
                    ("ticket", "open", "--unit", owner), ("ticket", "open", "--unit", "absent"),
                    ("tip", "seen", "--tip", self.initial_tip), ("tip", "seen", "--tip", checkpoint),
                    ("summary",), ("summary", "--json"), ("handoff", "pending"),
                    ("status", "--crate", "."), ("status", "--crate", ".", "--json"),
                    ("status", "--crate", ".", "--rule", manifest), ("status", "--crate", ".", "--rule", manifest, "--json"),
                    ("correct-clean-to-held", "--ticket", "2", "--rule", rule, "--path", self.sources[2], "--dry-run"),
                    *(("held", "list", "--state", state, "--json")
                      for state in ("unfiled", "filed", "waived", "built", "withdrawn")),
                )
                reports = tuple(answer(partial_report) for partial_report in (
                    lambda: coverage_report.render_report(copy), lambda: coverage_report.render_report(copy, rule="decision"),
                    lambda: coverage_report.render_report(copy, rule="absent"),
                    lambda: coverage_report.render_report(copy, crate="crates/alpha"),
                    lambda: coverage_report.render_report(copy, crate="beta"),
                    lambda: coverage_report.render_report(copy, crate="absent")))
                reads = tuple(answer(read) for read in (
                    lambda: copy.rust_files("."), lambda: copy.ticket_proposals("2"), lambda: copy.ticket_proposals("absent"),
                    lambda: tuple(copy.held_findings(style_ledger.HeldFindingsInState("built"))),
                    lambda: tuple(copy.proposal_applied_check(finding, commit) for finding in findings
                                  for commit in (self.initial_tip, checkpoint))))
                return tuple(printed(*command) for command in commands), reports, reads

            copy.tip_done(self.initial_tip, "own hand-off")
            built.append(tuple(finding.finding_id for finding in
                               copy.held_findings(style_ledger.HeldFindingsInState("built"))))
            location = style_ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(style_ledger, "ledger_location", return_value=location):
                outside = answers()
            with copy.selection_write():
                return outside, tuple(copy.proposal_applied_check(finding, checkpoint) for finding in copy.named_held(ids))

        def compare() -> None:
            style = coverage_report.StyleProduction("style", "main", ())
            with mock.patch.object(coverage_report, "production", return_value=style):
                self.check_recorded_tickets(seed, ("tip-done",), exercise,
                                            proves=("decide-finding-list/state",))

        seed.handoff_add(checkpoint)
        compare()
        _ = seed.ticket_merge("1")
        compare()
        self.assertEqual(built, [(), tuple(sorted(ids))])

    def test_coverage_tools(self) -> None:
        rule = self.rule("locked", "tier: A\nmechanism: clippy\n")
        self.set_tip(self.initial_tip)
        seed = self.ledger()

        def cells(copy: style_ledger.Ledger) -> object:
            with copy.selection_write(), copy.selection_effect():
                absent = tuple(copy.cells(rule))
            copy.lint_record(self.initial_tip, "clippy", True, {self.sources[0]: 1})
            with copy.selection_write(), copy.selection_effect():
                return absent, tuple(copy.cells(rule))

        def compare() -> None:
            self.check_recorded_tickets(seed, ("lint",), cells, proves=("decide-coverage/tools",))

        compare()
        _reject_decision_change(self, compare, "coverage", ["rustfmt"], "tools")

    def test_reservation_base(self) -> None:
        seed = self.ledger()
        rule = self.rule("base")
        seed.set_tip(self.initial_tip)
        seed.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha",
                        [self.sources[0]], [rule])

        def assign(copy: style_ledger.Ledger) -> object:
            with self.assertRaises(style_ledger.LedgerError) as queued:
                _ = copy.ticket_base("1")
            copy.ticket_assign("1", "main")
            base = copy.ticket_base("1")
            return str(queued.exception), base, copy.open_ticket_reservation(copy.ticket_get("1"))

        self.check_recorded_tickets(seed, ("berth-worktrees-table", "berth-save-worktree", "assign", "base", "reservation"),
                                    assign, proves=("decide-reservation-base", "decide-reservation-commits"))


@final
class PlanComparisons(StylePlanFixture, TicketResultCase):
    def test_cold_population(self) -> None:
        self.compare_population(False)

    def test_population(self) -> None:
        self.compare_population(True)

    def compare_population(self, warm: bool) -> None:
        rule = self.rule("split")
        self.sync()
        seed = self.ledger()
        definitions = {item.rule_id: item for item in rules.load_rules(self.repo)}
        base = self.base()
        busy = style_plan.BusyFiles(self.board(), frozenset())

        def split(copy: style_ledger.Ledger) -> object:
            with mock.patch.object(style_proposals, "ranked_below_unit", return_value=False):
                return style_plan.classify_split(copy, "names", self.doc, base, unit_plans.AllCrates(), busy,
                                                 definitions, style_ledger.GitReadCache(self.repo), "2026-10-28T12:00:00+00:00")

        def compare(calls: int = 2) -> None:
            if warm:
                _ = tuple(seed.cells())
            self.check_recorded_tickets(seed, ("decide-plan",) * calls, split, read_only=True,
                                        proves=("decide-plan/population", "decide-plan/classify"))

        compare()
        _reject_writer_change(self, compare, "decide-plan", [99, 0, list[tuple[str, str, str]]()])
        _ = self.approved_decision(rule, self.sources[:1], "type")
        compare(9)


def _reject_decision_change(case: TicketResultCase, compare: Callable[[], None], action: str, replacement: object,
                            operation: str = "") -> None:
    decide = cast(Callable[..., object], getattr(style_ledger, "_decision"))
    changed = False

    def alter(writer: object, name: str, *inputs: object) -> object:
        nonlocal changed
        value = decide(writer, name, *inputs)
        if name == action and value != replacement and (not operation or operation in cast(dict[str, object], inputs[-1])):
            changed = True
            return replacement
        return value

    with mock.patch.object(style_ledger, "_decision", alter), case.assertRaises(AssertionError):
        compare()
    case.assertTrue(changed)


def _reject_writer_change(case: TicketResultCase, compare: Callable[[], None], action: str, replacement: object) -> None:
    execute = cast(Callable[..., dict[str, object]], getattr(style_reader.TicketWriter, "_execute"))
    changed = False

    def alter(writer: style_reader.TicketWriter, name: str, request: object) -> dict[str, object]:
        nonlocal changed
        reply = execute(writer, name, request)
        if not changed and name == action and reply["result"] != replacement:
            changed = True
            return {"result": replacement}
        return reply

    with mock.patch.object(style_reader.TicketWriter, "_execute", alter), case.assertRaises(AssertionError):
        compare()
    case.assertTrue(changed)
