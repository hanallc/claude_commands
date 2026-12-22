"""Compare finding decisions and saved rows on copies of the same ledger."""

from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from unittest import mock

from scripts.style import refill_cells, refill_facts, rules, style_config, style_next_adapter, style_plan, style_reader
import sqlite3

from scripts.style import style_ledger as ledger
from scripts.style.ledger_test_support import LedgerTestCase, MOVED_FILE, PARENT, PARENT_FILE, ticket_owner_id


class FindingComparisons(LedgerTestCase):
    def refusal(self, operation: Callable[[], object]) -> str:
        with self.assertRaises(ledger.LedgerError) as error:
            _ = operation()
        return str(error.exception)

    def test_build(self) -> None:
        seed, issue = self.widen_ticket()

        def read(copy: ledger.Ledger) -> object:
            return (copy.proposal_paths(), copy.proposal_findings(issue), copy.proposal_findings(self.root / "absent"),
                    copy.open_build_finding_ids(), copy.filed_build_findings("1"), copy.filed_build_findings("2"),
                    copy.structure_phase_findings(copy.ticket_get("1")))

        self.compare_ticket_writers(seed, (), read, read_only=True, proves=(
            "decide-finding-paths", "decide-finding-proposal", "decide-finding-builds", "decide-finding-build",
            "decide-finding-list/structure"))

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
            "decide-finding-actor", "decide-finding-decline", "decide-finding-list/reservation", "decide-finding-decline-cells"))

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
            "lookup-footprint-valid", "lookup-footprint-dependencies", "lookup-footprint-edges", "lookup-footprint-objects",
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
            with copy.selection_write():
                return before, after, copy.superseded_findings({rule: definition}), copy.superseded_findings({})

        self.compare_ticket_writers(seed, (), exercise, proves=(
            "decide-proof-rows/build/superseding", "decide-withdrawal-pins", "decide-finding-later", "decide-finding-current", "decide-withdrawal/select", "decide-withdrawal/checked"))
