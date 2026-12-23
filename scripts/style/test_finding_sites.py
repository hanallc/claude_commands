"""Statement boundaries may contain expressions, but never hide item ownership."""

from __future__ import annotations

import unittest
from typing import final, override

from scripts.style import style_ledger
from scripts.style import test_style_ledger_sites
from scripts.style.ledger_test_support import PARENT_FILE


@final
class FindingSitesTests(unittest.TestCase):
    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        # Ledger fixtures clone a template initialized by their class setup.
        cls.addClassCleanup(test_style_ledger_sites.StyleLedgerSitesTests.doClassCleanups)
        test_style_ledger_sites.StyleLedgerSitesTests.setUpClass()

    def test_same_file_unreadable_owner_still_refuses(self) -> None:
        fixture = test_style_ledger_sites.StyleLedgerSitesTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        source = "fn bad() {\n    let old = 791;\n    unknown::<T> fn hidden() {}\n}\n"
        ledger, _, finding = fixture.site_fixture(source=source, line=2)
        tip = fixture.commit_tip(ledger, {"crates/alpha/src/other.rs": "fn unrelated() {}\n"})
        with self.subTest(proof="strict"):
            self.assertIsInstance(fixture.strict_site(ledger, finding, tip), style_ledger.NeedsJudgment)
        with self.subTest(proof="public"):
            self.assertIsInstance(ledger.finding_site(finding, tip), style_ledger.NeedsJudgment)

    def test_same_file_safe_owner_carries_despite_unreadable_sibling(self) -> None:
        fixture = test_style_ledger_sites.StyleLedgerSitesTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        source = "fn bad() { unknown::<T> fn hidden() {} }\nfn work() {\n    let old = 791;\n}\n"
        ledger, _, finding = fixture.site_fixture(source=source, line=3)
        tip = fixture.commit_tip(ledger, {"crates/alpha/src/other.rs": "fn unrelated() {}\n"})
        self.assertEqual(fixture.strict_site(ledger, finding, tip),
                         fixture.expected_site(ledger, finding, PARENT_FILE, 3))
        self.assertEqual(ledger.finding_site(finding, tip),
                         fixture.expected_site(ledger, finding, PARENT_FILE, 3))


if __name__ == "__main__":
    _ = unittest.main()
