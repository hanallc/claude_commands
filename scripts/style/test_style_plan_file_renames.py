"""Approved file renames preserve declarations, comments and unrelated code."""

from __future__ import annotations

from scripts.style.ledger_test_support import ticket_owner_id

import io
import os
from pathlib import Path
import unittest
from contextlib import redirect_stdout
from typing import cast, final
from unittest import mock


from scripts.style import approved_renames, style_config, style_reader
from scripts.style import style_footprint
from scripts.style import style_plan
from scripts.style import style_proposals
from scripts.production import proposal_issue

from scripts.style import rules
from scripts.style import style_ledger

from scripts.style.style_plan_test_support import StylePlanFixture, unit_staff_id
from scripts.style.test_approved_renames import LOCALS_IN_OTHER_FUNCTIONS, OTHER_USES_OF_THE_NEW_NAME


@final
class StylePlanTests(StylePlanFixture):
    def compare_rename_gate(self, ticket: str, code: int) -> None:
        files = {path: path.read_bytes() for path in self.repo.rglob("*.rs")}
        with mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.PYTHON):
            expected = self.reference_gate(ticket)
        self.assertEqual(expected[0], code, expected)
        with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              mock.patch.object(style_reader, "reader_binary", return_value=Path(os.environ["STYLE_TEST_FINDING_BINARY"]))):
            for _ in range(2):
                self.assertEqual(self.reference_gate(ticket), expected)
                self.assertEqual({path: path.read_bytes() for path in self.repo.rglob("*.rs")}, files)

    @unittest.skipUnless(os.environ.get("STYLE_TEST_FINDING_BINARY"), "requires the verified cargo-style binary")
    def test_module_rename_plan_matches(self) -> None:
        ticket = self.file_rename_ticket()
        self.renamed_ledger()
        self.compare_rename_gate(ticket, 0)
        handle = self.repo / "crates/alpha/src/ledger/handle.rs"
        _ = handle.write_text(handle.read_text().replace("pub fn take(", "pub fn changed("))
        self.compare_rename_gate(ticket, 1)

    @unittest.skipUnless(os.environ.get("STYLE_TEST_FINDING_BINARY"), "requires the verified cargo-style binary")
    def test_new_local_names_that_other_functions_use_match(self) -> None:
        """Both writers give the same answer for each place that already holds the new local name."""
        target = "\nfn f() {\n let old = 1;\n consume(old);\n}\n"
        enclosing = "fn g() { let fresh = 2; fn f() {\n let old = 1;\n consume(old); } }\n"
        other_old = "fn g() { let fresh = 2; let old = 3; }" + target
        cases = [(header + target, (header + target).replace("old", "fresh"), 3, header in LOCALS_IN_OTHER_FUNCTIONS)
                 for header in (*LOCALS_IN_OTHER_FUNCTIONS, *OTHER_USES_OF_THE_NEW_NAME)]
        cases += [(enclosing, enclosing.replace("old", "fresh"), 2, False),
                  (other_old, other_old.replace("old = 1", "fresh = 1"), 3, False),
                  # The rename is complete. The edit of the other function is a question for the proof of the whole file.
                  (other_old, other_old.replace("old", "fresh"), 3, True)]
        renames: dict[str, tuple[approved_renames.BindingRename, ...]] = {}
        for number, (source, _, line, _) in enumerate(cases):
            path = f"crates/alpha/src/case_{number}.rs"
            self.write(path, source)
            renames[path] = (approved_renames.BindingRename(line, source.splitlines()[line - 1], "old", "fresh"),)
        self.commit_to_every_checkout()
        for path, (_, edited, _, _) in zip(renames, cases, strict=True):
            self.write(path, edited)
        with mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.PYTHON):
            expected = style_plan.binding_worktree_checks(self.repo, renames, "")
        with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              mock.patch.object(style_reader, "reader_binary", return_value=Path(os.environ["STYLE_TEST_FINDING_BINARY"]))):
            answers = style_plan.binding_worktree_checks(self.repo, renames, "")
        for path, (source, _, _, applied) in zip(renames, cases, strict=True):
            with self.subTest(source=source):
                check, = expected[path].values()
                self.assertEqual(isinstance(check, approved_renames.AppliedInCode), applied, check)
                self.assertEqual(answers[path], expected[path])

    @unittest.skipUnless(os.environ.get("STYLE_TEST_FINDING_BINARY"), "requires the verified cargo-style binary")
    def test_item_rename_in_a_renamed_file_matches(self) -> None:
        ticket = self.file_rename_ticket(pairs=(("lock::LockError", "lock::LockFailure"),))
        self.renamed_ledger(error="LockFailure")
        self.compare_rename_gate(ticket, 1)
        renamed = self.repo / "crates/alpha/src/ledger/mutation_lock.rs"
        _ = renamed.write_text(renamed.read_text().replace("LockError", "LockFailure"))
        self.compare_rename_gate(ticket, 0)
        _ = renamed.write_text(renamed.read_text() + "pub struct Other;\n")
        self.compare_rename_gate(ticket, 1)

    @unittest.skipUnless(os.environ.get("STYLE_TEST_FINDING_BINARY"), "requires the verified cargo-style binary")
    def test_binding_batch_matches_after_partial_edit(self) -> None:
        source = "fn f() {\n    let old = input;\n    let second = old;\n    consume(second);\n}\n"
        ticket, _ = self.approved_binding_ticket(source, ((2, "old", "fresh"), (3, "second", "next")), save_base=True)
        partial = source.replace("old", "fresh")
        self.write(self.sources[0], partial)
        self.compare_rename_gate(ticket, 1)
        self.write(self.sources[0], partial.replace("second", "next"))
        self.compare_rename_gate(ticket, 0)

    @unittest.skipUnless(os.environ.get("STYLE_TEST_FINDING_BINARY"), "requires the verified cargo-style binary")
    def test_binding_batch_matches_for_outer_binding(self) -> None:
        source = "fn f(fresh: usize) {\n    let old = input;\n    consume(old);\n}\n"
        ticket, _ = self.approved_binding_ticket(source, ((2, "old", "fresh"),), save_base=True)
        self.write(self.sources[0], source.replace("old", "fresh"))
        self.compare_rename_gate(ticket, 1)

    @unittest.skipUnless(os.environ.get("STYLE_TEST_FINDING_BINARY"), "requires the verified cargo-style binary")
    def test_rename_sites_and_refusals_match(self) -> None:
        path = self.sources[0]
        moves = (approved_renames.FileRename("crates/alpha/src/old.rs", "crates/alpha/src/new.rs"),
                 approved_renames.FileRename("crates/alpha/src/new.rs", "crates/alpha/src/final_name.rs"))
        pair = approved_renames.ApprovedRename((), "Service", "run", "execute")
        for before in ("// crate::old::run\nmod old; mod new; fn f() { old::run(); }",
                       "struct Service; impl Service { fn run() {} } use Service::{run};",
                       '#[cfg_attr(feature = "a", path = "old.rs")] mod old;',
                       "mod old; /* truncated"):
            with (self.subTest(before=before),
                  mock.patch.object(style_reader, "reader_binary", return_value=Path(os.environ["STYLE_TEST_FINDING_BINARY"]))):
                def plan(source: style_config.ReaderSource) -> object:
                    with mock.patch.object(style_config, "ticket_source", return_value=source):
                        return style_plan.renamed_text(self.repo, path, before, moves, (pair,), declarations=(pair,))

                self.assertEqual(plan(style_config.ReaderSource.RUST), plan(style_config.ReaderSource.PYTHON))

    def test_approved_proposal_precedes_coverage_and_restart_rebuild_keeps_authorization(self) -> None:
        rule = self.rule("read")
        self.sync()
        folder = self.root / "issues"
        folder.mkdir()
        issue = folder / "approved.md"
        with style_ledger.open_ledger(self.repo) as ledger:
            blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == rule)
            finding = ledger.hold(rule, self.sources[0], 1, "value", "type", "u32", "u64", blob, "outside")
            ledger.file_held(finding.finding_id, issue)
        _ = issue.write_text('---\nstatus: open\nstage: backlog\ntags: [issue, proposal, style]\n'
                             + f'unit: {unit_staff_id("names")}\nplan: "{self.plan} Phase 1"\nstyle_rule: {rule}\nstyle_crate: crates/alpha\nstyle_rule_blob: {blob}\n---\n')
        self.proposals_field(folder)
        def start(*args: str) -> None:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(proposal_issue.main(list(args)), 0)
        with mock.patch.object(style_proposals, "proposal_command", side_effect=start):
            self.assertEqual(self.run_next()[0], 0)
            ticket = self.ledger().ticket_open(ticket_owner_id("names"))[0]
            self.assertEqual(ticket["kind"], "proposal")
            self.assertEqual(ticket["files"], [self.sources[0]])
            first = self.plan.read_text()
            self.assertIn(f"**Goal:**\nApply the approved findings of `{issue}` in 1 file of `crates/alpha`.\n", first)
            self.assertIn("This ticket builds the approved proposal", first)
            self.assertNotIn("Judge", first)
            self.assertNotIn("overrides the mechanical-only invariant", first)
            self.assertIn("Apply the approved findings.", first)
            self.assertNotIn("Apply only mechanical fixes", first)
            self.assertNotIn("Every structure finding is held as a proposal", first)
            self.assertIn("style_plan.py gate --repo . --ticket 1", first)
            _ = self.plan.write_text(self.plan_header())
            result = self.run_next()
            self.assertEqual(result[0], 0, result)
            self.assertIn("resume 1", result[1])
            self.assertEqual(self.plan.read_text(), first)
        self.assertIn("stage: active", issue.read_text())

    def test_binding_gate_reports_an_unapplied_rename_from_head_until_its_scope_is_changed(self) -> None:
        source = "fn f() {\n    let old = input;\n    consume(old);\n}\n"
        ticket, (identity,) = self.approved_binding_ticket(source, ((2, "old", "fresh"),))
        expected = f"review: {identity}: old -> fresh not applied in {self.sources[0]}\n"
        self.assertEqual(self.reference_gate(ticket), (1, expected))
        self.write(self.sources[0], source.replace("old", "fresh"))
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))

    def test_binding_gate_checks_all_pairs_together_from_saved_base_after_head_changes(self) -> None:
        source = "fn f() {\n    let old = input;\n    let second = old;\n    consume(second);\n}\n"
        ticket, ids = self.approved_binding_ticket(source, ((2, "old", "fresh"), (3, "second", "next")), save_base=True)
        self.write(self.sources[0], source.replace("old", "fresh"))
        _ = self.commit()
        self.assertEqual(self.reference_gate(ticket),
                         (1, f"review: {ids[1]}: second -> next not applied in {self.sources[0]}\n"))
        self.write(self.sources[0], source.replace("old", "fresh").replace("second", "next"))
        with mock.patch.object(style_plan, "binding_rename_check", wraps=approved_renames.binding_rename_check) as proof:
            self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
            self.assertEqual(proof.call_count, 1)
            self.assertEqual(len(cast(tuple[approved_renames.BindingRename, ...], proof.call_args.args[3])), 2)

    def test_binding_gate_keeps_identical_pairs_in_different_paths_separate(self) -> None:
        source = "fn f() {\n    let old = input;\n    consume(old);\n}\n"
        for path in self.sources[:2]:
            self.write(path, source)
        _ = self.commit()
        rename = approved_renames.BindingRename(2, source.splitlines()[1], "old", "fresh")
        self.write(self.sources[0], source.replace("old", "fresh"))
        checks = style_plan.binding_worktree_checks(self.repo, {p: (rename,) for p in self.sources[:2]}, "")
        self.assertEqual(checks[self.sources[0]][rename], approved_renames.AppliedInCode())
        self.assertEqual(checks[self.sources[1]][rename], approved_renames.RenameNotApplied(self.sources[1]))

    def test_approved_file_rename_allows_its_mod_line_and_module_paths_in_other_files(self) -> None:
        ticket = self.file_rename_ticket()
        self.renamed_ledger()
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))

    def test_approved_file_rename_refuses_another_edit_in_a_file_it_changes(self) -> None:
        ticket = self.file_rename_ticket()
        self.renamed_ledger()
        handle = self.repo / "crates/alpha/src/ledger/handle.rs"
        for other in (("pub fn take(", "pub fn take_lock("), ("// Takes the lock.", "// Takes the mutation_lock."),
                      ("    self::lock();", "    self::mutation_lock();"), ("handle.lock;", "handle.mutation_lock;")):
            with self.subTest(other=other):
                renamed = handle.read_text()
                _ = handle.write_text(renamed.replace(*other))
                result, output = self.reference_gate(ticket)
                self.assertEqual(result, 1, output)
                self.assertIn("crates/alpha/src/ledger/handle.rs (change is not an approved rename reference)", output)
                _ = handle.write_text(renamed)

    def test_canonical_code_drops_a_trailing_comma_only_where_it_does_not_change_the_code(self) -> None:
        def words(text: str) -> tuple[style_footprint.CodePiece, ...]:
            spans = style_footprint.token_spans(text)
            return style_footprint.canonical_code(tuple(span.token.value for span in spans),
                                                  style_footprint.comment_gaps(text, spans, lambda line: line))
        # A one-entry tuple is not the grouped expression, even when its entry holds commas.
        self.assertNotEqual(words("let f = (|a: u8, b: u8| a + b,);"), words("let f = (|a: u8, b: u8| a + b);"))
        self.assertNotEqual(words("let m = (HashMap::<u8, u8>::new(),);"), words("let m = (HashMap::<u8, u8>::new());"))
        self.assertEqual(words("acquire(\n    mutation_lock::x,\n);"), words("acquire(mutation_lock::x);"))

    def test_approved_file_rename_refuses_a_comment_moved_between_items(self) -> None:
        handle = (self.LEDGER_HANDLE + "\n// a\nfn first() {}\n\n// b\nfn second() {}\n\n"
                  + "/// c\nfn third() {}\n\n// SAFETY: d\nfn fourth() {}\n")
        ticket = self.file_rename_ticket(files=(("crates/alpha/src/ledger/handle.rs", handle),))
        self.renamed_ledger(handle)
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
        path = self.repo / "crates/alpha/src/ledger/handle.rs"
        renamed = path.read_text()
        for first, second in (("// a", "// b"), ("/// c", "// SAFETY: d")):
            with self.subTest(first=first, second=second):
                _ = path.write_text(renamed.replace(first, "\0").replace(second, first).replace("\0", second))
                result, output = self.reference_gate(ticket)
                self.assertEqual(result, 1, output)
                self.assertIn("crates/alpha/src/ledger/handle.rs (change is not an approved rename reference)", output)
                _ = path.write_text(renamed)
        # A doc comment that moves to the next item is not in its old place.
        _ = path.write_text(renamed.replace("/// c\nfn third() {}\n\n", "fn third() {}\n\n/// c\n"))
        result, output = self.reference_gate(ticket)
        self.assertEqual(result, 1, output)
        self.assertIn("crates/alpha/src/ledger/handle.rs (change is not an approved rename reference)", output)

    def test_approved_file_rename_keeps_each_doc_comment_with_its_module_item(self) -> None:
        mod_file = "crates/alpha/src/ledger/mod.rs"
        ticket = self.file_rename_ticket(files=(
            (mod_file, self.MODULE_DOCS + self.LEDGER_MOD.replace("mod lock;", "/// The lock.\nmod lock;")),))
        self.renamed_ledger()
        # rustfmt moves the renamed item to its sorted place, with its doc comment.
        renamed = (self.MODULE_DOCS + (self.repo / mod_file).read_text()).replace(
            "mod mutation_lock;", "/// The lock.\nmod mutation_lock;")
        self.write(mod_file, renamed)
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
        for text in (*(renamed.replace(*edit) for edit in self.MODULE_EDITS),
                     renamed.replace("/// The lock.\n", "").replace("mod map;", "/// The lock.\nmod map;")):
            with self.subTest(text=text):
                self.write(mod_file, text)
                result, output = self.reference_gate(ticket)
                self.assertEqual(result, 1, output)
                self.assertIn(f"{mod_file} (change is not an approved rename reference)", output)

    def test_approved_file_rename_keeps_a_trailing_comma_inside_a_macro_in_another_file(self) -> None:
        handle = self.LEDGER_HANDLE + self.MACRO_COMMAS
        ticket = self.file_rename_ticket(files=(("crates/alpha/src/ledger/handle.rs", handle),))
        self.renamed_ledger(handle)
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
        path = self.repo / "crates/alpha/src/ledger/handle.rs"
        renamed = path.read_text()
        for comma in ("([1,]) =>", "enabled!([1,])", "#[enabled([1,])]"):
            with self.subTest(comma=comma):
                _ = path.write_text(renamed.replace(comma, comma.replace(",", "")))
                result, output = self.reference_gate(ticket)
                self.assertEqual(result, 1, output)
                self.assertIn("crates/alpha/src/ledger/handle.rs (change is not an approved rename reference)", output)
                _ = path.write_text(renamed)

    def test_approved_file_rename_keeps_a_trailing_comma_inside_a_macro_in_the_renamed_file(self) -> None:
        lock = "pub struct MutationLock;\npub struct LockError;\n" + self.MACRO_COMMAS
        ticket = self.file_rename_ticket(files=(("crates/alpha/src/ledger/lock.rs", lock),))
        self.renamed_ledger()
        new = "crates/alpha/src/ledger/mutation_lock.rs"
        for comma in ("([1,]) =>", "enabled!([1,])", "#[enabled([1,])]"):
            with self.subTest(comma=comma):
                self.write(new, lock.replace(comma, comma.replace(",", "")))
                result, output = self.reference_gate(ticket)
                self.assertEqual(result, 1, output)
                self.assertIn(self.RENAMED_REFUSAL, output)

    def test_an_unchanged_renamed_file_outside_every_crate_root_passes(self) -> None:
        old, new = "crates/alpha/tests/helper.rs", "crates/alpha/tests/test_helper.rs"
        self.write(old, "pub fn helper() {}\n")
        _ = self.commit()
        _ = self.git("mv", old, new)
        moved = approved_renames.FileRename(old, new)
        self.assertTrue(style_plan.approved_renamed_file(self.repo, moved, (moved,), ()))
        self.write(new, "pub fn helper() {}\npub fn other() {}\n")
        self.assertFalse(style_plan.approved_renamed_file(self.repo, moved, (moved,), ()))

    def test_approved_file_rename_allows_a_path_attribute_that_names_the_file(self) -> None:
        tests = "crates/alpha/tests/unit_tests.rs"
        ticket = self.file_rename_ticket(files=((tests, self.UNIT_TESTS),))
        self.renamed_ledger()
        # rustfmt moves the renamed item to its sorted place.
        renamed = ('#[path = "../src/ledger/handle.rs"]\nmod handle;\n#[path = "../src/ledger/map.rs"]\nmod map;\n'
                   + '#[path = "../src/ledger/mutation_lock.rs"]\nmod mutation_lock;\n')
        self.write(tests, renamed)
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
        for literal in ('"../src/ledger/mutation_locks.rs"', '"../src/mutation_lock.rs"', '"../src/ledger/./mutation_lock.rs"'):
            with self.subTest(literal=literal):
                self.write(tests, renamed.replace('"../src/ledger/mutation_lock.rs"', literal))
                result, output = self.reference_gate(ticket)
                self.assertEqual(result, 1, output)
                self.assertIn(f"{tests} (change is not an approved rename reference)", output)

    def test_approved_file_rename_reads_a_raw_path_attribute(self) -> None:
        tests = "crates/alpha/tests/unit_tests.rs"
        ticket = self.file_rename_ticket(files=((tests, '#[r#path = "../src/ledger/lock.rs"]\nmod lock;\n'),))
        self.renamed_ledger()
        self.write(tests, '#[r#path = "../src/ledger/mutation_lock.rs"]\nmod mutation_lock;\n')
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))

    def test_approved_file_rename_renames_a_raw_module_name_and_keeps_its_prefix(self) -> None:
        mod_file = "crates/alpha/src/ledger/mod.rs"
        ticket = self.file_rename_ticket(files=((mod_file, self.LEDGER_MOD.replace("mod lock;", "mod r#lock;")),))
        self.renamed_ledger()
        renamed = (self.repo / mod_file).read_text().replace("mod mutation_lock;", "mod r#mutation_lock;")
        self.write(mod_file, renamed)
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
        # The rename changes the name only, so a site that drops its `r#` changes something else.
        self.write(mod_file, renamed.replace("mod r#mutation_lock;", "mod mutation_lock;"))
        result, output = self.reference_gate(ticket)
        self.assertEqual(result, 1, output)
        self.assertIn(f"{mod_file} (change is not an approved rename reference)", output)

    def test_approved_file_rename_refuses_a_file_with_a_path_attribute_it_cannot_read(self) -> None:
        mod_file = "crates/alpha/src/ledger/mod.rs"
        cfg_path = '#[cfg_attr(test, path = "map_tests.rs")]\nmod map_tests;\n'
        ticket = self.file_rename_ticket(files=((mod_file, self.LEDGER_MOD + cfg_path),))
        self.renamed_ledger()
        self.write(mod_file, (self.repo / mod_file).read_text() + cfg_path)
        result, output = self.reference_gate(ticket)
        self.assertEqual(result, 1, output)
        self.assertIn(f"{mod_file} (change is not an approved rename reference)", output)

    def test_approved_file_rename_refuses_a_path_attribute_that_names_another_file(self) -> None:
        tests = "crates/alpha/tests/unit_tests.rs"
        ticket = self.file_rename_ticket(files=((tests, '#[path = "../src/ledger/map.rs"]\nmod lock;\n'),))
        self.renamed_ledger()
        self.write(tests, '#[path = "../src/ledger/map.rs"]\nmod mutation_lock;\n')
        result, output = self.reference_gate(ticket)
        self.assertEqual(result, 1, output)
        self.assertIn(f"{tests} (change is not an approved rename reference)", output)

    def test_approved_file_rename_refuses_a_mod_line_inside_a_macro(self) -> None:
        mod_file = "crates/alpha/src/ledger/mod.rs"
        lib = 'pub mod ledger;\nconst SOURCE: &str = stringify!(#[path = "ledger/lock.rs"] mod lock;);\n'
        macros = "macro_rules! declare {\n    () => {\n        mod lock;\n    };\n}\nconst SOURCE: &str = stringify! { mod lock; };\n"
        ticket = self.file_rename_ticket(files=((self.sources[0], lib), (mod_file, self.LEDGER_MOD + macros)))
        self.renamed_ledger()
        self.write(mod_file, (self.repo / mod_file).read_text() + macros)
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
        for path, first, second in (
                (self.sources[0], '"ledger/lock.rs"] mod lock;', '"ledger/mutation_lock.rs"] mod mutation_lock;'),
                (mod_file, "        mod lock;", "        mod mutation_lock;"),
                (mod_file, "{ mod lock; }", "{ mod mutation_lock; }")):
            with self.subTest(path=path, second=second):
                text = (self.repo / path).read_text()
                self.write(path, text.replace(first, second))
                result, output = self.reference_gate(ticket)
                self.assertEqual(result, 1, output)
                self.assertIn(f"{path} (change is not an approved rename reference)", output)
                self.write(path, text)

    def test_approved_file_rename_allows_a_crate_path_to_the_module_in_a_comment(self) -> None:
        handle = "//! Holds [`crate::ledger::lock::MutationLock`], next to [`super::lock`].\n" + self.LEDGER_HANDLE
        map_file = "//! Next to [`crate::ledger::lock`] and [`crate::other::lock`].\npub fn lock() {}\n"
        ticket = self.file_rename_ticket(files=(("crates/alpha/src/ledger/handle.rs", handle),
                                                ("crates/alpha/src/ledger/map.rs", map_file)))
        self.renamed_ledger(handle.replace("crate::ledger::lock::", "crate::ledger::mutation_lock::"))
        self.write("crates/alpha/src/ledger/map.rs", map_file.replace("crate::ledger::lock`", "crate::ledger::mutation_lock`"))
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
        for path, first, second in (
                ("crates/alpha/src/ledger/handle.rs", "//! Holds", "//! Keeps"),
                ("crates/alpha/src/ledger/map.rs", "crate::other::lock", "crate::other::mutation_lock"),
                ("crates/alpha/src/ledger/handle.rs", "[`super::lock`]", "[`super::mutation_lock`]")):
            with self.subTest(path=path, second=second):
                text = (self.repo / path).read_text()
                self.write(path, text.replace(first, second))
                result, output = self.reference_gate(ticket)
                self.assertEqual(result, 1, output)
                self.assertIn(f"{path} (change is not an approved rename reference)", output)
                self.write(path, text)

    def test_approved_file_rename_reads_a_plain_path_from_its_module_or_the_library_name(self) -> None:
        store, beta = "crates/alpha/src/store/mod.rs", self.sources[3]
        ticket = self.file_rename_ticket(files=(
            (self.sources[0], "pub mod ledger;\nuse ledger::lock::MutationLock;\n"),
            (self.sources[2], "use alpha::ledger::lock::MutationLock;\n"),
            (store, "use archive::ledger::lock::Entry;\n"),
            (beta, "use beta::ledger::lock::MutationLock;\n")))
        self.renamed_ledger()
        for path in (self.sources[0], self.sources[2]):
            self.write(path, (self.repo / path).read_text().replace("::lock::", "::mutation_lock::"))
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
        for path in (store, beta):
            with self.subTest(path=path):
                text = (self.repo / path).read_text()
                self.write(path, text.replace("::lock::", "::mutation_lock::"))
                result, output = self.reference_gate(ticket)
                self.assertEqual(result, 1, output)
                self.assertIn(f"{path} (change is not an approved rename reference)", output)
                self.write(path, text)

    def test_approved_file_rename_and_item_rename_edit_one_file(self) -> None:
        handle = self.LEDGER_HANDLE.replace("-> lock::LockError", "-> super::lock::LockError")
        ticket = self.file_rename_ticket(files=(("crates/alpha/src/ledger/handle.rs", handle),),
                                         pairs=(("lock::LockError", "lock::LockFailure"),))
        self.renamed_ledger(handle, "LockFailure")
        result, output = self.reference_gate(ticket)
        self.assertEqual(result, 1, output)
        self.assertIn("lock::LockError -> lock::LockFailure not applied", output)
        moved = "crates/alpha/src/ledger/mutation_lock.rs"
        self.write(moved, (self.repo / moved).read_text().replace("LockError", "LockFailure"))
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
        path = self.repo / "crates/alpha/src/ledger/handle.rs"
        _ = path.write_text(path.read_text().replace("super::mutation_lock::LockFailure", "super::mutation_lock::LockFault"))
        result, output = self.reference_gate(ticket)
        self.assertEqual(result, 1, output)
        self.assertIn("crates/alpha/src/ledger/handle.rs (change is not an approved rename reference)", output)

    def test_approved_file_rename_leaves_a_folder_of_child_modules_to_a_person(self) -> None:
        folder = "crates/alpha/src/ledger/lock"
        ticket = self.file_rename_ticket(files=(
            (f"{folder}.rs", "mod guard;\npub struct MutationLock;\npub struct LockError;\n"),
            (f"{folder}/guard.rs", "pub struct Guard;\n")))
        _ = self.git("mv", folder, "crates/alpha/src/ledger/mutation_lock")
        self.renamed_ledger()
        result, output = self.reference_gate(ticket)
        self.assertEqual(result, 1, output)
        for name in ("lock", "mutation_lock"):
            self.assertIn(f"crates/alpha/src/ledger/{name}/guard.rs (in crates/alpha/src/ledger/{name}/, the folder of "
                          + "a renamed module: a person moves it)", output)

    def test_approved_file_rename_allows_only_the_rename_in_the_renamed_file(self) -> None:
        new = "crates/alpha/src/ledger/mutation_lock.rs"
        ticket = self.file_rename_ticket(files=(("crates/alpha/src/ledger/lock.rs", self.LOCK),))
        self.renamed_ledger()
        renamed = self.LOCK.replace("crate::ledger::lock::", "crate::ledger::mutation_lock::")
        # rustfmt can order the use lines again; that moves no definition between files.
        for text in (renamed, renamed.replace("use std::fmt;\nuse crate::ledger::handle::Handle;",
                                              "use crate::ledger::handle::Handle;\nuse std::fmt;")):
            with self.subTest(text=text):
                self.write(new, text)
                self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
        for first, second in (("pub struct LockError;\n", "pub struct LockError;\npub struct Guard;\n"),
                              ("pub struct LockError;\n", ""),
                              ("/// The lock a mutation takes.", "/// The lock each mutation takes.")):
            with self.subTest(second=second):
                self.write(new, renamed.replace(first, second))
                result, output = self.reference_gate(ticket)
                self.assertEqual(result, 1, output)
                self.assertIn(self.RENAMED_REFUSAL, output)

    def test_approved_file_rename_keeps_each_doc_comment_with_its_module_item_in_the_renamed_file(self) -> None:
        lock = self.MODULE_DOCS + "pub struct MutationLock;\npub struct LockError;\n"
        ticket = self.file_rename_ticket(files=(("crates/alpha/src/ledger/lock.rs", lock),))
        self.renamed_ledger()
        new = "crates/alpha/src/ledger/mutation_lock.rs"
        self.write(new, lock.replace(self.MODULE_DOCS, "#[enabled({1,})]\npub mod beta;\n/// Alpha API.\n"
                                                       + "#[enabled(alpha)]\npub mod alpha;\n"))
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
        for edit in self.MODULE_EDITS:
            with self.subTest(edit=edit):
                self.write(new, lock.replace(*edit))
                result, output = self.reference_gate(ticket)
                self.assertEqual(result, 1, output)
                self.assertIn(self.RENAMED_REFUSAL, output)

    def test_approved_file_rename_checks_contents_with_an_approved_declaration(self) -> None:
        self.assertEqual(self.renamed_declaration_gate((("lock::LockError", "lock::LockFailure"),)),
                         (0, "approved proposal\n"))
        new = "crates/alpha/src/ledger/mutation_lock.rs"
        self.write(new, (self.repo / new).read_text() + "pub struct Other;\n")
        result, output = self.reference_gate("1")
        self.assertEqual(result, 1, output)
        self.assertIn(self.RENAMED_REFUSAL, output)

    def test_approved_file_rename_refuses_a_declaration_rename_that_no_finding_names(self) -> None:
        result, output = self.renamed_declaration_gate(())
        self.assertEqual(result, 1, output)
        self.assertIn(self.RENAMED_REFUSAL, output)

    def extraction_ticket(self, rule_name: str = "behavior-lives-in-its-most-cohesive-crate",
                          source: str = "pub fn sample() {}\n", *, mixed: bool = False) -> str:
        rename, extraction = self.rule("file-rename"), self.rule(rule_name)
        old = "crates/alpha/src/probe.rs"
        gauge = "crates/alpha/src/gauge.rs"
        renames = [(old, "Rename probe.rs to sample.rs.")]
        if mixed:
            renames.append((gauge, "Rename gauge.rs to level.rs."))
        decision = self.file_rename_decision(rename, tuple(renames), (
            ("crates/beta/src/lib.rs", "mod shared;\npub use shared::sample;\n"),
            (old, source), (gauge, "use crate::fetch;\npub fn level() { fetch(); }\n")))
        shared = self.approved_decision(extraction, (), "restructure", name="shared")
        with self.ledger() as ledger:
            blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == extraction)
            for path, _ in renames:
                before, after = (("pub fn level() { fetch(); }", "pub fn level() { beta::read(); }")
                                 if path == gauge else (source, "pub use beta::sample;"))
                finding = ledger.hold(extraction, path, 1, "extract", "restructure", before, after, blob, "outside")
                ledger.file_held(finding.finding_id, shared)
            findings = ledger.proposal_findings(decision) + ledger.proposal_findings(shared)
            ticket = ledger.next_ticket_id()
            ledger.ticket_add(ticket, ticket_owner_id("names"), "proposal", "names", "crates/alpha",
                              [path for path, _ in renames], [rename, extraction], proposal=str(decision), proposals=(shared,),
                              finding_ids=tuple(finding.finding_id for finding in findings))
            ledger.ticket_assign(ticket, "main")
        self.widen_for_pipeline(ticket, "crates/beta/src/shared.rs")
        return ticket

    def test_approved_extraction_replaces_a_missing_file_rename(self) -> None:
        ticket = self.extraction_ticket()
        old, new = "crates/alpha/src/probe.rs", "crates/alpha/src/sample.rs"
        (self.repo / old).unlink()
        self.assertEqual(self.reference_gate(ticket)[0], 1)
        self.write("crates/beta/src/shared.rs", "pub fn sample() {}\n")
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
        self.write(new, "pub fn unrelated() {}\n")
        self.assertIn("renamed files with other changes", self.reference_gate(ticket)[1])
        (self.repo / new).unlink()
        issue = self.root / "issues/shared.md"
        _ = issue.write_text(issue.read_text().replace("plan: approved", "style_answer: declined"))
        self.assertEqual(self.reference_gate(ticket)[0], 1)

    def test_another_restructure_does_not_replace_a_missing_rename(self) -> None:
        ticket = self.extraction_ticket("other-restructure")
        (self.repo / "crates/alpha/src/probe.rs").unlink()
        self.write("crates/beta/src/shared.rs", "pub fn sample() {}\n")
        self.assertIn("renamed files with other changes", self.reference_gate(ticket)[1])

    def test_partial_extraction_cannot_replace_a_file_rename(self) -> None:
        ticket = self.extraction_ticket(source="pub fn sample() { run(); }\nfn run() {}\n")
        (self.repo / "crates/alpha/src/probe.rs").unlink()
        self.write("crates/beta/src/shared.rs", "pub fn sample() { run(); }\n")
        self.assertIn("renamed files with other changes", self.reference_gate(ticket)[1])
        self.write("crates/beta/src/shared.rs", "pub fn sample() {}\nfn run() {}\n")
        self.assertIn("renamed files with other changes", self.reference_gate(ticket)[1])

    def test_an_unrelated_file_cannot_supply_a_missing_item(self) -> None:
        ticket = self.extraction_ticket(source="pub fn sample() {}\nfn run() {}\n")
        self.widen_for_pipeline(ticket, "crates/beta/src/other.rs")
        (self.repo / "crates/alpha/src/probe.rs").unlink()
        self.write("crates/beta/src/shared.rs", "pub fn sample() {}\n")
        self.write("crates/beta/src/other.rs", "pub fn sample() {}\nfn run() {}\n")
        self.assertIn("renamed files with other changes", self.reference_gate(ticket)[1])

    def test_extraction_refuses_a_conditional_module(self) -> None:
        ticket = self.extraction_ticket()
        entry = "crates/beta/src/lib.rs"
        self.widen_for_pipeline(ticket, entry)
        (self.repo / "crates/alpha/src/probe.rs").unlink()
        self.write("crates/beta/src/shared.rs", "pub fn sample() {}\n")
        for attribute in ("#[cfg(any())]", "#[cfg_attr(all(), cfg(any()))]"):
            with self.subTest(attribute=attribute):
                self.write(entry, attribute + "\nmod shared;\nmod shared { pub fn sample() { panic!(); } }\npub use shared::sample;\n")
                self.assertIn("renamed files with other changes", self.reference_gate(ticket)[1])

    def test_extraction_refuses_an_unused_default_library_root(self) -> None:
        ticket = self.extraction_ticket()
        manifest = "crates/beta/Cargo.toml"
        self.widen_for_pipeline(ticket, manifest)
        (self.repo / "crates/alpha/src/probe.rs").unlink()
        self.write("crates/beta/src/shared.rs", "pub fn sample() {}\n")
        package = (self.repo / manifest).read_text()
        self.write(manifest, package + '\n[lib]\npath = "src/other.rs"\n')
        self.assertIn("renamed files with other changes", self.reference_gate(ticket)[1])
        self.write(manifest, package + '\n[lib]\npath = "src/lib.rs"\n')
        self.assertEqual(self.reference_gate(ticket)[0], 0)

    def test_extraction_checks_the_file_named_by_the_path_attribute(self) -> None:
        ticket = self.extraction_ticket()
        entry = "crates/beta/src/lib.rs"
        other = "crates/beta/src/other.rs"
        self.widen_for_pipeline(ticket, entry)
        self.widen_for_pipeline(ticket, other)
        (self.repo / "crates/alpha/src/probe.rs").unlink()
        self.write(entry, '#[path = "other.rs"]\nmod shared;\npub use shared::sample;\n')
        self.write("crates/beta/src/shared.rs", "pub fn sample() {}\n")
        self.write(other, "pub fn sample() { run(); }\n")
        self.assertIn("renamed files with other changes", self.reference_gate(ticket)[1])
        self.write(other, "pub fn sample() {}\n")
        self.assertEqual(self.reference_gate(ticket)[0], 0)
        self.write(entry, '#[cfg_attr(test, path = "other.rs")]\nmod shared;\npub use shared::sample;\n')
        self.assertIn("renamed files with other changes", self.reference_gate(ticket)[1])

    def test_extraction_refuses_a_change_to_the_imported_function(self) -> None:
        source = "use first::run;\npub fn sample() { run(); }\n"
        ticket = self.extraction_ticket(source=source)
        (self.repo / "crates/alpha/src/probe.rs").unlink()
        self.write("crates/beta/src/shared.rs", source.replace("first::run", "other::run"))
        self.assertIn("renamed files with other changes", self.reference_gate(ticket)[1])
        self.write("crates/beta/src/shared.rs", source)
        self.assertEqual(self.reference_gate(ticket)[0], 0)

    def test_extraction_requires_the_methods_of_each_impl(self) -> None:
        source = "pub fn sample() {}\npub struct Sample;\nimpl Sample { fn read() {} fn save() {} }\n"
        ticket = self.extraction_ticket(source=source)
        (self.repo / "crates/alpha/src/probe.rs").unlink()
        self.write("crates/beta/src/shared.rs", source.replace(" fn save() {}", ""))
        self.assertIn("renamed files with other changes", self.reference_gate(ticket)[1])
        self.write("crates/beta/src/shared.rs", source)
        self.assertEqual(self.reference_gate(ticket)[0], 0)

    def test_extraction_and_a_renamed_caller_pass_without_a_yield(self) -> None:
        ticket = self.extraction_ticket(mixed=True)
        (self.repo / "crates/alpha/src/probe.rs").unlink()
        self.write("crates/beta/src/shared.rs", "pub fn sample() {}\npub fn read() {}\n")
        self.assertIn("file rename not applied in crates/alpha/src/gauge.rs", self.reference_gate(ticket)[1])
        (self.repo / "crates/alpha/src/gauge.rs").unlink()
        new = "crates/alpha/src/level.rs"
        self.write(new, "pub fn level() { beta::read(); }\n")
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
        self.write(new, "pub fn level() { beta::read(); }\nfn unrelated() {}\n")
        self.assertIn("renamed files with other changes", self.reference_gate(ticket)[1])

    def test_approved_file_rename_refuses_a_copy_or_a_removed_file(self) -> None:
        old, new = "crates/alpha/src/ledger/lock.rs", "crates/alpha/src/ledger/mutation_lock.rs"
        ticket = self.file_rename_ticket()
        self.renamed_ledger()
        self.assertEqual(self.reference_gate(ticket), (0, "approved proposal\n"))
        text = (self.repo / new).read_text()
        self.write(old, text)
        result, output = self.reference_gate(ticket)
        self.assertEqual(result, 1, output)
        self.assertIn(self.RENAMED_REFUSAL, output)
        (self.repo / old).unlink()
        (self.repo / new).unlink()
        result, output = self.reference_gate(ticket)
        self.assertEqual(result, 1, output)
        self.assertIn(self.RENAMED_REFUSAL, output)

if __name__ == "__main__":
    _ = unittest.main()
