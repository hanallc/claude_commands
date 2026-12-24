"""Compare finding decisions and saved rows on copies of the same ledger."""

import sqlite3
from collections.abc import Callable
from contextlib import closing, nullcontext
from dataclasses import replace
from unittest import mock

from scripts.style import refill_cells, refill_facts, refill_findings, rules, style_config, style_next_adapter, style_plan, style_reader

from scripts.style import style_ledger as ledger
from scripts.style.ledger_test_support import (LedgerTestCase, MOVED_FILE, PARENT, PARENT_FILE, has_ticket_extension,
                                               ticket_owner_id)


class FindingComparisons(LedgerTestCase):
    def test_build(self) -> None:
        seed, issue = self.widen_ticket()

        def read(copy: ledger.Ledger) -> object:
            return (copy.proposal_paths(), copy.proposal_findings(issue), copy.proposal_findings(self.root / "absent"),
                    copy.open_build_finding_ids(), copy.filed_build_findings("1"), copy.filed_build_findings("2"),
                    copy.structure_phase_findings(copy.ticket_get("1")))

        self.compare_ticket_writers(seed, (), read, read_only=True, proves=(
            "decide-finding-paths", "decide-finding-proposal", "decide-finding-builds", "decide-finding-build",
            "decide-finding-list/structure"), other_writer=True)

    def test_replace(self) -> None:
        rule = self.rule("replace")
        self.set_tip(self.initial_tip)
        seed = self.ledger()
        seed.ticket_add("1", ticket_owner_id("read"), "read", "names", "crates/alpha", [self.sources[0]], [rule])
        seed.ticket_assign("1", "main")
        identity = self.hold_finding(rule, 1, ticket="1")
        seed.waive_held(identity, ledger.WaiveByUnit("1"))
        self.record(rule, self.sources[0], self.initial_tip, "waived", ticket="1")

        def exercise(copy: ledger.Ledger) -> object:
            def lists() -> object:
                return (copy.held_findings(ledger.AllHeldFindings()),
                        copy.held_findings(ledger.UnfiledFindingsFromOpenTickets()),
                        copy.held_findings(ledger.HeldFindingsInState("waived")))

            with copy.finding_reads():
                before = lists()
                replaced = copy.replace_held(identity, "correct")
                after = lists()
            opened = lists()
            denied = self.refusal(lambda: copy.replace_held(identity, "different"))
            copy.file_held(identity, self.root / "issue.md")
            return before, replaced, after, opened, denied, lists(), copy.named_held((identity,))

        self.compare_ticket_writers(seed, ("replace-held", "file-held"), exercise, proves=(
            "replace-held", "decide-finding-replace", "decide-finding-restore-cells", "decide-finding-row",
            "decide-finding-list/all", "decide-finding-list/state", "decide-finding-list/open",
            "decide-finding-indices/state", "decide-finding-indices/open", "file-held", "decide-finding-file"))

    def test_anchor(self) -> None:
        seed, rule, finding = self.site_fixture()
        outside = seed.hold(rule, self.sources[1], 1, "value", "rename", "value", "other", self.blob(rule), "outside")

        def read(copy: ledger.Ledger) -> object:
            return tuple((copy.judged_commit(item), copy.finding_anchor(item), copy.newest_held_judgment(rule, item.path))
                         for item in (finding, outside))

        self.compare_ticket_writers(seed, (), read, read_only=True, proves=(
            "decide-finding-anchor/judgment", "decide-finding-anchor/proof", "decide-finding-origin", "decide-finding-newest"))

    def test_move(self) -> None:
        _, source, ids = self.decision_findings()
        decision = self.root / "qualified.md"
        duplicate = ledger.BareDuplicate(ids[1], ids[0], decision)

        def exercise(copy: ledger.Ledger) -> object:
            for _ in range(2):
                copy.move_issue_findings(source, {ids[0]: decision})
                copy.withdraw_duplicates((duplicate,))
            return copy.moved_findings(source), copy.named_held(ids)

        self.compare_ticket_writers(self.ledger(), ("move-issue", "duplicate"), exercise, proves=(
            "decide-finding-move", "decide-finding-duplicate"))

    def test_restore(self) -> None:
        rule = self.rule("restore")
        self.set_tip(self.initial_tip)
        identity = self.hold_finding(rule, 1)
        self.record(rule, self.sources[0], self.initial_tip, "held")

        def exercise(copy: ledger.Ledger) -> object:
            for _ in range(2):
                copy.waive_held(identity, ledger.WaiveByUnit("36001"))
            person = ledger.WaiveUndoneBy("sam")
            restored = copy.unwaive_held((identity,), person)
            return restored, copy.latest_held_judgments(), self.refusal(lambda: copy.unwaive_held((identity,), person))

        self.compare_ticket_writers(self.ledger(), ("waive-held", "unwaive-held"), exercise, proves=(
            "waive-held", "unwaive-held", "decide-finding-waive", "decide-finding-restore-check"))

    def test_decline(self) -> None:
        self.set_tip(self.initial_tip)
        seed = self.ledger()
        rule = self.rule("cells")
        ids = tuple(seed.hold(rule, path, 1, "site", "rename", "old", "new", self.blob(rule), "outside").finding_id
                    for path in self.sources[:2])
        for path in self.sources[:2]:
            self.record(rule, path, self.initial_tip, "held")

        def exercise(copy: ledger.Ledger) -> object:
            return tuple(copy.decline_findings(ids, "Keep both", ledger.WaiveByPerson("ana")) for _ in range(2))

        self.compare_ticket_writers(seed, ("waive-held", "waive-held"), exercise, proves=(
            "decide-finding-actor", "decide-finding-decline", "decide-finding-list/reservation", "decide-finding-decline-cells"), other_writer=True)

    def test_fold(self) -> None:
        rule = self.rule("fold", "tier: D\nfamily: modules\ninput_scope: file\n")
        path = "crates/alpha/src/widget_tests.rs"
        self.write(self.sources[0], "#[cfg(test)] mod widget_tests;\n")
        self.write(path, "fn sample() {}\n")
        _ = self.commit("Declare the sibling module")

        def exercise(copy: ledger.Ledger) -> object:
            def hold() -> ledger.HeldFinding:
                return copy.hold(rule, path, 1, "fn sample() {}", "restructure", "Separate item.",
                                 f"Move sample into {self.sources[0]}.", self.blob(rule), "outside")

            with copy.rules_from_checkout(self.repo):
                first = hold()
            repeated = hold()
            copy.file_held(first.finding_id, self.root / "issue.md")
            denied = self.refusal(lambda: copy.file_held(first.finding_id, self.root / "other.md"))
            return first, repeated, denied, copy.fold_test_files()

        self.compare_ticket_writers(self.ledger(), ("hold", "fold", "hold", "file-held"), exercise, proves=(
            "hold", "fold", "decide-finding-site", "decide-finding-hold", "decide-finding-fold",
            "decide-finding-destination", "decide-finding-moves", "decide-finding-retained"))

    def test_unfold(self) -> None:
        rule = self.rule("fold", "tier: D\nfamily: modules\ninput_scope: file\n")
        path = "crates/alpha/src/widget_tests.rs"
        self.write(self.sources[0], "#[cfg(test)] mod widget_tests;\n")
        self.write(path, "fn sample() {}\n")
        _ = self.commit("Declare the sibling module")
        seed = self.ledger()
        original = seed.hold(rule, path, 1, "fn sample() {}", "restructure", "Separate item.",
                             f"Move sample into {self.sources[0]}.", self.blob(rule), "outside")
        # An old fold included an item that belongs in a separate file.
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE held_findings SET after=? WHERE finding_id=?",
                           ("Split the module into two files.", original.finding_id))

        def exercise(copy: ledger.Ledger) -> object:
            return copy.unfold_test_files(), copy.unfold_test_files(), copy.named_held((original.finding_id,))

        self.compare_ticket_writers(seed, ("unfold",), exercise, proves=("unfold", "decide-finding-unfold"))

    def test_inventory(self) -> None:
        _ = self.rule("listed", "tier: B\nfamily: names\ninput_scope: file\npre_filter: value\n")
        _ = self.rule("legacy", "mechanism: llm\n")
        self.write("rustfmt.toml", 'ignore = ["crates/alpha/src/other.rs"]\n')
        tip = self.commit("Ignore generated files")

        def exercise(copy: ledger.Ledger) -> object:
            self.forget_tips()
            tree = ledger.GitReadCache(self.repo).tip(tip)
            copy.set_tip(tip, "main")
            return (tree.rust_files, tree.crate_dirs, tree.crate(self.sources[0]), tree.crate("outside"),
                    copy.rust_files("crates/alpha"), copy.rust_files("absent"), copy.unclassified_rules())

        self.compare_ticket_writers(self.ledger(), ("listed-sites", "set-tip"), exercise, proves=(
            "decide-rule-tree-inputs", "decide-rule-tree-members", "decide-rule-tree-files", "decide-rule-tree-owner",
            "decide-rule-tree-owners", "decide-rule-tree-ignore", "decide-rule-tree-crate", "decide-rule-unclassified", "decide-rule-checkout"))

    def test_candidates(self) -> None:
        rule = self.rule("listed", "tier: B\nfamily: names\ninput_scope: file\npre_filter: value\n")

        def exercise(copy: ledger.Ledger) -> object:
            copy.set_tip(self.initial_tip, "main")
            first = copy.listed_sites(rule)
            with closing(ledger.Ledger(self.repo, copy.database)) as reopened:
                reopened.set_tip(self.initial_tip, "main")
                return first, reopened.listed_sites(rule), reopened.listed_sites(rule, "absent")

        self.compare_ticket_writers(self.ledger(), ("listed-sites", "set-tip") * 2, exercise, proves=(
            "lookup-tree", "save-tree", "lookup-sources", "lookup-fact", "save-fact", "lookup-partition", "save-partition", "save-membership"))

    def test_cells(self) -> None:
        rule = self.rule("refill")
        self.set_tip(self.initial_tip)
        self.record(rule, self.sources[0], self.initial_tip)

        def exercise(copy: ledger.Ledger) -> object:
            copy.tip_done(self.initial_tip)
            location = ledger.LedgerLocation(self.repo, copy.database)
            with mock.patch.object(ledger, "ledger_location", return_value=location):
                for outcome in ("ready", "waiting"):
                    ledger.record_refill(self.repo, "names", outcome)
            return tuple((tuple(copy.cells()), copy.line_counts(self.initial_tip, self.sources)) for _ in range(2))

        self.compare_ticket_writers(self.ledger(), ("tip-done", "save-result", "save-result"), exercise, coverage=True, proves=(
            "save-result", "lookup-counts", "save-counts"))

    def test_names(self) -> None:
        seed, _, _, _, tip = self.checkpointed_decision_ticket()

        def read(copy: ledger.Ledger) -> object:
            with copy.selection_write(), copy.selection_effect():
                matches = tuple(copy.files_naming(tip, name, specs) for name in ("New", "absent", "New")
                                for specs in (("*.rs",), ("*.rs", "*.md"), ("*.md",)))
            plan = copy.reservation_plan(copy.ticket_get("1"), self.initial_tip, frozenset((self.initial_tip, tip)))
            return matches, plan, copy.footprint_roots((tip,)), copy.footprint_roots(())

        self.compare_ticket_writers(seed, (), read, read_only=True, proves=("decide-search-plan", "decide-search-roots",
            "decide-search-domain", "decide-search-matches", "decide-search-paths"))

    def test_footprint(self) -> None:
        seed, _, held = self.site_fixture(source="fn work() {}\n", line=1, before="work")
        finding = replace(held, before="crate::work", after="crate::task")
        tip = self.commit_tip(seed, {"docs/reference.md": "crate::work\n"})
        seed.finding_need(finding.finding_id, self.sources[2])

        def exercise(copy: ledger.Ledger) -> object:
            copy.tip_done(tip)

            def paths() -> tuple[str, ...]:
                edits = style_plan.EditedFiles(self.repo, copy, style_plan.NoUnitBranch())
                edits.prepare((finding,))
                return edits.of(finding)

            return paths(), paths()

        self.compare_ticket_writers(seed, ("tip-done",), exercise, proves=("lookup-footprint", "save-footprint",
            "lookup-footprint-valid", "lookup-footprint-dependencies", "lookup-footprint-edges",
            "lookup-footprint-paths", "decide-search-identity", "decide-search-maintain", "lookup-input", "save-input"))

    def test_follow(self) -> None:
        seed = self.ledger()
        _ = self.commit_tip(seed, {PARENT_FILE: PARENT})
        _, (identity,) = self.judge_parent(seed, ((2, "old: u32,"),))
        _ = self.commit_tip(seed, {PARENT_FILE: None, MOVED_FILE: PARENT})

        def exercise(copy: ledger.Ledger) -> object:
            before = copy.named_held((identity,))
            moved = self.follow_approved(copy, [identity])
            after = copy.named_held((identity,))
            return before, moved, after, self.follow_approved(copy, [identity])

        self.compare_ticket_writers(seed, ("follow",), exercise, proves=("follow", "decide-follow-effects"))

    def test_active_follow(self) -> None:
        seed = self.ledger()
        base = self.commit_tip(seed, {PARENT_FILE: PARENT})
        seed.set_tip(base, "main")
        rule, (identity,) = self.judge_parent(seed, ((2, "old: u32,"),))
        seed.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [PARENT_FILE],
                        [rule], proposal=str(self.root / "decision.md"), finding_ids=(identity,))
        seed.ticket_assign("1", "main")
        _ = self.commit_tip(seed, {PARENT_FILE: "// New line.\n" + PARENT})

        def exercise(copy: ledger.Ledger) -> object:
            before = copy.open_ticket_reservation(copy.ticket_get("1"))
            moved = self.follow_approved(copy, [identity])
            return before, moved, copy.open_ticket_reservation(copy.ticket_get("1"))

        self.compare_ticket_writers(seed, ("follow", "reservation"), exercise, proves=("decide-follow-reservations",))

    def test_marks(self) -> None:
        seed, _, _, ids, _ = self.checkpointed_decision_ticket()
        _ = seed.ticket_merge("1")

        def exercise(copy: ledger.Ledger) -> object:
            person = ledger.ReadByPerson("ana")
            copy.record_person_applied({ids[0]: person})
            marked = copy.named_held(ids)
            readers = {ids[0]: ledger.NotReadByPerson(), ids[1]: person}
            copy.return_to_filed(readers)
            return marked, copy.named_held(ids), self.refusal(lambda: copy.return_to_filed(readers))

        self.compare_ticket_writers(seed, ("build-change",) * 2, exercise, proves=(
            "decide-finding-marks/record_person_applied", "decide-finding-marks/return_to_filed"))

    def test_unbuilt(self) -> None:
        seed, _, _, ids, _ = self.checkpointed_decision_ticket()
        _ = seed.ticket_merge("1")
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE held_findings SET state='filed',built_at='' WHERE build_ticket='1'")

        def exercise(copy: ledger.Ledger) -> object:
            actor = ledger.ReadByPerson("ana")
            return copy.mark_unbuilt(ids, actor), self.refusal(lambda: copy.mark_unbuilt(ids, actor))

        self.compare_ticket_writers(seed, ("build-change",), exercise, proves=("decide-finding-marks/mark_unbuilt",))

    def test_withdrawal(self) -> None:
        seed, rule, finding = self.site_fixture()
        definition = next(item for item in rules.load_rules(self.repo) if item.rule_id == rule)

        def exercise(copy: ledger.Ledger) -> object:
            before = copy.judged_again_without(finding, definition)
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute('INSERT INTO judgments(rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,'
                               + 'verdict_detail,ticket,worker,recorded_at,generation) '
                               + 'SELECT rule,rule_blob,input_scope,input_fingerprint,path,"commit",'
                               + "'clean','','other',worker,'9',generation FROM judgments WHERE ticket='4001'")
                _ = db.execute("UPDATE judgments SET input_fingerprint='old' WHERE ticket='4001'")
                _ = db.execute("UPDATE held_findings SET state='unfiled',proposal=''")
            after = copy.judged_again_without(finding, definition)
            alone = copy.superseded_findings({rule: definition})
            with copy.selection_write():
                return before, after, alone, copy.superseded_findings({rule: definition}), copy.superseded_findings({})

        self.compare_ticket_writers(seed, (), exercise, proves=(
            "decide-proof-rows/build/superseding", "decide-withdrawal-pins", "decide-rule-scope", "decide-rule-inputs", "decide-finding-later", "decide-finding-current", "decide-withdrawal/select", "decide-withdrawal/checked"), other_writer=True)

    def test_saved_cells(self) -> None:
        def exercise(copy: ledger.Ledger) -> object:
            rust = style_config.ticket_source() is style_config.ReaderSource.RUST
            with closing(sqlite3.connect(copy.database)) as db:
                if rust:
                    _ = style_reader.TicketWriter(db)
                facts = refill_facts.RefillFacts(db, "store", "catalog", rust=rust)

                def scan(paths: tuple[str, ...], *, cached: bool = False) -> object:
                    cells = refill_cells.JudgmentCells(facts, "synced")
                    answers = tuple(cells.result(
                        "rule", path, lambda _: path, lambda _: True, lambda: self.fail("Expected a saved cell") if cached else ("open", ""),
                        lambda: refill_cells.CellDependencies(()), crate="alpha", family="names", tier="C")
                                    for path in paths)
                    cells.finish(("rule",), None)
                    return answers

                first = scan(self.sources[:2])
                second = scan(self.sources[:2], cached=True)
                with db:
                    _ = db.execute("BEGIN IMMEDIATE")
                    last = scan(self.sources[:1], cached=True)
                return first, second, last, facts.source_versions()

        self.compare_ticket_writers(self.ledger(), (), exercise, read_only=True, proves=(
            "lookup-cells", "lookup-cell", "save-cell", "save-domain", "lookup-versions"))

    def test_history_refusal(self) -> None:
        rule = self.rule("history")
        self.set_tip(self.initial_tip)
        self.record(rule, self.sources[0], self.initial_tip)

        def exercise(copy: ledger.Ledger) -> object:
            with closing(sqlite3.connect(copy.database)) as db:
                with db:
                    _ = db.execute("DELETE FROM refill_cells")
                    _ = db.execute("DELETE FROM refill_cell_ancestors")
                    _ = db.execute("""
                        CREATE TRIGGER refuse_second BEFORE INSERT ON refill_cells
                        WHEN EXISTS (SELECT 1 FROM refill_cells)
                        BEGIN SELECT RAISE(ABORT, 'second history cell'); END
                    """)
                before = self.ledger_contents(copy)
                with self.assertRaisesRegex(sqlite3.Error, "second history cell") as error:
                    with copy.selection_write(), copy.selection_effect():
                        _ = tuple(copy.cells(rule))
                self.assertEqual(self.ledger_contents(copy), before)
                return str(error.exception)

        self.compare_ticket_writers(self.ledger(), (), exercise, read_only=True, proves=("save-history",))

    def test_saved_inputs(self) -> None:
        def exercise(copy: ledger.Ledger) -> object:
            rust = style_config.ticket_source() is style_config.ReaderSource.RUST
            with closing(sqlite3.connect(copy.database)) as db:
                if rust:
                    _ = style_reader.TicketWriter(db)
                facts = refill_facts.RefillFacts(db, "store", "catalog", rust=rust)
                with db:
                    _ = db.execute("UPDATE refill_tables SET version=version+1")

                def read() -> object:
                    return (facts.fact("blob", "source_text"), facts.input_fact("scope", ("blob",), 1),
                            tuple(db.execute("SELECT * FROM refill_tables ORDER BY source_table")))

                before = read()
                with facts.publication():
                    facts.store_fact("blob", "source_text", "", "first")
                    facts.store_input("scope", ("blob",), 1, "first")
                    facts.observe_sources()
                first = read()
                with facts.publication():
                    facts.store_fact("blob", "source_text", "", "second")
                    facts.store_input("scope", ("blob",), 1, "second")
                    facts.observe_sources()
                self.assertNotEqual(before, first)
                self.assertEqual(first, read())
                return before, first

        self.compare_ticket_writers(self.ledger(), (), exercise, read_only=True, proves=(
            "save-fact", "save-input", "save-versions", "lookup-fact", "lookup-input"))

    def test_locked(self) -> None:
        rule = self.rule("locked")
        lint = self.rule("lint", "tier: A\nmechanism: clippy\n")
        self.set_tip(self.initial_tip)
        self.record(rule, self.sources[0], self.initial_tip)

        def exercise(copy: ledger.Ledger) -> object:
            copy.lint_record(self.initial_tip, "clippy", True, {self.sources[0]: 1})
            with copy.selection_write():
                answers = tuple((tuple(copy.cells(rule)), tuple(copy.cells(lint))) for _ in range(2))
            with closing(sqlite3.connect(copy.database)) as db:
                saved = tuple(db.execute(
                    "SELECT rule,path,view,state,verdict,dirty_version,crate,family,tier FROM refill_cells ORDER BY rule,path"))
                self.assertTrue(saved)
                return answers, saved

        self.compare_ticket_writers(self.ledger(), ("lint",), exercise, coverage=True, proves=(
            "lookup-lint", "save-lint", "save-history", "save-versions"))

    def test_site(self) -> None:
        seed, finding, _, tip = self.site_with_comment_checkpoint()

        def read(copy: ledger.Ledger) -> object:
            with copy.selection_write(), copy.selection_effect():
                return copy.finding_site(finding, tip), copy.finding_site(replace(finding, text="stale"), tip)

        self.compare_ticket_writers(seed, (), read, read_only=True, proves=(
            "decide-search-follow",))

    def test_site_after_an_owner_change(self) -> None:
        if not has_ticket_extension():
            self.skipTest("requires the ticket extension beside the reader")
        seed, _, finding = self.site_fixture()
        body = "    let old = 791;\n"
        for number, source in enumerate((
                "fn renamed() {\n" + body + "}\n",
                "fn work() {\n" + body + body + "}\n",
                "fn work() {\n    let old =\n        791;\n}\n",
                "fn work() {}\nfn moved() {\n" + body + "}\n")):
            tip = self.commit_tip(seed, {PARENT_FILE: source})
            answers: list[ledger.SiteEvidence] = []
            for reader in (style_config.ReaderSource.PYTHON, style_config.ReaderSource.RUST):
                database = self.root / f"site-{number}-{reader.value}.sqlite"
                with closing(sqlite3.connect(seed.database)) as original, closing(sqlite3.connect(database)) as copy:
                    original.backup(copy)
                with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.PYTHON),
                      mock.patch.object(style_config, "finding_source", return_value=reader),
                      mock.patch.object(style_config, "reader_protocol", return_value=1),
                      closing(ledger.Ledger(self.repo, database)) as read):
                    answers.append(read.finding_site(finding, tip))
            with self.subTest(source=source):
                self.assertEqual(answers[0], answers[1])
                if number == 0:
                    self.assertIsInstance(answers[0], ledger.UnchangedSite)

    def test_correction(self) -> None:
        rule = self.rule("correction")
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

        def exercise(copy: ledger.Ledger) -> object:
            preview = copy.correct_clean_to_held("1", rule, path, mode=ledger.HeldCellCorrectionMode.PREVIEW)
            return preview, copy.correct_clean_to_held("1", rule, path), copy.correct_clean_to_held("1", rule, path)

        self.compare_ticket_writers(seed, ("correct",), exercise, proves=("decide-finding-cell",))

    def test_record(self) -> None:
        seed, rule, base = self.removed_ticket()
        path = self.sources[0]
        blob = self.blob(rule)
        _ = self.hold_finding(rule, 1, ticket="1")

        def exercise(copy: ledger.Ledger) -> object:
            def record(verdict: ledger.Verdict, pin: str) -> None:
                copy.record(rule, path, base, pin, verdict, ticket="1", worker="judge",
                            input_scope=ledger.DeclaredInputScope.RULE)

            bad = self.refusal(lambda: record("clean", "0" * 40))
            record("held", blob)
            return bad, self.refusal(lambda: record("clean", blob)), copy.latest_held_judgments()

        self.compare_ticket_writers(seed, ("generation", "record", "generation"), exercise, proves=(
            "decide-pin", "decide-rule-select", "decide-finding-live", "decide-finding-inputs"))

    def test_rename(self) -> None:
        seed, _, _, ids, tip = self.checkpointed_decision_ticket()

        def read(copy: ledger.Ledger) -> object:
            with copy.selection_write():
                finding = copy.named_held(ids)[0]
                return copy.applied_check(finding, self.initial_tip), copy.applied_check(finding, tip)

        self.compare_ticket_writers(seed, (), read, read_only=True, proves=("decide-proof-rows/rename_proofs",), other_writer=True)

    def test_share(self) -> None:
        rule = self.rule("share")
        seed = self.ledger()
        for identity, owner in (("1", "names"), ("2", "types")):
            seed.ticket_add(identity, ticket_owner_id(owner), "read", "names", ".", list(self.sources[:2]), [rule])
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET kind='proposal',state='checkpointed',base=?,branch='main',checkpoint=?",
                           (self.initial_tip, self.initial_tip))

        def exercise(copy: ledger.Ledger) -> object:
            copy.bulk_share_checkpoint(())
            denied = self.refusal(lambda: copy.bulk_share_checkpoint(("2", "missing")))
            copy.bulk_share_checkpoint(("2", "1"))
            return denied

        self.compare_ticket_writers(seed, ("share-checkpoint",), exercise, proves=("decide-proof-share",), other_writer=True)

    def test_yield(self) -> None:
        _ = self.yield_proposal((self.sources[0], "type", "u8", "u16"), (self.sources[2], "type", "u8", "u16"))

        def exercise(copy: ledger.Ledger) -> object:
            return copy.ticket_yield("7001", self.sources[2]), copy.ticket_yield("7001", self.sources[2])

        self.compare_ticket_writers(self.ledger(), ("yield-path", "reservation"), exercise, proves=(
            "decide-proof-rows/yield_path",), other_writer=True)

    def test_private_build(self) -> None:
        seed, _, _, ids, tip = self.checkpointed_decision_ticket()
        _ = seed.ticket_merge("1")
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE held_findings SET state='filed',built_at='' WHERE build_ticket='1'")

        def exercise(copy: ledger.Ledger) -> object:
            with copy.selection_write() if style_config.ticket_source() is style_config.ReaderSource.RUST else nullcontext():
                copy.mark_built(ids[0])
                first = copy.named_held(ids)
                return first, copy.recheck_merged_findings(), copy.recheck_merged_findings(), copy.named_held(ids)

        def batch(copy: ledger.Ledger) -> object:
            with copy.selection_write() if style_config.ticket_source() is style_config.ReaderSource.RUST else nullcontext():
                result = copy.mark_built_at_merge(ids, tip, ledger.NotReadByPerson())
                denied = self.refusal(lambda: copy.mark_built_at_merge(ids, tip, ledger.NotReadByPerson()))
                return result, denied

        self.compare_ticket_writers(seed, ("build-change",) * 2, exercise, proves=(
            "decide-proof-rows/build/mark_built", "decide-proof-rows/recheck_merged", "decide-finding-recheck"))
        self.compare_ticket_writers(seed, ("build-change",), batch, proves=("decide-proof-rows/build/mark_built_at_merge",))

    def test_effect(self) -> None:
        seed, _, finding = self.site_fixture()
        base = seed.synced_commit()
        source = (self.repo / PARENT_FILE).read_text()
        tip = self.commit_tip(seed, {PARENT_FILE: "// Lead comment.\n" + source})
        anchor = {"commit": base, "path": PARENT_FILE, "line": 2}

        def exercise(copy: ledger.Ledger) -> object:
            context = style_next_adapter.EffectContext(copy, self.repo)

            def apply(line: int) -> None:
                claim = {"finding_id": finding.finding_id, "anchor": {"status": "anchored", **anchor},
                         "declaration": {"status": "finding_site"},
                         "site_evidence": {"status": "unchanged", "site": {"path": PARENT_FILE, "line": line},
                                           "anchor": anchor}}
                with copy.selection_write():
                    style_next_adapter.apply_effects(context, [{"kind": "follow_declarations", "tip": tip,
                                                               "outcomes": [claim], "finding_ids": [finding.finding_id]}])

            with self.assertRaises(style_next_adapter.StaleSelection) as error:
                apply(4)
            apply(3)
            return str(error.exception), copy.named_held((finding.finding_id,))

        self.compare_ticket_writers(seed, ("follow",), exercise, proves=("decide-follow-candidates", "decide-follow-proof"))

    def test_schema(self) -> None:
        def read(copy: ledger.Ledger) -> object:
            def version() -> int:
                with closing(ledger.Ledger(self.repo, copy.database, access=ledger.LedgerAccess.READ_ONLY)) as reader:
                    return reader.revision()

            current = version()
            with closing(sqlite3.connect(copy.database)) as db:
                with db:
                    _ = db.execute("UPDATE schema_version SET version=999")
                try:
                    return current, self.refusal(version)
                finally:
                    with db:
                        _ = db.execute("UPDATE schema_version SET version=?", (max(ledger.MIGRATIONS),))

        self.compare_ticket_writers(self.ledger(), (), read, read_only=True, proves=("decide-rule-schema",))

    def test_modules(self) -> None:
        seed, rule, finding = self.site_fixture(family="modules")
        definition = next(item for item in rules.load_rules(self.repo) if item.rule_id == rule)
        text = (self.repo / finding.path).read_text()
        comment = self.commit_tip(seed, {finding.path: "// Leading comment\n" + text})
        code = self.commit_tip(seed, {finding.path: text.replace("791", "792")})

        def read(copy: ledger.Ledger) -> object:
            cache = ledger.GitReadCache(self.repo)
            held = copy.newest_held_judgment(rule, finding.path)
            assert isinstance(held, ledger.NewestHeldJudgment)
            missing = replace(held, inputs=replace(held.inputs, commit="f" * 40))
            return tuple(copy.decline_outcome(judgment, finding.path, definition, cache.tip(tip), [finding], False)
                         for judgment, tip in ((held, comment), (held, code), (missing, code)))

        self.compare_ticket_writers(seed, (), read, read_only=True, proves=("decide-rule-changes", "decide-rule-code", "decide-rule-missing"))

    def test_membership(self) -> None:
        rule = self.rule("membership", "tier: B\nfamily: names\ninput_scope: file\npre_filter: value\n")
        extra = ledger.ListedSite(rule, self.sources[0], "crates/alpha", 77, "extra")

        def exercise(copy: ledger.Ledger) -> object:
            log = copy.database.parent / ledger.MEMBERSHIP_DIFFERENCES
            offset = len(log.read_text()) if log.exists() else 0
            with mock.patch.object(copy, "_rust_listed_sites", return_value={extra}):
                copy.set_tip(self.initial_tip)
            return log.read_text()[offset:], copy.listed_sites(rule)

        with mock.patch.object(style_config, "refill_membership", return_value=style_config.ReaderSource.RUST):
            self.compare_ticket_writers(self.ledger(), ("listed-sites", "set-tip"), exercise, proves=("lookup-membership",))

    def test_traits(self) -> None:
        traits = self.rule("traits", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
                           + "  kind: single_impl_traits\n  surface: whole\n")
        regex = self.rule("regex", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
                          + "  kind: regex\n  pattern: value\n  surface: whole\n")
        self.write(self.sources[1], "pub trait Example {}\n")
        tip = self.commit("Add a trait")

        def exercise(copy: ledger.Ledger) -> object:
            copy.set_tip(self.initial_tip)
            before = copy.listed_sites(traits), copy.listed_sites(regex)
            copy.set_tip(tip)
            return before, copy.listed_sites(traits), copy.listed_sites(regex)

        self.compare_ticket_writers(self.ledger(), ("listed-sites", "set-tip") * 2, exercise, proves=(
            "lookup-partitions", "lookup-traits", "save-traits"))

    def test_footprint_objects(self) -> None:
        seed, _, finding = self.site_fixture()

        blob = self.git("rev-parse", f"HEAD:{finding.path}").strip()

        def read(copy: ledger.Ledger) -> object:
            observed: list[tuple[str, ...]] = []
            prepare = refill_findings.FindingResults.prepare_footprints

            def observe(results: refill_findings.FindingResults, available: Callable[[tuple[str, ...]], bool]) -> None:
                def check(objects: tuple[str, ...]) -> bool:
                    observed.append(tuple(sorted(objects)))
                    return available(objects)

                prepare(results, check)

            def calculate() -> refill_findings.FindingFootprint:
                copy.record_finding_sources((), (blob,))
                return refill_findings.FindingFootprint((finding.path,), ())

            with mock.patch.object(refill_findings.FindingResults, "prepare_footprints", observe):
                copy.prepare_finding_footprints()
                missing = copy.stored_finding_footprint(finding, "synced", ())
                saved = copy.finding_footprint(finding, "synced", (), calculate)
                copy.prepare_finding_footprints()
                loaded = copy.stored_finding_footprint(finding, "synced", ())
            self.assertEqual(observed, [(), (blob,)])
            self.assertNotEqual(missing, saved)
            self.assertEqual(saved, loaded)
            return observed, missing, saved, loaded

        self.compare_ticket_writers(seed, (), read, read_only=True, proves=(
            "save-footprint", "lookup-footprint", "lookup-footprint-objects", "lookup-footprint-valid"))

    def test_summary(self) -> None:
        seed, _, finding = self.site_fixture()
        identity = finding.finding_id

        def read(copy: ledger.Ledger) -> object:
            with closing(sqlite3.connect(copy.database)) as db:
                rust = style_config.ticket_source() is style_config.ReaderSource.RUST
                if rust:
                    _ = style_reader.TicketWriter(db)
                facts = refill_facts.RefillFacts(db, "store", "catalog", rust=rust)
                results = refill_findings.FindingResults(facts, refill_findings.SearchIndex())

                def load() -> object:
                    return results.load_follow_outcome(identity, (), lambda _: True, lambda _: False)

                before = load()
                with db:
                    results.store(identity, "synced", (), (ledger.DeclarationInPlace(finding),),
                                  facts.source_versions(), (), (), ())
                return before, load()

        self.compare_ticket_writers(seed, (), read, read_only=True, proves=("lookup-footprint-follow-outcome",))

    def test_reuse(self) -> None:
        seed = self.ledger()
        identity = self.renamed_parent(seed)
        tip = self.commit_tip(seed, {PARENT_FILE: PARENT.replace("Parent", "Renamed")})

        def exercise(copy: ledger.Ledger) -> object:
            with copy.follow_outcomes():
                first = copy.declaration_reading([identity], lambda _: True)
                second = copy.declaration_reading([identity], lambda _: True)
                with copy.selection_write():
                    self.assertEqual(copy.declaration_reading([identity], lambda _: True), second)
                return first, second, copy.follow_declarations([identity], tip, lambda _: True, reading=second)

        self.compare_ticket_writers(seed, ("follow",), exercise, proves=(
            "decide-follow-cache", "decide-follow-reuse", "decide-follow-publication"))

    def test_binding(self) -> None:
        source = "fn work() {\n    let old = 1;\n    consume(old);\n}\n"
        seed, _, base = self.binding_ticket(source, ((2, "old", "new"),))
        rule = self.rule("types", "tier: C\nfamily: types\ninput_scope: file\n")
        self.record(rule, self.sources[0], base)
        tip = self.commit_tip(seed, {self.sources[0]: source.replace("old", "new")})

        def read(copy: ledger.Ledger) -> object:
            with copy.selection_write():
                ticket = copy.ticket_get("1")
                return copy.binding_carry_forward(ticket, base), copy.binding_carry_forward(ticket, tip)

        self.compare_ticket_writers(seed, (), read, read_only=True, proves=("decide-proof-rows/binding_renames",))

    def test_checkpoint(self) -> None:
        seed, _, _, ids, _ = self.checkpointed_decision_ticket()

        def exercise(copy: ledger.Ledger) -> object:
            with copy.selection_write() if style_config.ticket_source() is style_config.ReaderSource.RUST else nullcontext():
                merged = copy.ticket_merge("1")
                return merged, copy.named_held(ids)

        self.compare_ticket_writers(seed, ("merge",), exercise, proves=("decide-proof-rows/build/checkpoint",), other_writer=True)

    def test_release(self) -> None:
        seed, issue = self.widen_ticket()
        seed.ticket_drop("1")
        seed.set_tip(self.initial_tip, "main")
        first, second = seed.proposal_findings(issue)
        ids = first.finding_id, second.finding_id
        seed.ticket_add("2", ticket_owner_id("names"), "proposal", "names", "crates/alpha", list(self.sources[:2]),
                        [first.rule], proposal=str(issue), finding_ids=ids)
        seed.ticket_assign("2", "main")

        def exercise(copy: ledger.Ledger) -> object:
            with copy.selection_write() if style_config.ticket_source() is style_config.ReaderSource.RUST else nullcontext():
                refused = copy.ticket_refuse("2", ids[:1], "holder", "unrelated")
                released = copy.bulk_release("2", {ids[1]: "blocked"})
                return refused, released

        self.compare_ticket_writers(seed, ("refuse", "refuse"), exercise, proves=(
            "decide-proof-rows/ticket_refuse", "decide-proof-rows/bulk_release"), other_writer=True)
