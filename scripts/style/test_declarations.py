"""A declaration has one line of text for the ledger and the proposals."""

from __future__ import annotations

import unittest
from typing import final

from scripts.style import declarations


@final
class DeclarationTests(unittest.TestCase):
    def test_the_line_of_an_impl_item_names_its_owner(self) -> None:
        method = declarations.Declaration("fn", "method", declarations.ImplOrTraitItem("Type"))
        self.assertEqual(declarations.declaration_line(method), "fn Type::method")
