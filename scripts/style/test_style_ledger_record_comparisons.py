"""Compare the ledger decisions that select and record work."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from typing import cast, final
from unittest import mock

from scripts.production import style_units
from scripts.style import refill_facts, rules, style_ledger, style_plan, style_proposals, style_reader, unit_plans
from scripts.style.ledger_test_support import LedgerTestCase, WriterComparisonCase, ticket_owner_id
from scripts.style.style_plan_test_support import StylePlanFixture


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

        self.compare_ticket_writers(seed, ("build-change", "build-change"), build,
                                    proves=("decide-build-inputs/mark_built", "decide-build-inputs/mark_built_at_merge"))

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
            self.compare_ticket_writers(seed, (), refused, read_only=True, proves=("decide-build-inputs/mark_built",))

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

        self.compare_ticket_writers(seed, ("build-change",), rollback, read_only=True,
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

        self.compare_ticket_writers(self.ledger(), (), open_schema, read_only=True, proves=("schema",))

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
            return before, str(mismatch.exception), copy.ticket_get("1"), copy.revision() != before

        def compare() -> None:
            self.compare_ticket_writers(seed, ("recover",), recover, proves=("decide-revision", "recover"))

        compare()
        _reject_decision_change(self, compare, "revision", -1)

    def test_unit_report(self) -> None:
        seed = self.ledger()
        now = datetime.now(UTC)

        def report(copy: style_ledger.Ledger) -> object:
            return style_units.read_snapshot(copy.database, now, self.root, {})

        def compare() -> None:
            self.compare_ticket_writers(seed, ("decide-shared",), report, read_only=True,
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

        self.compare_ticket_writers(seed, ("add",), proposal,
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

        self.compare_ticket_writers(seed, ("widen",), widen,
                                    proves=("decide-reservation-approved", "decide-reservation-authorize",
                                            "decide-reservation-widened-plan"))

    def test_reservation_paths(self) -> None:
        seed, _, _, ids, _ = self.checkpointed_decision_ticket()
        seed.finding_need(ids[0], self.sources[1])

        def needs(copy: style_ledger.Ledger) -> object:
            return copy.finding_needs(ids[0]), copy.finding_needs("unknown")

        def compare() -> None:
            self.compare_ticket_writers(seed, (), needs, read_only=True, proves=("decide-reservation-finding-paths",))

        compare()
        _reject_decision_change(self, compare, "reservation-finding-paths", [])

    def test_restore(self) -> None:
        seed, _, _, ids, _ = self.withdrawn_checkpointed_ticket()

        def restore(copy: style_ledger.Ledger) -> object:
            with self.assertRaises(style_ledger.LedgerError) as missing:
                copy.ticket_restore_checkpoint("missing")
            copy.ticket_restore_checkpoint("1")
            return str(missing.exception), copy.ticket_get("1"), copy.named_held(ids)

        self.compare_ticket_writers(seed, ("restore-checkpoint",), restore, proves=("decide-reservation-overlap",))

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

        self.compare_ticket_writers(seed, ("prepare-publication", "checkpoint"), publish,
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

        self.compare_ticket_writers(seed, ("checkpoint", "merge"), checkpoint_ticket,
                                    proves=("decide-checkpoint/arrived",
                                            "decide-checkpoint/binding_start", "decide-checkpoint/latest",
                                            "decide-checkpoint/missing", "decide-checkpoint/probe",
                                            "decide-checkpoint/publication", "decide-checkpoint/removals",
                                            "decide-checkpoint/require", "decide-history/carry",
                                            "decide-history/gaps", "decide-history/merge_branch",
                                            "decide-history/progress", "decide-history/restamp",
                                            "decide-reservation-at-tip", "decide-reservation-open"))

    def test_missing_judgments(self) -> None:
        seed, _, tip = self.removed_ticket()

        def gaps(copy: style_ledger.Ledger) -> object:
            missing = copy.unjudged_ticket_cells("1", tip, lambda path: True)
            with self.assertRaises(style_ledger.LedgerError) as refused:
                copy.ticket_checkpoint("1", tip)
            return missing, str(refused.exception), copy.latest_ticket_judgments("1")

        def compare() -> None:
            self.compare_ticket_writers(seed, (), gaps, read_only=True,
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
            self.compare_ticket_writers(seed, ("generation", "record") * 2, record,
                                        proves=("decide-record-begin", "decide-record-cell", "decide-record-conflicts",
                                                "decide-record-deletion-scope", "decide-record-generation",
                                                "decide-record-inputs", "decide-record-listed", "decide-record-lock",
                                                "decide-record-paths", "decide-record-source"))

        compare()
        _reject_decision_change(self, compare, "record-generation", 99)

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
            before = copy.latest_held_judgments()
            with self.assertRaises(style_ledger.LedgerError) as missing:
                _ = copy.correct_clean_to_held("1", rule, "missing.rs")
            changed = copy.correct_clean_to_held("1", rule, path)
            return before, str(missing.exception), changed, copy.latest_held_judgments()

        self.compare_ticket_writers(seed, ("correct",), correct,
                                    proves=("decide-record-correctable", "decide-record-latest-held"))

    def test_listing(self) -> None:
        rule = self.rule("listed", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
                         + "  kind: regex\n  pattern: value\n  surface: partial\n  uncovered: other names\n")
        seed = self.ledger()

        def sites(copy: style_ledger.Ledger) -> object:
            copy.set_tip(self.initial_tip)
            with copy.selection_write():
                return copy.listed_sites(rule), copy.listed_sites(rule, "absent")

        def compare() -> None:
            self.compare_ticket_writers(seed, ("listed-sites", "set-tip"), sites,
                                        proves=("decide-listed-sites", "decide-listing", "decide-record-listing",
                                                "decide-record-site-paths"))

        compare()
        _reject_decision_change(self, compare, "listed-sites", [])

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
            self.compare_ticket_writers(seed, ("lint",), cells, coverage=True, proves=("decide-coverage/tools",))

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

        self.compare_ticket_writers(seed, ("berth-worktrees-table", "berth-save-worktree", "assign", "base", "reservation"),
                                    assign, proves=("decide-reservation-base", "decide-reservation-commits"))

    def test_ancestor(self) -> None:
        self.write(self.sources[0], "pub fn next() {}")
        tip = self.commit("Add a descendant")
        seed = self.ledger()
        seed.set_tip(tip)

        def ancestry(copy: style_ledger.Ledger) -> object:
            facts = cast(Callable[[], refill_facts.RefillFacts], getattr(copy, "_judgment_facts"))()
            ancestor = cast(Callable[[refill_facts.RefillFacts, str, str], bool], getattr(copy, "_synced_cell_ancestor"))
            with facts.connection:
                return ancestor(facts, self.initial_tip, tip), ancestor(facts, tip, self.initial_tip)

        self.compare_ticket_writers(seed, (), ancestry, read_only=True, proves=("decide-history/ancestor",))


@final
class PlanComparisons(StylePlanFixture, WriterComparisonCase):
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
            # Python saves coverage cells that a later read can compute again.
            self.compare_ticket_writers(seed, ("decide-plan",) * calls, split, read_only=True, coverage=not warm,
                                        proves=("decide-plan/population", "decide-plan/classify"))

        compare()
        _reject_writer_change(self, compare, "decide-plan", [99, 0, list[tuple[str, str, str]]()])
        _ = self.approved_decision(rule, self.sources[:1], "type")
        compare(9)


def _reject_decision_change(case: WriterComparisonCase, compare: Callable[[], None], action: str, replacement: object,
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


def _reject_writer_change(case: WriterComparisonCase, compare: Callable[[], None], action: str, replacement: object) -> None:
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
