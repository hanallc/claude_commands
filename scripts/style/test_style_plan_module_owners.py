"""Busy module declarations protect restructure decisions."""

from __future__ import annotations

from scripts.style.ledger_test_support import ticket_owner_id

import unittest
from contextlib import ExitStack
from dataclasses import replace
from unittest import mock
from typing import cast, final


from scripts.lib.fixture_test_support import clean_up_fixture, set_up_fixture
from scripts.style import refill_findings, style_ledger, style_plan

from scripts.style.style_plan_test_support import StylePlanFixture


@final
class StylePlanTests(StylePlanFixture):
    def test_decision_refill_holds_a_restructure_whose_owner_declares_it_and_is_busy(self) -> None:
        issue, finding = self.owned_module_decision("crates/alpha/src/terminal/startup_tests.rs", "crates/alpha/src/terminal.rs",
                                                    "#[cfg(test)]\nmod startup_tests;\n")
        ledger = self.ledger()
        held = ledger.named_held([finding])[0]
        footprints: list[tuple[str, ...]] = []
        initial_scans = 0
        with mock.patch.object(style_plan, "module_declaration_text", wraps=style_plan.module_declaration_text) as scans:
            for index, edits in enumerate((style_plan.EditedFiles(self.repo, ledger, style_plan.NoUnitBranch()),
                                           style_plan.SplitEditedFiles(self.repo, ledger, style_plan.NoUnitBranch(),
                                                                       style_ledger.GitReadCache(self.repo)))):
                with (self.subTest(reader=type(edits).__name__),
                      mock.patch.object(edits, "read", wraps=edits.read) as reads):
                    first = edits.of(held)
                    footprints.append(first)
                    if index == 0:
                        self.assertGreater(scans.call_count, 0)
                        initial_scans = scans.call_count
                    self.assertEqual(scans.call_count, initial_scans)
                    counts = (reads.call_count, scans.call_count)
                    self.assertEqual((edits.of(held), reads.call_count, scans.call_count), (first, *counts))
                    self.assertEqual((edits.of(replace(held, finding_id="another-finding")), reads.call_count, scans.call_count),
                                     (first, *counts))
        self.assertEqual(footprints[0], footprints[1])
        # A footprint calculated inside a selection commits its queued writes when it ends.
        with ledger._refill_publication():  # pyright: ignore[reportPrivateUsage]
            _ = style_plan.EditedFiles(self.repo, ledger, style_plan.NoUnitBranch()).of(replace(held, finding_id="third-finding"))
            self.assertEqual(ledger._refill_write_batches[-1].operations, [])  # pyright: ignore[reportPrivateUsage]
            # A later reader in the same selection does not check the objects that the selection checked again.
            with (mock.patch.object(style_ledger, "_git_bytes", wraps=style_ledger._git_bytes) as git,  # pyright: ignore[reportPrivateUsage]
                  mock.patch.object(refill_findings.FindingResults, "prepare_footprints") as prepare):
                _ = style_plan.EditedFiles(self.repo, ledger, style_plan.NoUnitBranch()).of(replace(held, finding_id="third-finding"))
            self.assertNotIn("cat-file", [word for call in git.call_args_list for word in cast(tuple[object, ...], call.args)])
            prepare.assert_not_called()
        output = self.refill_with_busy("crates/alpha/src/terminal.rs")
        self.assertIn(f"waiting {issue}: {self.ledger().named_held([finding])[0].path} edits crates/alpha/src/terminal.rs, busy (1 finding)\n", output)
        self.assertIsInstance(self.ledger().proposal_findings(issue)[0].build_ticket, style_ledger.NoBuildTicket)

    def test_decision_refill_holds_a_restructure_whose_owner_declares_it_by_a_path_attribute(self) -> None:
        issue, finding = self.owned_module_decision(
            "crates/alpha/src/census/hierarchy_snapshot_tests.rs", "crates/alpha/src/census/hierarchy.rs",
            '#[cfg(test)]\n#[path = "hierarchy_snapshot_tests.rs"]\nmod snapshot_tests;\n')
        ledger = self.ledger()
        held = ledger.named_held([finding])[0]
        # A later reader of the same ledger searches no blob again for an unread path string.
        searches = mock.Mock(wraps=style_plan.UNREAD_PATH_STRING)
        with mock.patch.object(style_plan, "UNREAD_PATH_STRING", searches):
            _ = style_plan.EditedFiles(self.repo, ledger, style_plan.NoUnitBranch()).of(held)
            first_searches = cast(mock.Mock, searches.search).call_count
            _ = style_plan.EditedFiles(self.repo, ledger, style_plan.NoUnitBranch()).of(replace(held, finding_id="another-finding"))
        self.assertGreater(first_searches, 0)
        self.assertEqual(cast(mock.Mock, searches.search).call_count, first_searches)
        output = self.refill_with_busy("crates/alpha/src/census/hierarchy.rs")
        self.assertIn(f"waiting {issue}: {self.ledger().named_held([finding])[0].path} edits crates/alpha/src/census/hierarchy.rs, busy (1 finding)\n", output)

    def test_decision_refill_holds_a_restructure_whose_owner_declares_it_only_at_the_unit_base(self) -> None:
        issue, finding = self.owned_module_decision("crates/alpha/src/terminal/startup_tests.rs", "crates/alpha/src/terminal.rs", "")
        # The unit's branch adds the declaration after the synced tip.
        unit_tip = self.unit_commit("crates/alpha/src/terminal.rs", "#[cfg(test)]\nmod startup_tests;\npub fn open() {}\n")
        ledger = self.ledger()
        held = ledger.named_held([finding])[0]
        # Readers at two unit commits keep separate stored footprints, so neither calculates the other's again.
        # Later readers of the same ledger also read no commit tree again for local root candidates.
        readers = ((unit_tip, style_plan.FootprintRole.UNIT), (style_plan.synced_tip(ledger), style_plan.FootprintRole.CHECKPOINT))
        for commit, role in readers:
            _ = style_plan.EditedFiles(self.repo, ledger, style_plan.UnitBranchTip(commit), role).of(held)
        with (mock.patch.object(style_plan.EditedFiles, "_computed_files", autospec=True,
                                side_effect=style_plan.EditedFiles._computed_files) as calculated,  # pyright: ignore[reportPrivateUsage]
              mock.patch.object(ledger, "_tip", wraps=ledger._tip) as tips):  # pyright: ignore[reportPrivateUsage]
            for commit, role in readers:
                _ = style_plan.EditedFiles(self.repo, ledger, style_plan.UnitBranchTip(commit), role).of(held)
        calculated.assert_not_called()
        tips.assert_not_called()
        output = self.refill_with_busy("crates/alpha/src/terminal.rs")
        self.assertIn(f"waiting {issue}: {self.ledger().named_held([finding])[0].path} edits crates/alpha/src/terminal.rs, busy (1 finding)\n", output)

    def test_decision_refill_holds_a_restructure_whose_owner_has_a_path_attribute_in_an_inline_module(self) -> None:
        issue, finding = self.owned_module_decision("crates/alpha/src/terminal/startup_tests.rs", "crates/alpha/src/lib.rs",
                                                    'mod terminal {\n    #[path = "startup_tests.rs"]\n    mod startup_tests;\n}\n')
        output = self.refill_with_busy("crates/alpha/src/lib.rs")
        self.assertIn(f"waiting {issue}: {self.ledger().named_held([finding])[0].path} edits crates/alpha/src/lib.rs, busy (1 finding)\n", output)
        clean_up_fixture(self)
        for owner, filename in (("crates/alpha/src/lib.rs", "other_tests.rs"),
                                ("crates/beta/src/lib.rs", "other_tests.rs"),
                                ("crates/beta/src/lib.rs", "startup_tests.rs")):
            with self.subTest(owner=owner, filename=filename), ExitStack() as scope:
                case = set_up_fixture(scope.callback, StylePlanTests(methodName="runTest"))
                issue, finding = case.owned_module_decision(
                    "crates/alpha/src/terminal/startup_tests.rs", owner,
                    f'mod terminal {{\n    #[path = "{filename}"]\n    mod other_tests;\n}}\n'
                    + "pub fn startup_tests() {}\n")
                output = case.refill_with_busy(owner)
                if filename == "startup_tests.rs":
                    case.assertIn(f"waiting {issue}: crates/alpha/src/terminal/startup_tests.rs edits {owner}, busy (1 finding)\n",
                                  output)
                    case.assertIsInstance(case.ledger().proposal_findings(issue)[0].build_ticket, style_ledger.NoBuildTicket)
                else:
                    case.assertNotIn("waiting", output)
                    ticket = case.ledger().ticket_open(ticket_owner_id("names"))[0]
                    case.assertEqual((ticket["files"], ticket["finding_ids"]),
                                     (["crates/alpha/src/terminal/startup_tests.rs"], [finding]))

    def test_decision_refill_holds_a_restructure_whose_owner_has_a_cfg_attr_path(self) -> None:
        issue, finding = self.owned_module_decision("crates/alpha/src/terminal/startup_tests.rs", "crates/alpha/src/terminal.rs",
                                                    '#[cfg_attr(test, path = "terminal/startup_tests.rs")]\nmod startup_tests;\n')
        output = self.refill_with_busy("crates/alpha/src/terminal.rs")
        self.assertIn(f"waiting {issue}: {self.ledger().named_held([finding])[0].path} edits crates/alpha/src/terminal.rs, busy (1 finding)\n", output)

    def test_decision_refill_holds_a_restructure_whose_owner_mounts_its_folder_on_an_inline_module(self) -> None:
        issue, finding = self.owned_module_decision("crates/alpha/src/terminal/startup_tests.rs", "crates/alpha/src/lib.rs",
                                                    '#[path = "terminal"]\nmod shell {\n    mod startup_tests;\n}\n')
        output = self.refill_with_busy("crates/alpha/src/lib.rs")
        self.assertIn(f"waiting {issue}: {self.ledger().named_held([finding])[0].path} edits crates/alpha/src/lib.rs, busy (1 finding)\n", output)

    def test_decision_refill_holds_a_restructure_whose_owner_mounts_its_folder_by_a_raw_path_attribute(self) -> None:
        issue, finding = self.owned_module_decision("crates/alpha/src/terminal/startup_tests.rs", "crates/alpha/src/lib.rs",
                                                    '#[r#path = "terminal"]\nmod shell {\n    mod startup_tests;\n}\n')
        output = self.refill_with_busy("crates/alpha/src/lib.rs")
        self.assertIn(f"waiting {issue}: {self.ledger().named_held([finding])[0].path} edits crates/alpha/src/lib.rs, busy (1 finding)\n", output)

    def test_decision_refill_holds_a_restructure_whose_owner_declares_it_by_a_raw_path_attribute(self) -> None:
        issue, finding = self.owned_module_decision("crates/alpha/src/terminal/startup_tests.rs", "crates/alpha/src/lib.rs",
                                                    '#[r#path = "terminal/startup_tests.rs"]\nmod probe;\n')
        output = self.refill_with_busy("crates/alpha/src/lib.rs")
        self.assertIn(f"waiting {issue}: {self.ledger().named_held([finding])[0].path} edits crates/alpha/src/lib.rs, busy (1 finding)\n", output)

    def test_decision_refill_holds_a_restructure_whose_owner_declares_it_by_a_raw_module_name(self) -> None:
        issue, finding = self.owned_module_decision("crates/alpha/src/terminal/startup_tests.rs", "crates/alpha/src/terminal.rs",
                                                    "#[cfg(test)]\nmod r#startup_tests;\n")
        output = self.refill_with_busy("crates/alpha/src/terminal.rs")
        self.assertIn(f"waiting {issue}: {self.ledger().named_held([finding])[0].path} edits crates/alpha/src/terminal.rs, busy (1 finding)\n", output)

    def test_decision_refill_holds_a_restructure_whose_owner_declares_it_by_an_escaped_path_string(self) -> None:
        # The string names startup_tests.rs, but the owner does not hold the word startup_tests.
        issue, finding = self.owned_module_decision("crates/alpha/src/terminal/startup_tests.rs", "crates/alpha/src/terminal.rs",
                                                    '#[cfg(test)]\n#[path = "terminal/startup\\u{5f}tests.rs"]\nmod tests;\n')
        output = self.refill_with_busy("crates/alpha/src/terminal.rs")
        self.assertIn(f"waiting {issue}: {self.ledger().named_held([finding])[0].path} edits crates/alpha/src/terminal.rs, busy (1 finding)\n", output)

    def test_decision_refill_holds_a_restructure_of_a_mod_rs_file_whose_declaring_root_is_busy(self) -> None:
        issue, finding = self.owned_module_decision("crates/alpha/src/census/mod.rs", "crates/alpha/src/terminal.rs", "")
        output = self.refill_with_busy("crates/alpha/src/lib.rs")
        self.assertIn(f"waiting {issue}: {self.ledger().named_held([finding])[0].path} edits crates/alpha/src/lib.rs, busy (1 finding)\n", output)

    def test_decision_refill_builds_a_restructure_whose_busy_file_names_its_module_without_declaring_it(self) -> None:
        _, finding = self.owned_module_decision("crates/alpha/src/terminal/startup_tests.rs", "crates/alpha/src/terminal.rs",
                                                "#[cfg(test)]\nmod startup_tests;\n")
        # The busy file holds the word startup_tests as a function name, and the owner is free.
        self.write(self.sources[1], "pub fn startup_tests() {}\n")
        self.commit_to_every_checkout()
        output = self.refill_with_busy(self.sources[1])
        self.assertNotIn("waiting", output)
        ticket = self.ledger().ticket_open(ticket_owner_id("names"))[0]
        self.assertEqual((ticket["files"], ticket["finding_ids"]), (["crates/alpha/src/terminal/startup_tests.rs"], [finding]))

    def test_decision_refill_builds_a_restructure_whose_busy_file_mounts_another_file_by_path(self) -> None:
        _, finding = self.owned_module_decision("crates/alpha/src/terminal/startup_tests.rs", "crates/alpha/src/terminal.rs",
                                                "#[cfg(test)]\nmod startup_tests;\n")
        # The busy file's `path` attribute is read with certainty, and names another file.
        self.write(self.sources[1], '#[path = "probe/startup_tests.rs"]\nmod startup_tests;\n')
        self.commit_to_every_checkout()
        output = self.refill_with_busy(self.sources[1])
        self.assertNotIn("waiting", output)
        ticket = self.ledger().ticket_open(ticket_owner_id("names"))[0]
        self.assertEqual((ticket["files"], ticket["finding_ids"]), (["crates/alpha/src/terminal/startup_tests.rs"], [finding]))

if __name__ == "__main__":
    _ = unittest.main()
